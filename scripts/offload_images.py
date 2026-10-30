#!/usr/bin/env python3
"""Offload images through DSH's own append-only image/offload event.

This is the safe path: nothing is rewritten, no byte offsets move, and the
harness replays the decision exactly like a built-in compaction pass. The
attachment files stay on disk; only the per-request payload stops carrying
them.

The DSH app owns the log's sequence counter, so it must be closed while you
append. Copy mode below only needs read access.

Usage:
    python offload_images.py --seq 423 --dry-run
    python offload_images.py --oldest 5 --dry-run
    python offload_images.py --oldest 5 --force          # needs DSH closed
    python offload_images.py --largest 2 --force --json
"""

from __future__ import annotations

import argparse
import json
import sys
import time

import dshsession as S


def retained_occurrences(events: list[dict]) -> list[dict]:
    nodes = S.surface_nodes(events)
    offloaded = S.offloaded_indexes(events)
    rows = []
    for event in events:
        seq = event.get("seq")
        if not isinstance(seq, int) or seq not in nodes:
            continue
        for index, block in S.image_parts(event):
            if index in offloaded.get(seq, set()):
                continue
            attachment = block.get("attachment") if isinstance(block, dict) else None
            attachment = attachment if isinstance(attachment, dict) else {}
            rows.append({
                "seq": seq,
                "imageIndex": index,
                "eventType": event.get("type"),
                "bytes": attachment.get("bytes") or 0,
                "name": attachment.get("name"),
            })
    return rows


def select(rows: list[dict], args) -> list[dict]:
    if args.seq:
        wanted = set()
        for chunk in args.seq:
            for piece in str(chunk).replace(",", " ").split():
                wanted.add(int(piece))
        chosen = [r for r in rows if r["seq"] in wanted]
        missing = wanted - {r["seq"] for r in chosen}
        if missing:
            raise SystemExit(f"error: these seqs hold no retained image on the surface: {sorted(missing)}")
        if args.indexes:
            keep = {int(piece) for chunk in args.indexes.split(",") for piece in [chunk.strip()] if piece}
            available = {r["imageIndex"] for r in chosen}
            unknown = keep - available
            if unknown:
                raise SystemExit(f"error: image index(es) {sorted(unknown)} are not retained in those events "
                                 f"(available: {sorted(available)})")
            chosen = [r for r in chosen if r["imageIndex"] in keep]
        return chosen
    ordered = sorted(rows, key=lambda r: r["seq"])
    if args.all:
        return ordered
    if args.oldest:
        return ordered[: args.oldest]
    if args.largest:
        return sorted(rows, key=lambda r: -r["bytes"])[: args.largest]
    return []


def build_event(chosen: list[dict], next_seq: int) -> dict:
    grouped: dict[int, list[int]] = {}
    for row in chosen:
        grouped.setdefault(row["seq"], []).append(row["imageIndex"])
    targets = [{"seq": seq, "imageIndexes": sorted(indexes)} for seq, indexes in sorted(grouped.items())]
    return {
        "type": "image/offload",
        "seq": next_seq,
        "time": int(time.time() * 1000),
        "data": {"targets": targets},
    }


def human(size) -> str:
    value = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GiB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Append a native image/offload event to a DSH session log.")
    parser.add_argument("--session", help="session id prefix, id, directory, or log path (default: newest)")
    parser.add_argument("--seq", action="append", help="event seq to offload (repeatable, comma separated)")
    parser.add_argument("--indexes", help="with --seq, only offload these image indexes (e.g. 1,2)")
    parser.add_argument("--oldest", type=int, metavar="N", help="offload the N earliest retained images")
    parser.add_argument("--largest", type=int, metavar="N", help="offload the N largest retained images")
    parser.add_argument("--all", action="store_true", help="offload every retained image")
    parser.add_argument("--dry-run", action="store_true", help="print the planned event and stop (default)")
    parser.add_argument("--force", action="store_true", help="actually append; requires the DSH app closed")
    parser.add_argument("--allow-running", action="store_true", help="append even if the DSH app is running (risky)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    if not (args.seq or args.oldest or args.largest or args.all):
        parser.error("choose what to offload: --seq, --oldest N, --largest N, or --all")

    path = S.resolve_session(args.session)
    lines, events, parse_errors = S.load_events(path)
    objects = [e for e in events if e and isinstance(e.get("seq"), int)]
    if parse_errors:
        raise SystemExit("error: the log has unparsable lines; run scan_session.py first:\n  " + "\n  ".join(parse_errors[:5]))

    rows = retained_occurrences(objects)
    if not rows:
        print("nothing to do: no retained image is left on the surface")
        return 0

    chosen = select(rows, args)
    next_seq = (max(e["seq"] for e in objects) + 1) if objects else 0
    event = build_event(chosen, next_seq)

    # Replay the harness's own validation before touching the file.
    by_seq = {e["seq"]: e for e in objects if isinstance(e.get("seq"), int)}
    nodes = S.surface_nodes(objects)
    problems = S.validate_image_offload(event, by_seq, nodes, S.offloaded_indexes(objects))
    if problems:
        raise SystemExit("error: this offload would be rejected by the harness: " + "; ".join(problems))

    freed = sum(r["bytes"] for r in chosen)
    plan = {
        "session": path,
        "sessionId": S.session_id(path),
        "event": event,
        "selected": chosen,
        "occurrences": len(chosen),
        "targets": len(event["data"]["targets"]),
        "freedBytesPerRequest": freed,
        "nextSeq": next_seq,
        "appRunning": S.is_app_running(),
        "applied": False,
    }

    if not args.force or args.dry_run:
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            print(f"session   {plan['sessionId']}")
            print(f"plan      {plan['occurrences']} image occurrence(s) over {plan['targets']} event(s), "
                  f"dropping {human(freed)} of source bytes from every request")
            for row in chosen:
                print(f"          seq {row['seq']} [{row['eventType']}] image {row['imageIndex']}  "
                      f"{human(row['bytes'])}  {row['name'] or ''}")
            print(f"event     append seq {next_seq}: {json.dumps(event['data'], ensure_ascii=False)}")
            print()
            print("dry run: nothing written. Re-run with --force (DSH closed) to append this event.")
        return 0

    if plan["appRunning"] and not args.allow_running:
        raise SystemExit("error: the DSH app is running and owns the sequence counter.\n"
                         "Close it, re-run with --force, then reopen the session.\n"
                         "(Appending while it runs can interleave sequence numbers.)")

    appended = S.append_lines(path, [S.dumps(event)])
    plan["applied"] = True
    plan["logBytesAfter"] = appended

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    print(f"appended  image/offload seq {next_seq} -> {path}")
    print(f"effect    {plan['occurrences']} occurrence(s) offloaded; {human(freed)} of image bytes no longer "
          f"replayed per request")
    print("next      reopen the session (or restart DSH) so the projection is replayed, then run "
          "verify_images.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
