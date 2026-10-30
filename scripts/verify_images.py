#!/usr/bin/env python3
"""Verify the cleanup actually took effect, and that nothing else broke.

Run this after offload_images.py (native path) or after you swap in a
tombstoned copy. It re-validates the log, replays the image/offload decisions,
and reports what a request would still have to carry.

Exit codes: 0 clean, 1 validation problems, 2 no session found.

Usage:
    python verify_images.py
    python verify_images.py --session 94811e6d --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import dshsession as S


def human(size) -> str:
    value = float(size or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GiB"


def audit(path: str) -> dict:
    lines, events, parse_errors = S.load_events(path)
    report = S.validate(events, parse_errors, lines)
    objects = [e for e in events if e and isinstance(e.get("seq"), int)]
    nodes = S.surface_nodes(objects)
    offloaded = S.offloaded_indexes(objects)
    home = S.dsh_home()

    retained, marked, missing = [], [], []
    for event in objects:
        seq = event["seq"]
        if seq not in nodes:
            continue
        for index, block in S.image_parts(event):
            attachment = block.get("attachment") if isinstance(block.get("attachment"), dict) else {}
            digest = attachment.get("attachmentId")
            digest = digest.split(":", 1)[1] if isinstance(digest, str) and digest.startswith("sha256:") else digest
            on_disk = os.path.join(home, "attachments", "v1", "objects", digest[:2], digest) if digest else None
            row = {
                "seq": seq,
                "imageIndex": index,
                "bytes": attachment.get("bytes") or 0,
                "name": attachment.get("name"),
                "restorable": bool(on_disk and os.path.isfile(on_disk)),
            }
            if index in offloaded.get(seq, set()) or block.get("offloaded") is True:
                marked.append(row)
            else:
                retained.append(row)
            if not row["restorable"]:
                missing.append(row)

    return {
        "session": path,
        "sessionId": S.session_id(path),
        "logBytes": os.path.getsize(path),
        "events": report["events"],
        "surfaceNodes": report["nodes"],
        "problems": report["problems"],
        "warnings": report["warnings"],
        "offloadEvents": sum(1 for e in objects if e.get("type") == "image/offload"),
        "retained": retained,
        "offloaded": marked,
        "missingFiles": missing,
        "requestImageBytes": sum(r["bytes"] for r in retained),
        "offloadedBytes": sum(r["bytes"] for r in marked),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a DSH session log after image cleanup.")
    parser.add_argument("--session", help="session id prefix, id, directory, or log path (default: newest)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    try:
        path = S.resolve_session(args.session)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    result = audit(path)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"session     {result['sessionId']}")
        print(f"log         {human(result['logBytes'])} compressed, {result['events']} events, "
              f"{result['surfaceNodes']} surface nodes")
        print(f"declared    {result['offloadEvents']} image/offload event(s) mark "
              f"{len(result['offloaded'])} occurrence(s) ({human(result['offloadedBytes'])})")
        print(f"still sent  {len(result['retained'])} occurrence(s), {human(result['requestImageBytes'])} "
              f"of image bytes on the next request")
        for row in sorted(result["retained"], key=lambda r: -r["bytes"])[:10]:
            print(f"            seq {row['seq']} image {row['imageIndex']} {human(row['bytes'])} "
                  f"{row['name'] or ''}")
        if result["missingFiles"]:
            print(f"warn        {len(result['missingFiles'])} referenced attachment file(s) are gone from "
                  f"attachments/v1/objects; those images can never be re-attached")
        if result["warnings"]:
            for warning in result["warnings"][:5]:
                print(f"warn        {warning}")
        if result["problems"]:
            print()
            print(f"FAILED      {len(result['problems'])} structural problem(s)")
            for problem in result["problems"][:10]:
                print(f"            ! {problem}")
        else:
            print()
            print("PASS        structure valid; the harness will replay this log as-is")

    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
