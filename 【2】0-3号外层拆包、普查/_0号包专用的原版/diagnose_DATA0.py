#!/usr/bin/env python3
# DATA0.DAT read-only diagnostic tool
# This script DOES NOT extract files or modify DATA0.DAT.
# It writes a text/CSV diagnostic report only.

import csv
import mmap
import os
import re
import struct
from collections import Counter, defaultdict
from pathlib import Path

DAT_PATH = "DATA0.DAT"
REPORT_DIR = "DATA0_diagnostic_output"
ALIGNMENT = 32
MPEG_SEQUENCE = b"\x00\x00\x01\xb3"
MPEG_END = b"\x00\x00\x01\xb7"


def align(value, alignment=ALIGNMENT):
    return (value + alignment - 1) & ~(alignment - 1)


def decode_name(raw):
    # Preserve raw bytes in the report; decode only for human readability.
    try:
        return raw.decode("shift_jis", errors="strict"), ""
    except UnicodeDecodeError as exc:
        return raw.decode("shift_jis", errors="replace"), str(exc)


def parse_index(data):
    entries = []
    pos = 0
    terminator = None
    issues = []

    while pos + 8 <= len(data):
        record_pos = pos
        file_offset, declared_size = struct.unpack_from("<II", data, pos)
        pos += 8

        name_end = data.find(b"\x00", pos)
        if name_end < 0:
            issues.append(f"Record at 0x{record_pos:X}: missing NUL terminator")
            break

        raw_name = data[pos:name_end]
        next_pos = align(name_end + 1, ALIGNMENT)

        if file_offset == 0 and declared_size == 0 and not raw_name:
            terminator = record_pos
            # Check alignment padding bytes, but do not require them to be zero.
            padding = bytes(data[name_end + 1:min(next_pos, len(data))])
            if padding and any(padding):
                issues.append(
                    f"Terminator padding at 0x{name_end + 1:X} contains nonzero bytes"
                )
            break

        name, decode_error = decode_name(raw_name)
        if not raw_name:
            issues.append(f"Record at 0x{record_pos:X}: empty name but nonzero fields")
        if decode_error:
            issues.append(
                f"Record at 0x{record_pos:X}: Shift-JIS decode issue: {decode_error}"
            )

        entries.append({
            "index": len(entries),
            "record_pos": record_pos,
            "offset": file_offset,
            "declared_size": declared_size,
            "raw_name_hex": raw_name.hex(),
            "name": name,
            "name_decode_issue": decode_error,
            "next_record_pos": next_pos,
        })

        if next_pos <= record_pos:
            issues.append(f"Record parser did not advance at 0x{record_pos:X}")
            break
        pos = next_pos

    if terminator is None:
        issues.append("No empty terminator record found")
    if not entries:
        issues.append("No index entries parsed")

    offsets = [e["offset"] for e in entries]
    for i, e in enumerate(entries):
        if e["offset"] == 0:
            issues.append(f"Entry #{i} {e['name']!r}: zero data offset")
        if e["declared_size"] == 0:
            issues.append(f"Entry #{i} {e['name']!r}: zero declared size")
        if i and e["offset"] < entries[i - 1]["offset"]:
            issues.append(
                f"Offset decreases: #{i-1} {entries[i-1]['name']!r} "
                f"0x{entries[i-1]['offset']:X} -> #{i} {e['name']!r} 0x{e['offset']:X}"
            )
        if i and e["offset"] == entries[i - 1]["offset"]:
            issues.append(
                f"Duplicate adjacent offset: #{i-1} and #{i}, "
                f"0x{e['offset']:X}"
            )

    # Record next-offset differences as candidates, never assume they are true sizes.
    for i, e in enumerate(entries):
        if i + 1 < len(entries):
            e["next_offset"] = entries[i + 1]["offset"]
            e["offset_delta"] = entries[i + 1]["offset"] - e["offset"]
        else:
            e["next_offset"] = None
            e["offset_delta"] = None

    return entries, terminator, issues


def safe_relative_name(name):
    name = name.replace("\\", "/").lstrip("/")
    parts = []
    for part in name.split("/"):
        if part in ("", ".", ".."):
            continue
        part = re.sub(r'[<>:"|?*\x00-\x1f]', "_", part)
        if part:
            parts.append(part)
    return "/".join(parts) if parts else None


def scan_all(data, needle, chunk_size=16 * 1024 * 1024):
    """Chunked scan with overlap, so large DAT files are not copied all at once."""
    found = []
    start = 0
    overlap = max(len(needle) - 1, 0)
    while start < len(data):
        end = min(start + chunk_size, len(data))
        chunk = data[start:end]
        search_at = 0
        while True:
            p = chunk.find(needle, search_at)
            if p < 0:
                break
            absolute = start + p
            if absolute >= start:
                found.append(absolute)
            search_at = p + 1
        if end == len(data):
            break
        start = end - overlap
    return sorted(set(found))


