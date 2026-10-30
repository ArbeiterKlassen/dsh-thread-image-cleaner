#!/usr/bin/env python3
"""Tombstone image references in a *copy* of a DSH session log.

The native path (offload_images.py) already stops the bytes being replayed while
keeping every line where it is. This script exists for the cases where the log
itself must shrink: archiving a thread, handing a session to someone else, or
recovering a log whose images can never be offloaded again.

What it changes, in the copy only:
  * every `image` block becomes a `text` block naming what was removed;
  * every `image/offload` event is dropped, because its indexes no longer exist;
  * sequence numbers are compacted to 0..N-1 and every reference (surfaceOp
    ranges, sourceEventSeqs, headerSeq) is remapped with them.

Attachment files on disk are never deleted here.

Usage:
    python tombstone_images.py --copy C:\\Users\\deepd\\tmp\\thread-copy
    python tombstone_images.py --session 94811e6d --copy ./copy --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

import dshsession as S


def human(size) -> str:
    value = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GiB"


def placeholder(block: dict) -> dict:
    attachment = block.get("attachment") if isinstance(block.get("attachment"), dict) else {}
    name = attachment.get("name") or "image"
    width, height = attachment.get("width"), attachment.get("height")
    pixels = f"{width}x{height}" if width and height else "unknown size"
    size = human(attachment.get("bytes"))
    return {
        "type": "text",
        "text": f"[dsh-thread-image-cleaner] removed image {name} ({pixels}, {size})",
    }


def strip_images(events: list[dict]) -> tuple[list[dict], dict]:
    removed = []
    rewritten = []
    for event in events:
        if event.get("type") == "image/offload":
            removed.append({"seq": event.get("seq"), "kind": "image/offload event dropped"})
            continue
        parts = S.image_parts(event)
        if not parts:
            rewritten.append(event)
            continue
        clone = json.loads(json.dumps(event, ensure_ascii=False))
        blocks = S.content_parts(clone)
        index = 0
        for position, block in enumerate(blocks):
            if isinstance(block, dict) and block.get("type") == "image":
                attachment = block.get("attachment") if isinstance(block.get("attachment"), dict) else {}
                removed.append({
                    "seq": event.get("seq"),
                    "kind": event.get("type"),
                    "imageIndex": index,
                    "bytes": attachment.get("bytes") or 0,
                    "name": attachment.get("name"),
                })
                blocks[position] = placeholder(block)
                index += 1
        rewritten.append(clone)
    return rewritten, {"removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rewrite a session copy with image references removed.")
    parser.add_argument("--session", help="session id prefix, id, directory, or log path (default: newest)")
    parser.add_argument("--copy", required=True, help="destination log path for the rewritten session")
    parser.add_argument("--dry-run", action="store_true", help="report without writing the copy")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    source = S.resolve_session(args.session)
    lines, events, parse_errors = S.load_events(source)
    header = events[0] if events and events[0] and events[0].get("type") == "session" else None
    objects = [e for e in events if e and e.get("type") != "session"]

    rewritten, report = strip_images(objects)
    compacted, mapping = S.renumber(rewritten)

    removed_bytes = sum(item.get("bytes") or 0 for item in report["removed"])
    report.update({
        "source": source,
        "sourceBytes": os.path.getsize(source),
        "copy": os.path.abspath(args.copy),
        "dryRun": bool(args.dry_run),
        "imagesRemoved": sum(1 for i in report["removed"] if i.get("kind") in ("user/message", "tool/result")),
        "offloadEventsDropped": sum(1 for i in report["removed"] if i["kind"].startswith("image/offload")),
        "bytesRemoved": removed_bytes,
        "eventsBefore": len(objects),
        "eventsAfter": len(compacted),
        "seqRemapped": len(mapping),
        "parseErrors": parse_errors,
    })

    out_lines = []
    if header:
        out_lines.append(S.dumps(header))
    out_lines.extend(S.dumps(event) for event in compacted)

    # Re-validate the result before it is allowed to become a file.
    parsed = [json.loads(line) for line in out_lines]
    verdict = S.validate(parsed, [], out_lines)
    report["problemsAfter"] = verdict["problems"]
    report["warningsAfter"] = verdict["warnings"]
    report["surfaceNodesAfter"] = verdict["nodes"]

    if not args.dry_run and verdict["problems"]:
        raise SystemExit("error: the rewritten log does not validate, nothing written:\n  "
                         + "\n  ".join(verdict["problems"][:8]))

    if not args.dry_run:
        directory = os.path.dirname(os.path.abspath(args.copy))
        os.makedirs(directory, exist_ok=True)
        if os.path.exists(args.copy):
            shutil.copy2(args.copy, f"{args.copy}.bak")
        S.write_lines(args.copy, out_lines, backup=False)
        report["copyBytes"] = os.path.getsize(args.copy)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(f"source    {source}")
    print(f"          {human(report['sourceBytes'])} compressed, {report['eventsBefore']} events")
    print(f"removed   {report['imagesRemoved']} image block(s) worth {human(removed_bytes)} of attachments, "
          f"{report['offloadEventsDropped']} image/offload event(s)")
    print(f"rewritten {report['eventsAfter']} events, {report['seqRemapped']} sequence numbers remapped")
    print(f"validated {report['surfaceNodesAfter']} surface nodes, "
          f"{len(report['problemsAfter'])} problem(s), {len(report['warningsAfter'])} warning(s)")
    for problem in report["problemsAfter"][:5]:
        print(f"          ! {problem}")
    if args.dry_run:
        print("dry run   nothing written (drop --dry-run to write the copy)")
    else:
        print(f"copy      {report['copy']} ({human(report['copyBytes'])})")
        print("note      attachments on disk were left alone; the copy no longer references them")
    return 0


if __name__ == "__main__":
    sys.exit(main())
