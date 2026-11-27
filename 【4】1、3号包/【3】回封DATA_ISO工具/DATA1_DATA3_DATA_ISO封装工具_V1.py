# -*- coding: utf-8 -*-
"""
DATA1_DATA3_DATA_ISO封装工具_V1.py

用途：
  在 PSS 批量回封完成后，独立完成：
  1. 从用户指定的解压目录读取 DATA1.DAT / DATA3.DAT；
  2. 将它们与本次指定输入 ISO 内的 DATA1.DAT / DATA3.DAT 做 SHA256 一致性校验；
  3. 解析 DATA1 / DATA3 的 32 字节外层索引；
  4. 将 reencode 目录中存在且匹配索引的 PSS 等长写入原资源槽位；
  5. 输出新的 DATA1.DAT / DATA3.DAT；
  6. 将两个新 DAT 原位写入输入 ISO 的副本；
  7. 回读验证两个 DAT 的 SHA256，输出独立 ISO 和 JSON 报告。

安全原则：
  - --iso、--data-root、--output-iso 必须由用户每次明确指定。
  - 输入 ISO 和原始 DATA 文件永不修改。
  - DATA 文件以本次输入 ISO 中的内容为准；--data-root 中的 DAT 必须与 ISO 内部逐字节一致。
  - 不改变索引、不改变 DAT 长度、不改变资源槽长度；替换 PSS 必须与索引记录大小严格相等。
  - 只替换 reencode 目录中存在且匹配的 PSS；其余资源原样保留。
  - 输出 DAT、报告、临时文件、ISO 均不静默覆盖；发现同名文件立即停止。
  - ISO 内部路径默认 DATA1.DAT / DATA3.DAT，可通过参数指定。

推荐命令（PowerShell / CMD 均可，路径请按实际情况修改）：

python DATA1_DATA3_DATA_ISO封装工具_V1.py ^
  --iso "S:\\SaiKano\\拆包工作\\原始镜像\\Saishuu Heiki Kanojo.iso" ^
  --data-root "S:\\SaiKano\\拆包工作\\原始镜像\\Saishuu Heiki Kanojo" ^
  --data1-reencode "S:\\SaiKano\\拆包工作\\DATA1_preview\\reencode" ^
  --data3-reencode "S:\\SaiKano\\拆包工作\\DATA3_preview\\reencode" ^
  --output-dir "S:\\SaiKano\\拆包工作\\测试镜像_V3" ^
  --output-iso "S:\\SaiKano\\拆包工作\\测试镜像_V3\\Saishuu Heiki Kanojo_DATA1_DATA3测试_V1.iso"

累计更新：
  第二次运行时，把 --iso 改为上一次生成的 ISO；同时先将该 ISO 解压/提取到一个新的目录，
  并把 --data-root 指向该新目录。这样解压目录中的 DAT 与输入 ISO 一致性检查才能通过，
  不会把旧版 DATA1/DATA3 写回新 ISO。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import sys
from pathlib import Path
from typing import BinaryIO

SECTOR_SIZE = 2048
RECORD_SIZE = 32
INDEX_READ_SIZE = 2 * 1024 * 1024
COPY_CHUNK = 8 * 1024 * 1024

BASE = Path(r"S:\SaiKano\拆包工作")
DEFAULT_DATA1_REENCODE = BASE / "DATA1_preview" / "reencode"
DEFAULT_DATA3_REENCODE = BASE / "DATA3_preview" / "reencode"
DEFAULT_OUTPUT_DIR = BASE / "测试镜像_V3"


def log(message: str) -> None:
    print(message, flush=True)


def normalize_path(value: str) -> str:
    return value.replace("\\", "/").strip("/").casefold()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(COPY_CHUNK)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def sha256_region(path: Path, offset: int, size: int) -> str:
    h = hashlib.sha256()
    remaining = size
    with path.open("rb") as f:
        f.seek(offset)
        while remaining:
            block = f.read(min(COPY_CHUNK, remaining))
            if not block:
                raise IOError(f"读取区域提前结束：{path} offset=0x{offset:X}")
            h.update(block)
            remaining -= len(block)
    return h.hexdigest()


def copy_file_exclusive(source: Path, destination: Path) -> None:
    """复制到新文件；目标存在时不覆盖。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(f"目标已存在，拒绝覆盖：{destination}")
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst, length=COPY_CHUNK)
        dst.flush()
        os.fsync(dst.fileno())