def first_bytes(data, start, length=32):
    if start < 0 or start >= len(data):
        return ""
    return bytes(data[start:min(start + length, len(data))]).hex(" ")


def main():
    if not os.path.isfile(DAT_PATH):
        raise FileNotFoundError(
            f"找不到 {DAT_PATH!r}。请把脚本放到 DATA0.DAT 同一目录运行。"
        )

    file_size = os.path.getsize(DAT_PATH)
    report_root = Path(REPORT_DIR)
    report_root.mkdir(parents=True, exist_ok=True)
    csv_path = report_root / "entries.csv"
    txt_path = report_root / "diagnostic_summary.txt"

    with open(DAT_PATH, "rb") as f:
        if file_size == 0:
            raise RuntimeError("DAT 文件为空")
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            entries, terminator, issues = parse_index(data)

            # Check candidate absolute positions under several hypotheses.
            # These are diagnostic only; no hypothesis is automatically accepted.
            candidate_bases = [0, 0xD569]
            frame_entries = [
                e for e in entries
                if e["name"].replace("/", "\\").upper() == "FRAME.M2V"
            ]

            # Scan marker positions throughout the file (can take some time).
            seq_positions = scan_all(data, MPEG_SEQUENCE)
            end_positions = scan_all(data, MPEG_END)

            mpeg_candidates = []
            for frame in frame_entries:
                size = frame["declared_size"]
                for video_pos in seq_positions:
                    base = video_pos - frame["offset"]
                    if base < 0 or video_pos + size > file_size:
                        continue
                    in_range_ends = [
                        p for p in end_positions
                        if video_pos <= p < video_pos + size
                    ]
                    nearest_end = in_range_ends[-1] if in_range_ends else None
                    end_near_tail = (
                        nearest_end is not None
                        and nearest_end >= video_pos + size - 64
                    )
                    mpeg_candidates.append({
                        "frame_name": frame["name"],
                        "frame_offset": frame["offset"],
                        "frame_declared_size": size,
                        "video_pos": video_pos,
                        "candidate_base": base,
                        "video_end": video_pos + size,
                        "nearest_end": nearest_end,
                        "end_near_tail": end_near_tail,
                        "video_header_hex": first_bytes(data, video_pos, 32),
                    })

            # Check collisions after path sanitization.
            sanitized = defaultdict(list)
            for e in entries:
                safe = safe_relative_name(e["name"])
                e["safe_name"] = safe or ""
                if safe:
                    sanitized[safe.casefold()].append(e)
            collisions = {
                k: v for k, v in sanitized.items() if len(v) > 1
            }

            # Candidate base checks across all entries. The base is never selected automatically.
            base_checks = []
            for base in candidate_bases:
                valid = 0
                invalid = 0
                examples = []
                for e in entries:
                    start = base + e["offset"]
                    # Declared size is checked as a hypothesis, not assumed to be stored length.
                    end = start + e["declared_size"]
                    ok = start >= 0 and start < file_size and end <= file_size
                    if ok:
                        valid += 1
                    else:
                        invalid += 1
                        if len(examples) < 10:
                            examples.append(
                                f"#{e['index']} {e['name']!r}: "
                                f"0x{start:X}..0x{end:X} outside file"
                            )
                base_checks.append((base, valid, invalid, examples))

            with open(csv_path, "w", newline="", encoding="utf-8-sig") as cf:
                fields = [
                    "index", "record_pos_hex", "name", "raw_name_hex",
                    "name_decode_issue", "offset_hex", "offset_decimal",
                    "declared_size_hex", "declared_size_decimal",
                    "next_offset_hex", "offset_delta_decimal",
                    "safe_relative_name",
                ]
                writer = csv.DictWriter(cf, fieldnames=fields)
                writer.writeheader()
                for e in entries:
                    writer.writerow({
                        "index": e["index"],
                        "record_pos_hex": f"0x{e['record_pos']:X}",
                        "name": e["name"],
                        "raw_name_hex": e["raw_name_hex"],
                        "name_decode_issue": e["name_decode_issue"],
                        "offset_hex": f"0x{e['offset']:X}",
                        "offset_decimal": e["offset"],
                        "declared_size_hex": f"0x{e['declared_size']:X}",
                        "declared_size_decimal": e["declared_size"],
                        "next_offset_hex": (
                            f"0x{e['next_offset']:X}"
                            if e["next_offset"] is not None else ""
                        ),
                        "offset_delta_decimal": (
                            e["offset_delta"]
                            if e["offset_delta"] is not None else ""
                        ),
                        "safe_relative_name": e["safe_name"],
                    })

            with open(txt_path, "w", encoding="utf-8") as tf:
                tf.write("DATA0.DAT read-only diagnostic report\n")
                tf.write("=" * 72 + "\n")
                tf.write(f"File size: {file_size:,} bytes (0x{file_size:X})\n")
                tf.write(f"Parsed entries: {len(entries)}\n")
                tf.write(
                    f"Index terminator: "
                    f"{'0x%X' % terminator if terminator is not None else 'NOT FOUND'}\n"
                )
                tf.write(f"Index parser issues: {len(issues)}\n")
                for issue in issues:
                    tf.write(f"  - {issue}\n")

                tf.write("\nOffset statistics\n")
                if entries:
                    offsets = [e["offset"] for e in entries]
                    deltas = [e["offset_delta"] for e in entries if e["offset_delta"] is not None]
                    tf.write(f"  min offset: 0x{min(offsets):X}\n")
                    tf.write(f"  max offset: 0x{max(offsets):X}\n")
                    tf.write(f"  monotonic nondecreasing: {all(offsets[i] <= offsets[i+1] for i in range(len(offsets)-1))}\n")
                    if deltas:
                        tf.write(f"  delta min/max: {min(deltas)} / {max(deltas)}\n")
                        tf.write(f"  delta <= 1024: {sum(1 for d in deltas if 0 < d <= 1024)}\n")
                        tf.write(f"  delta <= 2048: {sum(1 for d in deltas if 0 < d <= 2048)}\n")
                    size_counts = Counter(e["declared_size"] for e in entries)
                    tf.write(f"  repeated declared sizes (top 20): {size_counts.most_common(20)}\n")

                tf.write("\nName/path checks\n")
                tf.write(f"  invalid/empty sanitized names: {sum(1 for e in entries if not e['safe_name'])}\n")
                tf.write(f"  sanitized path collision groups: {len(collisions)}\n")
                for key, group in list(collisions.items())[:50]:
                    tf.write(f"  COLLISION {key!r}: " + ", ".join(
                        f"#{e['index']} {e['name']!r}" for e in group
                    ) + "\n")

                tf.write("\nCandidate base range checks (declared size is only a hypothesis)\n")
                for base, valid, invalid, examples in base_checks:
                    tf.write(
                        f"  base=0x{base:X}: in-range={valid}, out-of-range={invalid}\n"
                    )
                    for example in examples:
                        tf.write(f"    {example}\n")

                tf.write("\nFRAME.M2V entries\n")
                if not frame_entries:
                    tf.write("  No exact FRAME.M2V name found\n")
                for e in frame_entries:
                    tf.write(
                        f"  index=#{e['index']} record=0x{e['record_pos']:X} "
                        f"offset=0x{e['offset']:X} declared={e['declared_size']:,} "
                        f"(0x{e['declared_size']:X}) delta={e['offset_delta']}\n"
                    )

                tf.write("\nMPEG sequence-header scan\n")
                tf.write(f"  sequence headers found: {len(seq_positions)}\n")
                tf.write(f"  sequence end markers found: {len(end_positions)}\n")
                tf.write(f"  FRAME.M2V candidate pairs: {len(mpeg_candidates)}\n")
                for c in mpeg_candidates[:500]:
                    tf.write(
                        f"  video=0x{c['video_pos']:X} base=0x{c['candidate_base']:X} "
                        f"end=0x{c['nearest_end']:X} " if c["nearest_end"] is not None
                        else f"  video=0x{c['video_pos']:X} base=0x{c['candidate_base']:X} end=NONE "
                    )
                    tf.write(
                        f"end_near_tail={c['end_near_tail']} "
                        f"header={c['video_header_hex']}\n"
                    )

                tf.write("\nSample entries (first 30 and last 30)\n")
                sample = entries[:30] + (entries[-30:] if len(entries) > 30 else [])
                seen = set()
                for e in sample:
                    if e["index"] in seen:
                        continue
                    seen.add(e["index"])
                    tf.write(
                        f"  #{e['index']:4d} {e['name']!r} "
                        f"rec=0x{e['record_pos']:X} off=0x{e['offset']:X} "
                        f"declared={e['declared_size']:,} "
                        f"delta={e['offset_delta']}\n"
                    )

            print("只读诊断完成，没有提取或修改任何资源。")
            print(f"索引条目数：{len(entries)}")
            print(f"索引终止位置：{hex(terminator) if terminator is not None else '未找到'}")
            print(f"索引解析问题：{len(issues)}")
            print(f"MPEG 序列头：{len(seq_positions)}")
            print(f"FRAME.M2V 候选位置组合：{len(mpeg_candidates)}")
            print(f"报告目录：{report_root.resolve()}")
            print(f"详细报告：{txt_path.resolve()}")
            print(f"条目 CSV：{csv_path.resolve()}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\n诊断失败：{type(exc).__name__}: {exc}")
        print("本脚本不会提取文件；请保留 DAT 原文件并检查报错。")
