#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extract resources from Konami PS2 DATA0.DAT.

Assumed index layout (verified against the supplied entries report):
  record size: 32 bytes
  filename:    24-byte NUL-padded ASCII field
  offset:      uint32 little-endian at record + 24, in 2048-byte sectors
  size:        uint32 little-endian at record + 28, in bytes

Resource start = offset * 2048.
The script does not modify DATA0.DAT. It writes files into DATA0_extracted
and creates extraction_manifest.csv plus extraction_report.txt.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path, PurePosixPath

RECORD_SIZE = 0x20
NAME_SIZE = 24
OFFSET_POS = 24
SIZE_POS = 28
SECTOR_SIZE = 2048
DEFAULT_DAT = "DATA0.DAT"
DEFAULT_OUT = "DATA0_extracted"


def safe_relative_path(raw_name: str) -> Path:
    """Normalize a DAT name into a safe relative Windows/POSIX path."""
    name = raw_name.replace("\\", "/").strip()
    # Reject absolute paths, drive prefixes, and traversal components.
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ValueError(f"unsafe or empty resource path: {raw_name!r}")
    parts = PurePosixPath(name).parts
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe resource path: {raw_name!r}")
    return Path(*parts)


def decode_name(field: bytes) -> str:
    name_bytes = field.split(b"\x00", 1)[0]
    # Names in this index are expected to be ASCII.
    return name_bytes.decode("ascii", errors="strict").strip()


def parse_index(index_bytes):
    entries = []
    record_size = RECORD_SIZE

    for pos in range(0, len(index_bytes) - record_size + 1, record_size):
        record = index_bytes[pos:pos + record_size]

        offset_units = int.from_bytes(record[0:4], "little")
        size = int.from_bytes(record[4:8], "little")
        name_field = record[8:32]
        name_bytes = name_field.split(b"\x00", 1)[0]

        if not name_bytes:
            break

        try:
            name = name_bytes.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise RuntimeError(
                f"Index record at 0x{pos:X} has an invalid filename."
            ) from exc

        entries.append({
            "index": len(entries),
            "record_offset": pos,
            "name": name,
            "offset_units": offset_units,
            "data_offset": offset_units * SECTOR_SIZE,
            "size": size,
        })

    return entries


def unique_destination(root: Path, rel_path: Path, used: set[str]) -> Path:
    """Avoid overwriting duplicate filenames while preserving their folders."""
    candidate = root / rel_path
    key = str(candidate).casefold()
    if key not in used and not candidate.exists():
        used.add(key)
        return candidate

    parent = candidate.parent
    stem, suffix = candidate.stem, candidate.suffix
    n = 2
    while True:
        alternative = parent / f"{stem}__dup{n:02d}{suffix}"
        key = str(alternative).casefold()
        if key not in used and not alternative.exists():
            used.add(key)
            return alternative
        n += 1