def parse_data_index(dat_path: Path) -> tuple[list[dict], int]:
    dat_size = dat_path.stat().st_size
    with dat_path.open("rb") as f:
        header = f.read(INDEX_READ_SIZE)
    if len(header) < RECORD_SIZE:
        raise ValueError(f"DAT 文件过小，无法读取索引：{dat_path}")

    entries: list[dict] = []
    terminator = None
    for pos in range(0, len(header) - RECORD_SIZE + 1, RECORD_SIZE):
        record = header[pos:pos + RECORD_SIZE]
        raw_name = record[8:32]
        raw_base_name = raw_name.split(b"\x00", 1)[0]
        if not raw_base_name:
            terminator = pos
            # 终止记录必须为全零，避免将损坏记录误判为终止符。
            if any(record):
                raise ValueError(f"索引终止记录并非全零：{dat_path} @ 0x{pos:X}")
            break
        try:
            name = raw_base_name.decode("ascii", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"索引路径不是 ASCII：{dat_path} @ 0x{pos:X}") from exc
        offset_units, size = struct.unpack_from("<II", record, 0)
        if offset_units <= 0 or size <= 0:
            raise ValueError(f"索引记录偏移/大小为零：{name} @ 0x{pos:X}")
        if b"\x00" not in raw_name and len(raw_name) == 24:
            # 允许恰好 24 字节且无 NUL 的合法路径，但不允许路径字段外溢。
            pass
        data_offset = offset_units * SECTOR_SIZE
        data_end = data_offset + size
        if data_end > dat_size:
            raise ValueError(
                f"资源越过 DAT 文件边界：{name}; end={data_end:,}; DAT={dat_size:,}"
            )
        entries.append({
            "index": len(entries) + 1,
            "record_offset": pos,
            "name": name,
            "normalized_name": normalize_path(name),
            "offset_units": offset_units,
            "data_offset": data_offset,
            "size": size,
            "data_end": data_end,
        })

    if terminator is None:
        raise ValueError(
            f"在前 {INDEX_READ_SIZE:,} bytes 内未找到索引终止记录：{dat_path}"
        )
    if not entries:
        raise ValueError(f"索引为空：{dat_path}")

    names = [e["normalized_name"] for e in entries]
    if len(names) != len(set(names)):
        duplicates = sorted({n for n in names if names.count(n) > 1})
        raise ValueError(f"索引存在重复路径：{dat_path}: {duplicates[:10]}")

    # 按实际资源区间排序检查重叠，不要求索引顺序等同于物理偏移顺序。
    intervals = sorted(entries, key=lambda e: (e["data_offset"], e["data_end"]))
    for previous, current in zip(intervals, intervals[1:]):
        if current["data_offset"] < previous["data_end"]:
            raise ValueError(
                "资源区间发生重叠："
                f"{previous['name']} [0x{previous['data_offset']:X},0x{previous['data_end']:X}) 与 "
                f"{current['name']} [0x{current['data_offset']:X},0x{current['data_end']:X})"
            )

    return entries, terminator


