#!/usr/bin/env python3
"""Inventory the images stored in a DSH session thread and price their replay.

Every request re-sends the whole surface, so each retained image occurrence is
paid again on every turn. This script is read-only and tells you what that
costs before you decide to offload or tombstone anything.

Usage:
    python probe_images.py                      # newest session
    python probe_images.py --session 94811e6d   # id prefix
    python probe_images.py --session <log path> --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import dshsession as S


def attachment_path(attachment_id: str, home: str | None = None) -> str | None:
    if not isinstance(attachment_id, str):
        return None
    digest = attachment_id.split(":", 1)[1] if attachment_id.startswith("sha256:") else attachment_id
    if len(digest) < 4:
        return None
    base = os.path.join(home or S.dsh_home(), "attachments", "v1", "objects")
    return os.path.join(base, digest[:2], digest)


def collect(path: str) -> dict:
    lines, events, parse_errors = S.load_events(path)
    objects = [e for e in events if e]
    nodes = S.surface_nodes(objects)
    offloaded = S.offloaded_indexes(objects)
    home = S.dsh_home()

    occurrences = []
    for event in objects:
        seq = event.get("seq")
        kind = event.get("type")
        if not isinstance(seq, int) or kind not in ("user/message", "tool/result"):
            continue
        parts = S.image_parts(event)
        if not parts:
            continue
        for index, block in parts:
            attachment = block.get("attachment") if isinstance(block, dict) else None
            attachment = attachment if isinstance(attachment, dict) else {}
            attachment_id = attachment.get("attachmentId")
            on_disk = attachment_path(attachment_id, home)
            exists = bool(on_disk and os.path.isfile(on_disk))
            file_bytes = os.path.getsize(on_disk) if exists else None
            occurrences.append({
                "seq": seq,
                "eventType": kind,
                "imageIndex": index,
                "attachmentId": attachment_id,
                "mediaType": attachment.get("mediaType"),
                "bytes": attachment.get("bytes"),
                "width": attachment.get("width"),
                "height": attachment.get("height"),
                "name": attachment.get("name"),
                "onSurface": seq in nodes,
                "offloaded": block.get("offloaded") is True or index in offloaded.get(seq, set()),
                "fileExists": exists,
                "fileBytes": file_bytes,
            })

    retained = [o for o in occurrences if o["onSurface"] and not o["offloaded"]]
    by_attachment: dict[str, int] = {}
    for occurrence in occurrences:
        key = occurrence["attachmentId"] or "<unnamed>"
        by_attachment[key] = by_attachment.get(key, 0) + (occurrence["bytes"] or 0)

    return {
        "session": path,
        "sessionId": S.session_id(path),
        "sessionBytes": os.path.getsize(path),
        "events": len(objects),
        "surfaceNodes": len(nodes),
        "parseErrors": parse_errors,
        "occurrences": occurrences,
        "retainedOccurrences": len(retained),
        "retainedBytes": sum(o["bytes"] or 0 for o in retained),
        "uniqueAttachments": len(by_attachment),
        "uniqueBytes": sum(by_attachment.values()),
        "offloadedOccurrences": sum(1 for o in occurrences if o["offloaded"]),
        "compressedLogBytes": os.path.getsize(path),
    }


def human(size) -> str:
    if size is None:
        return "?"
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GiB"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inventory images retained by a DSH session thread.")
    parser.add_argument("--session", help="session id prefix, id, directory, or log path (default: newest)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--limit", type=int, default=40, help="max rows in the table (default 40)")
    args = parser.parse_args(argv)

    path = S.resolve_session(args.session)
    report = collect(path)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"session      {report['sessionId']}")
    print(f"log          {report['session']}")
    print(f"log size     {human(report['sessionBytes'])} compressed, {report['events']} events, "
          f"{report['surfaceNodes']} surface nodes")
    print(f"images       {len(report['occurrences'])} occurrences, "
          f"{report['uniqueAttachments']} unique attachments ({human(report['uniqueBytes'])} on disk)")
    print(f"retained     {report['retainedOccurrences']} occurrences on the surface cost "
          f"{human(report['retainedBytes'])} of source bytes on EVERY request")
    if report["offloadedOccurrences"]:
        print(f"offloaded    {report['offloadedOccurrences']} occurrences already marked by image/offload")

    rows = [o for o in report["occurrences"] if o["onSurface"]]
    rows.sort(key=lambda o: (-(o["bytes"] or 0), o["seq"]))
    if rows:
        print()
        header = f"{'seq':>6}  {'idx':>3}  {'event':<13} {'size':>9}  {'px':>10}  {'state':<9} name"
        print(header)
        print("-" * len(header))
        for o in rows[: args.limit]:
            px = f"{o['width']}x{o['height']}" if o["width"] and o["height"] else "?"
            state = "offloaded" if o["offloaded"] else ("missing" if not o["fileExists"] else "live")
            name = (o["name"] or "")[:40]
            print(f"{o['seq']:>6}  {o['imageIndex']:>3}  {o['eventType']:<13} {human(o['bytes']):>9}  {px:>10}  {state:<9} {name}")
        if len(rows) > args.limit:
            print(f"... {len(rows) - args.limit} more")

    if report["retainedOccurrences"]:
        print()
        print("next steps")
        print("  python offload_images.py --session <id> --oldest N --force   # native image/offload (append-only)")
        print("  python tombstone_images.py --session <id> --copy <new dir>    # rewrite a copy, drop the references")
    return 0


if __name__ == "__main__":
    sys.exit(main())