def main():
    parser = argparse.ArgumentParser(
        description="Extract all indexed resources from DATA0.DAT."
    )
    parser.add_argument("--dat", default=DEFAULT_DAT,
                        help=f"path to DAT file (default: {DEFAULT_DAT})")
    parser.add_argument("--out", default=DEFAULT_OUT,
                        help=f"output directory (default: {DEFAULT_OUT})")
    parser.add_argument("--dry-run", action="store_true",
                        help="parse and validate all entries without writing resources")
    args = parser.parse_args()

    dat_path = Path(args.dat)
    out_root = Path(args.out)

    if not dat_path.is_file():
        print(f"ERROR: DAT file not found: {dat_path.resolve()}", file=sys.stderr)
        print("Place this script beside DATA0.DAT, or pass --dat with its path.",
              file=sys.stderr)
        return 2

    file_size = dat_path.stat().st_size
    print(f"DAT: {dat_path.resolve()}")
    print(f"Size: {file_size:,} bytes (0x{file_size:X})")

    # Index is at the beginning of the DAT; reading it all is unnecessary.
    with dat_path.open("rb") as f:
        index_bytes = f.read(min(file_size, 0x200000))
    entries = parse_index(index_bytes)

    if not entries:
        print("ERROR: No index entries parsed. Index layout assumption failed.",
              file=sys.stderr)
        return 2

    print(f"Parsed entries: {len(entries)}")
    print(f"Offset unit: {SECTOR_SIZE} bytes")
    print("Validating resource ranges...")

    errors = []
    seen_names: dict[str, int] = {}
    for e in entries:
        start = e["data_offset"]
        end = start + e["size"]
        if e["size"] <= 0:
            errors.append(f"#{e['index']} {e['name']}: non-positive size {e['size']}")
        if start < 0 or start >= file_size or end > file_size:
            errors.append(
                f"#{e['index']} {e['name']}: range 0x{start:X}..0x{end:X} "
                f"outside DAT size 0x{file_size:X}"
            )
        name_key = e["name"].replace("\\", "/").casefold()
        seen_names[name_key] = seen_names.get(name_key, 0) + 1

    print(f"Entries with duplicate raw names: "
          f"{sum(1 for n in seen_names.values() if n > 1)} name group(s)")
    if errors:
        print(f"Range validation failed: {len(errors)} issue(s).")
        for line in errors[:30]:
            print("  " + line)
        if len(errors) > 30:
            print(f"  ... and {len(errors) - 30} more")
        print("No resources were written. Re-check the index interpretation.")
        return 1

    if args.dry_run:
        print("DRY RUN: all indexed resource ranges are within the DAT file.")
        print("No output files were created.")
        return 0

    if out_root.exists() and any(out_root.iterdir()):
        print(f"ERROR: output directory already exists and is not empty: {out_root}",
              file=sys.stderr)
        print("Choose a new --out directory, or move/rename the existing output.",
              file=sys.stderr)
        return 2
    out_root.mkdir(parents=True, exist_ok=True)

    manifest_path = out_root / "extraction_manifest.csv"
    report_path = out_root / "extraction_report.txt"
    used_destinations: set[str] = set()
    extracted = 0
    total_bytes = 0
    manifest_rows = []
    report_lines = [
        "DATA0.DAT extraction report",
        "=" * 72,
        f"Input: {dat_path.resolve()}",
        f"Input size: {file_size} bytes (0x{file_size:X})",
        f"Parsed entries: {len(entries)}",
        f"Offset unit: {SECTOR_SIZE} bytes",
        "",
    ]

    with dat_path.open("rb") as src:
        for e in entries:
            try:
                rel = safe_relative_path(e["name"])
            except ValueError as exc:
                report_lines.append(f"SKIP #{e['index']}: {exc}")
                manifest_rows.append({
                    **e, "output_path": "", "bytes_written": 0,
                    "status": f"SKIPPED: {exc}"
                })
                continue

            destination = unique_destination(out_root, rel, used_destinations)
            start, size = e["data_offset"], e["size"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            src.seek(start)
            remaining = size
            written = 0
            # Stream in chunks, so even large resources don't need to fit in RAM.
            with destination.open("wb") as dst:
                while remaining:
                    chunk = src.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    dst.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)

            if written != size:
                status = f"ERROR: short read ({written}/{size})"
                report_lines.append(
                    f"{status}: #{e['index']} {e['name']} at 0x{start:X}"
                )
            else:
                status = "OK"
                extracted += 1
                total_bytes += written

            manifest_rows.append({
                **e,
                "output_path": str(destination.relative_to(out_root)),
                "bytes_written": written,
                "status": status,
            })

            if (e["index"] + 1) % 100 == 0 or e["index"] == len(entries) - 1:
                print(f"\rExtracted {e['index'] + 1}/{len(entries)} entries...",
                      end="", flush=True)

    print()
    report_lines.extend([
        f"Successfully extracted: {extracted}/{len(entries)}",
        f"Total bytes written: {total_bytes}",
        f"Manifest: {manifest_path.name}",
    ])

    fieldnames = [
        "index", "record_offset", "name", "offset_units",
        "data_offset", "size", "output_path", "bytes_written", "status"
    ]
    with manifest_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in manifest_rows:
            writer.writerow(row)

    report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    print(f"Done. Extracted {extracted}/{len(entries)} entries.")
    print(f"Output folder: {out_root.resolve()}")
    print(f"Manifest: {manifest_path.resolve()}")
    print(f"Report: {report_path.resolve()}")
    if extracted != len(entries):
        print("WARNING: Some entries were skipped or failed; check extraction_report.txt.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