def collect_replacements(reencode_dir: Path, entries: list[dict]) -> tuple[list[dict], list[str]]:
    if not reencode_dir.is_dir():
        raise FileNotFoundError(f"PSS 回封目录不存在：{reencode_dir}")

    index_map = {e["normalized_name"]: e for e in entries}
    pss_files = sorted(p for p in reencode_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".pss")
    # 允许某个包本批次没有待替换 PSS：此时仍构建一份原样 DAT，
    # 但在终端和报告中明确显示 replacement_count=0。
    replacements = []
    unmatched = []
    seen = set()
    for path in pss_files:
        relative = path.relative_to(reencode_dir).as_posix()
        key = normalize_path(relative)
        if key in seen:
            raise ValueError(f"回封目录存在重复相对路径：{relative}")
        seen.add(key)
        entry = index_map.get(key)
        if entry is None:
            unmatched.append(relative)
            continue
        actual_size = path.stat().st_size
        if actual_size != entry["size"]:
            raise ValueError(
                f"PSS 与原始资源槽大小不一致，停止整个 DATA 构建：{relative}\n"
                f"索引大小：{entry['size']:,} bytes；回封文件：{actual_size:,} bytes"
            )
        replacements.append({
            "entry": entry,
            "path": path,
            "relative": relative,
            "size": actual_size,
            "sha256": sha256_file(path),
        })

    if unmatched:
        raise ValueError(
            f"回封目录中有 {len(unmatched)} 个 PSS 不在 DAT 索引中，拒绝忽略：\n" +
            "\n".join(unmatched[:30])
        )
    return replacements, []


def build_one_dat(source_dat: Path, reencode_dir: Path, output_dat: Path) -> dict:
    if not source_dat.is_file():
        raise FileNotFoundError(f"原始 DAT 不存在：{source_dat}")
    if output_dat.exists():
        raise FileExistsError(f"输出 DAT 已存在，拒绝覆盖：{output_dat}")

    log(f"\n解析索引：{source_dat.name}")
    entries, terminator = parse_data_index(source_dat)
    replacements, _ = collect_replacements(reencode_dir, entries)
    log(f"  索引记录：{len(entries)}；终止位置：0x{terminator:X}")
    log(f"  待替换 PSS：{len(replacements)}")

    temp_dat = output_dat.with_name(output_dat.name + ".building")
    if temp_dat.exists():
        raise FileExistsError(f"临时 DAT 已存在，请先人工检查：{temp_dat}")
    output_dat.parent.mkdir(parents=True, exist_ok=True)

    try:
        copy_file_exclusive(source_dat, temp_dat)
        if temp_dat.stat().st_size != source_dat.stat().st_size:
            raise IOError("复制 DAT 后文件长度不一致。")

        with temp_dat.open("r+b") as dst:
            for i, item in enumerate(replacements, 1):
                entry = item["entry"]
                log(f"  [{i}/{len(replacements)}] 写入 {entry['name']} ({item['size']:,} bytes)")
                with item["path"].open("rb") as src:
                    dst.seek(entry["data_offset"])
                    remaining = item["size"]
                    while remaining:
                        block = src.read(min(COPY_CHUNK, remaining))
                        if not block:
                            raise IOError(f"替换 PSS 读取提前结束：{item['path']}")
                        dst.write(block)
                        remaining -= len(block)
            dst.flush()
            os.fsync(dst.fileno())

        # 回读每个替换区，并确认索引区域及 DAT 总长度保持不变。
        for item in replacements:
            entry = item["entry"]
            got = sha256_region(temp_dat, entry["data_offset"], entry["size"])
            if got != item["sha256"]:
                raise IOError(f"写入后 SHA256 不匹配：{entry['name']}")

        with source_dat.open("rb") as src, temp_dat.open("rb") as dst:
            src_index = src.read(terminator + RECORD_SIZE)
            dst_index = dst.read(terminator + RECORD_SIZE)
        if src_index != dst_index:
            raise IOError("DAT 索引区域发生变化。")
        if temp_dat.stat().st_size != source_dat.stat().st_size:
            raise IOError("输出 DAT 总长度发生变化。")

        # 再次解析输出索引，确保仍可完整识别。
        out_entries, out_terminator = parse_data_index(temp_dat)
        if out_terminator != terminator or len(out_entries) != len(entries):
            raise IOError("输出 DAT 索引重解析结果与原始索引不一致。")

        os.replace(temp_dat, output_dat)
    except Exception:
        # 保留 .building 供排查，不自动删除大文件；正式输出 DAT 不会出现。
        raise

    return {
        "source_dat": str(source_dat),
        "output_dat": str(output_dat),
        "source_size": source_dat.stat().st_size,
        "output_size": output_dat.stat().st_size,
        "index_entry_count": len(entries),
        "index_terminator_offset": terminator,
        "index_region_unchanged": True,
        "replacement_count": len(replacements),
        "replacements": [
            {
                "path": item["entry"]["name"],
                "record_offset": item["entry"]["record_offset"],
                "data_offset": item["entry"]["data_offset"],
                "size": item["size"],
                "input_file": str(item["path"]),
                "sha256_input": item["sha256"],
                "sha256_output_region": sha256_region(
                    output_dat, item["entry"]["data_offset"], item["size"]
                ),
                "sha256_match": True,
            }
            for item in replacements
        ],
        "output_sha256": sha256_file(output_dat),
    }


