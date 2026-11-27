
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
《最终兵器彼女》PS2 DATA0-DATA3 外层索引诊断 V2

已知 DATA0 格式：
  每条记录 32 字节
  [0:4]  小端序偏移量，单位为 2048 字节扇区
  [4:8]  小端序资源大小，单位为字节
  [8:32] 最多 24 字节文件名

只读诊断：
  - 不拆包
  - 不修改 DAT
  - 不计算整包 SHA-256
  - 不对未知布局进行穷举
"""

import argparse
import csv
import json
import struct
import time
from datetime import datetime
from pathlib import Path

RECORD_SIZE = 32
SECTOR_SIZE = 2048
MAX_INDEX_READ = 2 * 1024 * 1024

DEFAULT_ROOT = Path(
    r"S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo"
)

DEFAULT_OUT = Path(
    r"S:\SaiKano\拆包工作\！脚本结果\chatGPT的工作\DATA0-DATA3外层诊断_V2"
)


def say(message=""):
    print(message, flush=True)


def decode_filename(raw):
    raw = raw.split(b"\x00", 1)[0]

    if not raw:
        return "", ""

    try:
        return raw.decode("ascii"), ""
    except UnicodeDecodeError:
        try:
            return raw.decode("shift_jis"), "文件名不是纯 ASCII"
        except UnicodeDecodeError:
            return raw.decode("shift_jis", errors="replace"), \
                "文件名存在无法解码的字节"


def inspect_dat(path):
    started = time.time()
    result = {
        "file": path.name,
        "path": str(path),
        "exists": path.is_file(),
        "file_size": None,
        "file_size_hex": None,
        "header_hex": "",
        "tail_hex": "",
        "record_size": RECORD_SIZE,
        "sector_size": SECTOR_SIZE,
        "parsed_entries": 0,
        "terminator_offset": None,
        "index_read_bytes": 0,
        "range_valid": 0,
        "range_invalid": 0,
        "zero_size": 0,
        "zero_offset": 0,
        "decode_warnings": 0,
        "monotonic_offsets": None,
        "layout_match": False,
        "status": "",
        "elapsed_seconds": 0,
        "notes": [],
    }

    if not path.is_file():
        result["status"] = "FILE_NOT_FOUND"
        result["notes"].append("找不到文件")
        say(f"  [缺失] {path}")
        return result, []

    file_size = path.stat().st_size
    result["file_size"] = file_size
    result["file_size_hex"] = f"0x{file_size:X}"

    say(f"  文件大小：{file_size:,} 字节（0x{file_size:X}）")

    with path.open("rb") as f:
        header = f.read(64)
        result["header_hex"] = header.hex(" ")

        if file_size >= 64:
            f.seek(max(0, file_size - 64))
            result["tail_hex"] = f.read(64).hex(" ")

        # 只读取索引候选区域，不读取整个 DAT。
        f.seek(0)
        index_data = f.read(min(file_size, MAX_INDEX_READ))

    result["index_read_bytes"] = len(index_data)
    say(f"  索引候选区：已读取 {len(index_data):,} 字节")
    say("  正在按 DATA0 的 32 字节记录格式解析……")

    entries = []
    issues = []
    previous_offset = None
    monotonic = True
    terminator = None

    complete_records = len(index_data) // RECORD_SIZE

    for i in range(complete_records):
        pos = i * RECORD_SIZE
        record = index_data[pos:pos + RECORD_SIZE]

        offset_units, declared_size = struct.unpack_from("<II", record, 0)
        name_field = record[8:32]
        raw_name = name_field.split(b"\x00", 1)[0]

        # 空文件名：若偏移量、大小也为零，则视作索引终止记录。
        if not raw_name:
            if offset_units == 0 and declared_size == 0:
                terminator = pos
                break

            issues.append(
                f"0x{pos:X}：文件名为空，但偏移量或大小不为零"
            )
            break

        name, decode_issue = decode_filename(name_field)

        data_offset = offset_units * SECTOR_SIZE
        data_end = data_offset + declared_size

        if decode_issue:
            result["decode_warnings"] += 1

        if offset_units == 0:
            result["zero_offset"] += 1

        if declared_size == 0:
            result["zero_size"] += 1

        range_ok = (
            declared_size > 0
            and data_offset < file_size
            and data_end <= file_size
        )

        if range_ok:
            result["range_valid"] += 1
        else:
            result["range_invalid"] += 1
            if len(issues) < 30:
                issues.append(
                    f"#{i} {name!r}：资源范围 "
                    f"0x{data_offset:X}..0x{data_end:X} "
                    f"超出文件或大小为零"
                )

        if previous_offset is not None and offset_units < previous_offset:
            monotonic = False

        previous_offset = offset_units

        entries.append({
            "index": i,
            "record_offset_hex": f"0x{pos:X}",
            "name": name,
            "offset_units": offset_units,
            "data_offset": data_offset,
            "data_offset_hex": f"0x{data_offset:X}",
            "size": declared_size,
            "data_end": data_end,
            "range_valid": range_ok,
            "decode_issue": decode_issue,
        })

        if (i + 1) % 500 == 0:
            say(f"    已解析 {i + 1:,} 条记录……")

    result["parsed_entries"] = len(entries)
    result["terminator_offset"] = (
        f"0x{terminator:X}" if terminator is not None else None
    )
    result["monotonic_offsets"] = monotonic

    # 只有解析结构、终止记录、资源范围等指标基本合理，
    # 才标记为“与 DATA0 格式相符”；不代表格式已完全确认。
    layout_match = (
        len(entries) > 0
        and terminator is not None
        and result["range_invalid"] == 0
        and result["decode_warnings"] == 0
        and monotonic
    )

    result["layout_match"] = layout_match

    if layout_match:
        result["status"] = "DATA0_LAYOUT_MATCH"
        result["notes"].append(
            "与 DATA0 的 32 字节记录格式相符，仍需核对实际资源内容"
        )
    elif len(entries) == 0:
        result["status"] = "NO_ENTRIES"
        result["notes"].append("没有解析到有效记录")
    else:
        result["status"] = "NEEDS_REVIEW"
        result["notes"].append(
            "与 DATA0 格式不完全吻合；不能据此断定文件损坏或格式不同"
        )

    result["notes"].extend(issues)
    result["elapsed_seconds"] = round(time.time() - started, 3)

    say(f"  解析记录数：{len(entries):,}")
    say(f"  索引终止位置：{result['terminator_offset']}")
    say(
        f"  资源范围：有效 {result['range_valid']:,}，"
        f"异常 {result['range_invalid']:,}"
    )
    say(f"  偏移量递增：{'是' if monotonic else '否'}")
    say(f"  判断结果：{result['status']}")
    say(f"  本文件耗时：{result['elapsed_seconds']} 秒")

    return result, entries


def main():
    parser = argparse.ArgumentParser(
        description="只读诊断 DATA0-DATA3 的外层索引结构"
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    if not args.root.is_dir():
        raise SystemExit(f"输入目录不存在：{args.root}")

    args.out.mkdir(parents=True, exist_ok=True)

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "input_directory": str(args.root),
        "output_directory": str(args.out),
        "method": "按 DATA0 已知格式进行有限范围索引诊断；不修改原始文件",
        "files": [],
    }

    all_entries = []
    total_started = time.time()

    say("=" * 68)
    say("DATA0-DATA3 外层索引诊断 V2")
    say("模式：只读；不拆包、不修改原始 DAT、不计算整包哈希")
    say(f"输入目录：{args.root}")
    say(f"输出目录：{args.out}")
    say("=" * 68)

    for filename in ("DATA0.DAT", "DATA1.DAT", "DATA2.DAT", "DATA3.DAT"):
        say()
        say(f"正在检查：{filename}")

        result, entries = inspect_dat(args.root / filename)
        report["files"].append(result)

        for entry in entries:
            entry["file"] = filename
            all_entries.append(entry)

        # 每检查完一个包，立即更新 JSON，避免中断后完全没有结果。
        report["elapsed_seconds"] = round(
            time.time() - total_started, 3
        )
        (args.out / "DATA0-DATA3外层诊断.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    csv_path = args.out / "DATA0-DATA3索引记录.csv"
    fields = [
        "file", "index", "record_offset_hex", "name",
        "offset_units", "data_offset", "data_offset_hex",
        "size", "data_end", "range_valid", "decode_issue",
    ]

    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(all_entries)

    lines = [
        "DATA0-DATA3 外层索引诊断 V2",
        "=" * 68,
        f"生成时间：{report['generated_at']}",
        f"输入目录：{args.root}",
        "说明：本次不计算整包哈希；只读取每个 DAT 开头最多 2 MiB。",
        "DATA0 格式参照：32 字节记录；偏移量为 2048 字节扇区单位。",
        "",
    ]

    for r in report["files"]:
        lines.extend([
            f"[{r['file']}]",
            f"状态：{r['status']}",
            f"文件大小：{r['file_size']} ({r['file_size_hex']})",
            f"已读取索引候选区：{r['index_read_bytes']} 字节",
            f"解析记录数：{r['parsed_entries']}",
            f"终止位置：{r['terminator_offset']}",
            f"有效资源范围：{r['range_valid']}",
            f"异常资源范围：{r['range_invalid']}",
            f"偏移量递增：{r['monotonic_offsets']}",
            f"文件耗时：{r['elapsed_seconds']} 秒",
        ])

        for note in r["notes"][:30]:
            lines.append(f"  - {note}")

        lines.append("")

    lines.extend([
        f"总耗时：{round(time.time() - total_started, 3)} 秒",
        f"索引记录 CSV：{csv_path}",
        f"JSON 报告：{args.out / 'DATA0-DATA3外层诊断.json'}",
    ])

    txt_path = args.out / "DATA0-DATA3外层诊断报告.txt"
    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    say()
    say("=" * 68)
    say("诊断结束")
    say(f"文本报告：{txt_path}")
    say(f"索引记录：{csv_path}")
    say(f"JSON 报告：{args.out / 'DATA0-DATA3外层诊断.json'}")
    say(f"总耗时：{round(time.time() - total_started, 3)} 秒")
    say("=" * 68)


if __name__ == "__main__":
    main()