def u32le(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def u32be(data: bytes, offset: int) -> int:
    return struct.unpack_from(">I", data, offset)[0]


def read_iso_directory(f: BinaryIO, lba: int, size: int) -> list[dict]:
    f.seek(lba * SECTOR_SIZE)
    data = f.read(size)
    if len(data) != size:
        raise IOError(f"ISO 目录读取不完整：LBA={lba} size={size}")
    entries = []
    pos = 0
    while pos < len(data):
        record_length = data[pos]
        if record_length == 0:
            pos = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
            continue
        if record_length < 34 or pos + record_length > len(data):
            raise ValueError(f"ISO 目录记录长度异常：LBA={lba} offset={pos}")
        record = data[pos:pos + record_length]
        extent_lba = u32le(record, 2)
        extent_lba_be = u32be(record, 6)
        data_length = u32le(record, 10)
        data_length_be = u32be(record, 14)
        if extent_lba != extent_lba_be or data_length != data_length_be:
            raise ValueError("ISO 目录记录双端序字段不一致，拒绝继续。")
        flags = record[25]
        name_length = record[32]
        if 33 + name_length > record_length:
            raise ValueError("ISO 文件名长度越界。")
        raw_name = record[33:33 + name_length]
        if raw_name not in (b"\x00", b"\x01"):
            name = raw_name.decode("ascii", errors="strict").split(";")[0]
            entries.append({
                "name": name,
                "lba": extent_lba,
                "size": data_length,
                "flags": flags,
                "is_directory": bool(flags & 0x02),
                "multi_extent": bool(flags & 0x80),
            })
        pos += record_length
    return entries


def locate_iso_file(iso_path: Path, internal_path: str) -> dict:
    parts = [p for p in internal_path.replace("\\", "/").split("/") if p]
    if not parts:
        raise ValueError("ISO 内部路径为空。")
    with iso_path.open("rb") as f:
        f.seek(16 * SECTOR_SIZE)
        pvd = f.read(SECTOR_SIZE)
        if len(pvd) != SECTOR_SIZE or pvd[1:6] != b"CD001" or pvd[6] != 1:
            raise ValueError("输入文件不是可识别的 ISO9660 Primary Volume Descriptor。")
        root_record = pvd[156:]
        if root_record[0] < 34:
            raise ValueError("ISO 根目录记录异常。")
        current_lba = u32le(root_record, 2)
        current_size = u32le(root_record, 10)
        if current_lba != u32be(root_record, 6) or current_size != u32be(root_record, 14):
            raise ValueError("ISO 根目录记录双端序字段不一致。")
        for index, part in enumerate(parts):
            matches = [e for e in read_iso_directory(f, current_lba, current_size)
                       if e["name"].upper() == part.upper()]
            if len(matches) != 1:
                raise FileNotFoundError(
                    f"ISO 路径段匹配数量不是 1：{part}，匹配数={len(matches)}"
                )
            entry = matches[0]
            if entry["multi_extent"]:
                raise ValueError(f"ISO 目标为多段文件记录，当前版本不支持：{part}")
            if index < len(parts) - 1:
                if not entry["is_directory"]:
                    raise ValueError(f"ISO 路径中间段不是目录：{part}")
                current_lba, current_size = entry["lba"], entry["size"]
            else:
                if entry["is_directory"]:
                    raise ValueError(f"ISO 目标路径指向目录：{part}")
                return entry
    raise RuntimeError("ISO 文件定位失败。")


def compare_iso_region_to_file(iso_path: Path, iso_entry: dict, local_file: Path) -> str:
    local_size = local_file.stat().st_size
    if local_size != iso_entry["size"]:
        raise ValueError(
            f"解压目录文件与 ISO 内文件长度不一致：{local_file.name}\n"
            f"解压目录：{local_size:,} bytes；ISO：{iso_entry['size']:,} bytes"
        )
    iso_offset = iso_entry["lba"] * SECTOR_SIZE
    iso_hash = sha256_region(iso_path, iso_offset, iso_entry["size"])
    local_hash = sha256_file(local_file)
    if iso_hash != local_hash:
        raise ValueError(
            f"解压目录中的 {local_file.name} 与本次输入 ISO 不一致。\n"
            "请先从本次输入 ISO 重新提取 DATA 文件，再运行封装；这样可避免累计更新时覆盖旧成果。\n"
            f"ISO SHA256：{iso_hash}\n解压文件 SHA256：{local_hash}"
        )
    return iso_hash


def write_iso(source_iso: Path, output_iso: Path, data_items: list[tuple[Path, str, dict]]) -> dict:
    source_iso = source_iso.resolve()
    output_iso = output_iso.resolve()
    if source_iso == output_iso:
        raise ValueError("输出 ISO 不能与输入 ISO 相同。")
    if output_iso.exists():
        raise FileExistsError(f"输出 ISO 已存在，拒绝覆盖：{output_iso}")
    temp_iso = output_iso.with_name(output_iso.name + ".building")
    if temp_iso.exists():
        raise FileExistsError(f"ISO 临时文件已存在，请先人工检查：{temp_iso}")

    iso_size = source_iso.stat().st_size
    # 确认目标区间彼此不重叠，且不越过 ISO 边界。
    ranges = []
    for dat_path, internal_path, entry in data_items:
        offset = entry["lba"] * SECTOR_SIZE
        size = entry["size"]
        if dat_path.stat().st_size != size:
            raise ValueError(
                f"本地 {dat_path.name} 与 ISO 内部文件大小不一致："
                f"{dat_path.stat().st_size:,} vs {size:,}"
            )
        if offset + size > iso_size:
            raise ValueError(f"ISO 写入区域越界：{internal_path}")
        ranges.append((offset, offset + size, internal_path))
    ranges.sort()
    for a, b in zip(ranges, ranges[1:]):
        if b[0] < a[1]:
            raise ValueError(f"ISO 内目标文件区域重叠：{a[2]} / {b[2]}")

    output_iso.parent.mkdir(parents=True, exist_ok=True)
    try:
        copy_file_exclusive(source_iso, temp_iso)
        write_results = []
        with temp_iso.open("r+b") as dst:
            for dat_path, internal_path, entry in data_items:
                offset = entry["lba"] * SECTOR_SIZE
                log(f"写入 ISO：{internal_path} @ LBA {entry['lba']}")
                with dat_path.open("rb") as src:
                    dst.seek(offset)
                    written = 0
                    while True:
                        block = src.read(COPY_CHUNK)
                        if not block:
                            break
                        dst.write(block)
                        written += len(block)
                if written != entry["size"]:
                    raise IOError(f"ISO 写入字节数不匹配：{internal_path}")
                dst.flush()
                os.fsync(dst.fileno())
                expected_hash = sha256_file(dat_path)
                actual_hash = sha256_region(temp_iso, offset, entry["size"])
                if expected_hash != actual_hash:
                    raise IOError(f"ISO 回读 SHA256 不匹配：{internal_path}")
                write_results.append({
                    "iso_internal_path": internal_path,
                    "lba": entry["lba"],
                    "byte_offset": offset,
                    "size": entry["size"],
                    "input_dat_sha256": expected_hash,
                    "iso_readback_sha256": actual_hash,
                    "sha256_match": True,
                })
        if temp_iso.stat().st_size != iso_size:
            raise IOError("输出 ISO 总长度与输入 ISO 不一致。")
        os.replace(temp_iso, output_iso)
    except Exception:
        # 保留临时文件，便于排查；不将未验证 ISO 伪装成正式输出。
        raise

    return {
        "source_iso": str(source_iso),
        "output_iso": str(output_iso),
        "source_iso_size": iso_size,
        "output_iso_size": output_iso.stat().st_size,
        "iso_size_unchanged": True,
        "writes": write_results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="将 DATA1/DATA3 回封 PSS 写入 DATA 包，并将 DATA 包原位写入 ISO。"
    )
    parser.add_argument("--iso", type=Path, required=True,
                        help="本次输入 ISO；累计更新时填写上一次生成的 ISO。")
    parser.add_argument("--data-root", type=Path, required=True,
                        help="从本次输入 ISO 解压/提取出的目录，必须含 DATA1.DAT、DATA3.DAT。")
    parser.add_argument("--data1-reencode", type=Path, default=DEFAULT_DATA1_REENCODE,
                        help="DATA1 PSS 批量回封输出目录。")
    parser.add_argument("--data3-reencode", type=Path, default=DEFAULT_DATA3_REENCODE,
                        help="DATA3 PSS 批量回封输出目录。")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                        help="新 DATA 文件和 JSON 报告输出目录。")
    parser.add_argument("--output-iso", type=Path, required=True,
                        help="新 ISO 输出完整路径，必须与输入 ISO 不同且尚不存在。")
    parser.add_argument("--iso-data1-path", default="DATA1.DAT",
                        help="ISO 内 DATA1 路径，默认 DATA1.DAT。")
    parser.add_argument("--iso-data3-path", default="DATA3.DAT",
                        help="ISO 内 DATA3 路径，默认 DATA3.DAT。")
    parser.add_argument("--data1-name", default="DATA1.DAT",
                        help="解压目录中的 DATA1 文件名，默认 DATA1.DAT。")
    parser.add_argument("--data3-name", default="DATA3.DAT",
                        help="解压目录中的 DATA3 文件名，默认 DATA3.DAT。")
    args = parser.parse_args()

    source_iso = args.iso.resolve()
    data_root = args.data_root.resolve()
    output_dir = args.output_dir.resolve()
    output_iso = args.output_iso.resolve()
    if not source_iso.is_file():
        raise FileNotFoundError(f"输入 ISO 不存在：{source_iso}")
    if not data_root.is_dir():
        raise FileNotFoundError(f"解压 DATA 目录不存在：{data_root}")

    data1_source = data_root / args.data1_name
    data3_source = data_root / args.data3_name
    if not data1_source.is_file() or not data3_source.is_file():
        raise FileNotFoundError(
            "解压目录必须同时包含 DATA1.DAT 和 DATA3.DAT。\n"
            f"DATA1：{data1_source}\nDATA3：{data3_source}"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    out_data1 = output_dir / "DATA1.DAT"
    out_data3 = output_dir / "DATA3.DAT"
    report_path = output_dir / "DATA1_DATA3_DATA_ISO_build_report.json"
    if report_path.exists():
        raise FileExistsError(f"报告文件已存在，拒绝覆盖：{report_path}")
    if output_iso.exists():
        raise FileExistsError(f"输出 ISO 已存在，拒绝覆盖：{output_iso}")
    if output_iso.with_name(output_iso.name + ".building").exists():
        raise FileExistsError(
            f"ISO 临时文件已存在，请先人工检查：{output_iso.with_name(output_iso.name + '.building')}"
        )
    if (output_dir / "DATA1.DAT.building").exists() or (output_dir / "DATA3.DAT.building").exists():
        raise FileExistsError("输出目录中存在 DAT 临时文件 .building，请先人工检查。")

    log("=" * 76)
    log("DATA1 + DATA3 外层封装 / ISO 原位写入工具 V1")
    log("=" * 76)
    log(f"输入 ISO：{source_iso}")
    log(f"解压目录：{data_root}")
    log(f"输出目录：{output_dir}")
    log(f"输出 ISO：{output_iso}")

    # 先定位并验证输入 ISO 内两个 DAT，防止旧解压目录破坏累计更新。
    log("\n[1/5] 定位 ISO 内 DATA1 / DATA3")
    iso_entry1 = locate_iso_file(source_iso, args.iso_data1_path)
    iso_entry3 = locate_iso_file(source_iso, args.iso_data3_path)
    log(f"DATA1：LBA={iso_entry1['lba']} size={iso_entry1['size']:,}")
    log(f"DATA3：LBA={iso_entry3['lba']} size={iso_entry3['size']:,}")

    log("\n[2/5] 验证解压目录与本次输入 ISO 一致")
    data1_iso_hash = compare_iso_region_to_file(source_iso, iso_entry1, data1_source)
    data3_iso_hash = compare_iso_region_to_file(source_iso, iso_entry3, data3_source)
    log("DATA1 / DATA3 与输入 ISO 的 SHA256 均一致。")

    # 两个 DAT 都先完成构建前检查，再分别输出；若任一输出已存在，前置拒绝覆盖。
    if out_data1.exists() or out_data3.exists():
        raise FileExistsError(
            "输出目录中 DATA1.DAT 或 DATA3.DAT 已存在。为防止覆盖，请指定新的 --output-dir。\n"
            f"DATA1：{out_data1}\nDATA3：{out_data3}"
        )
    log("\n[3/5] 构建 DATA1")
    result_data1 = build_one_dat(data1_source, args.data1_reencode.resolve(), out_data1)
    log("\n[4/5] 构建 DATA3")
    result_data3 = build_one_dat(data3_source, args.data3_reencode.resolve(), out_data3)

    log("\n[5/5] 将 DATA1 / DATA3 写入新 ISO 并回读验证")
    # 先检查 ISO 内部路径，随后写入新 ISO。
    iso_result = write_iso(
        source_iso,
        output_iso,
        [
            (out_data1, args.iso_data1_path, iso_entry1),
            (out_data3, args.iso_data3_path, iso_entry3),
        ],
    )

    report = {
        "status": "SUCCESS",
        "tool": "DATA1_DATA3_DATA_ISO封装工具_V1",
        "source_iso": str(source_iso),
        "data_root": str(data_root),
        "data_root_matches_input_iso": True,
        "data1_source_sha256_matches_iso": True,
        "data3_source_sha256_matches_iso": True,
        "data1_source_sha256": data1_iso_hash,
        "data3_source_sha256": data3_iso_hash,
        "data1": result_data1,
        "data3": result_data3,
        "iso_write": iso_result,
        "original_iso_modified": False,
        "source_dat_files_modified": False,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    log("\n" + "=" * 76)
    log("DATA1 / DATA3 / ISO 封装完成")
    log("=" * 76)
    log(f"DATA1：{out_data1} ({out_data1.stat().st_size:,} bytes)")
    log(f"DATA3：{out_data3} ({out_data3.stat().st_size:,} bytes)")
    log(f"ISO：{output_iso} ({output_iso.stat().st_size:,} bytes)")
    log(f"报告：{report_path}")
    log("索引：未修改；资源槽：等长原位替换；ISO 回读 SHA256：通过")
    log("输入 ISO 和解压目录中的原始 DAT：未修改")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log("\n[失败] " + str(exc))
        log("未将失败结果标记为成功。若存在 .building 临时文件，请先检查后再手动处理。")
        raise
