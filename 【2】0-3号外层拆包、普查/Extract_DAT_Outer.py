
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Extract_DAT_Outer.py
《最终兵器彼女》PS2 DAT 通用外层拆包器

支持 DATA0.DAT、DATA1.DAT、DATA2.DAT、DATA3.DAT。
通过命令行参数选择要拆的数据包。

已知外层索引格式：
  每条记录 32 bytes
  [0:4] 资源偏移，little-endian，单位为 2048-byte 扇区
  [4:8] 资源大小，little-endian，单位为 bytes
  [8:32] CP932 文件名，最多 24 bytes

示例：
  py Extract_DAT_Outer.py --packages DATA1
  py Extract_DAT_Outer.py --packages DATA1 DATA2 DATA3
  py Extract_DAT_Outer.py --packages DATA0 DATA1 DATA2 DATA3

特点：
  1. 每个 DAT 独立提取目录、独立 Manifest。
  2. 保留原有目录层级。
  3. 自动处理重复文件名，避免覆盖。
  4. 检查资源范围、文件名和路径安全。
  5. 实时显示处理进度。
  6. 输出 TXT 汇总报告。
  7. 不修改原始 DAT。
  8. 不覆盖非空的输出目录。
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path, PureWindowsPath


# ============================================================
# 默认路径：可以通过命令行参数覆盖
# ============================================================

INPUT_ROOT = Path(
    r"S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo"
)

OUTPUT_ROOT = Path(r"S:\SaiKano\拆包工作")

RECORD_SIZE = 32
SECTOR_SIZE = 2048
MAX_INDEX_BYTES = 16 * 1024 * 1024
COPY_BUFFER_SIZE = 1024 * 1024
PROGRESS_INTERVAL = 25


def log(message: str) -> None:
    print(message, flush=True)


# ============================================================
# 索引解析
# ============================================================

def decode_name(raw: bytes) -> str:
    """将 24-byte 文件名字段按 CP932 解码。"""
    raw = raw.split(b"\x00", 1)[0]

    if not raw:
        return ""

    return raw.decode("cp932", errors="strict")


def parse_record(record: bytes):
    """解析一条 32-byte 索引记录。"""
    offset_units = int.from_bytes(record[0:4], "little")
    size = int.from_bytes(record[4:8], "little")
    raw_name = record[8:32]

    return offset_units, size, raw_name


def read_index(source_path: Path):
    """
    读取索引，遇到 offset=0、size=0、空文件名时终止。
    返回记录列表、终止位置和源文件大小。
    """
    file_size = source_path.stat().st_size
    scan_limit = min(file_size, MAX_INDEX_BYTES)

    records = []
    terminator_offset = None

    with source_path.open("rb") as f:
        pos = 0

        while pos + RECORD_SIZE <= scan_limit:
            f.seek(pos)
            record = f.read(RECORD_SIZE)

            if len(record) != RECORD_SIZE:
                break

            offset_units, size, raw_name = parse_record(record)
            raw_name_without_nul = raw_name.split(b"\x00", 1)[0]

            if (
                offset_units == 0
                and size == 0
                and not raw_name_without_nul
            ):
                terminator_offset = pos
                break

            try:
                name = decode_name(raw_name)
                decode_error = ""
            except UnicodeDecodeError as exc:
                name = ""
                decode_error = (
                    f"CP932 文件名解码失败：{exc}"
                )

            records.append({
                "index": len(records) + 1,
                "record_offset": pos,
                "offset_units": offset_units,
                "data_offset": offset_units * SECTOR_SIZE,
                "size": size,
                "name": name,
                "decode_error": decode_error,
            })

            pos += RECORD_SIZE

    if terminator_offset is None:
        raise RuntimeError(
            f"未找到索引终止记录。扫描范围："
            f"0x0–0x{scan_limit:X}"
        )

    return records, terminator_offset, file_size


# ============================================================
# 路径安全及重名处理
# ============================================================

def safe_relative_path(name: str) -> Path:
    """
    校验 DAT 内的资源路径。
    拒绝绝对路径、盘符路径、.. 跳转和 Windows 非法文件名。
    """
    if not name:
        raise ValueError("文件名为空")

    if "\x00" in name:
        raise ValueError("文件名包含 NUL 字符")

    normalized = name.replace("/", "\\")
    win_path = PureWindowsPath(normalized)

    if win_path.is_absolute() or win_path.drive or win_path.root:
        raise ValueError("拒绝绝对路径或盘符路径")

    parts = win_path.parts

    if not parts:
        raise ValueError("路径为空")

    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("路径包含不安全的目录段")

    invalid_chars = set('<>:"|?*')
    reserved_names = (
        {"CON", "PRN", "AUX", "NUL"}
        | {f"COM{i}" for i in range(1, 10)}
        | {f"LPT{i}" for i in range(1, 10)}
    )

    for part in parts:
        if any(ord(ch) < 32 or ch in invalid_chars for ch in part):
            raise ValueError(f"文件名含非法字符：{part!r}")

        if part.endswith((" ", ".")):
            raise ValueError(f"文件名以空格或句点结尾：{part!r}")

        stem = part.split(".", 1)[0].upper()
        if stem in reserved_names:
            raise ValueError(f"Windows 保留名称：{part!r}")

    return Path(*parts)


def make_unique_path(
    relative_path: Path,
    output_root: Path,
    used_paths: set[str],
):
    """
    返回绝对输出路径和备注。
    同名文件自动添加 __dup0002 等后缀。
    不覆盖已有文件。
    """
    candidate = output_root / relative_path

    def relative_key(path: Path) -> str:
        return path.relative_to(output_root).as_posix().casefold()

    def check_parent_conflict(path: Path) -> None:
        """
        如果目标路径的某个父目录已经是普通文件，
        则无法通过修改末级文件名解决，直接报告异常。
        """
        parent = path.parent

        while parent != output_root:
            if parent.exists() and not parent.is_dir():
                raise ValueError(
                    "路径冲突：父路径已经是文件，无法创建子目录："
                    f"{parent}"
                )
            if parent == parent.parent:
                break
            parent = parent.parent

    check_parent_conflict(candidate)

    if (
        relative_key(candidate) not in used_paths
        and not candidate.exists()
    ):
        used_paths.add(relative_key(candidate))
        return candidate, ""

    original = candidate
    number = 2

    while True:
        suffix = f"__dup{number:04d}"
        candidate = original.with_name(
            f"{original.stem}{suffix}{original.suffix}"
        )

        check_parent_conflict(candidate)

        if (
            relative_key(candidate) not in used_paths
            and not candidate.exists()
        ):
            used_paths.add(relative_key(candidate))

            note = (
                "重名或路径冲突，已改名为："
                + candidate.relative_to(output_root).as_posix()
            )
            return candidate, note

        number += 1


# ============================================================
# 输出目录安全
# ============================================================

def prepare_output_dir(output_dir: Path) -> None:
    """
    允许目标目录不存在，或已经存在但为空。
    如果目录非空则停止，避免覆盖已有结果。
    """
    if output_dir.exists():
        if not output_dir.is_dir():
            raise RuntimeError(
                f"输出路径不是目录：{output_dir}"
            )

        if any(output_dir.iterdir()):
            raise RuntimeError(
                "输出目录非空，为防止覆盖，停止提取：\n"
                f"  {output_dir}\n"
                "请另选一个新的输出根目录，或先自行备份并移走旧结果。"
            )
    else:
        output_dir.mkdir(parents=True, exist_ok=False)


def precheck_output_dirs(packages, output_root: Path) -> None:
    """提取前统一检查目标目录，避免处理到一半才发现目录冲突。"""
    for number in packages:
        output_dir = output_root / f"DATA{number}_extracted"

        if output_dir.exists():
            if not output_dir.is_dir():
                raise RuntimeError(
                    f"输出路径不是目录：{output_dir}"
                )

            if any(output_dir.iterdir()):
                raise RuntimeError(
                    "输出目录非空，为防止覆盖，停止运行：\n"
                    f"  {output_dir}"
                )


# ============================================================
# 资源复制
# ============================================================

def copy_resource(
    source,
    destination: Path,
    offset: int,
    size: int,
) -> None:
    """分块复制资源，避免将大型资源一次性读入内存。"""
    destination.parent.mkdir(parents=True, exist_ok=True)

    try:
        source.seek(offset)
        remaining = size

        # 使用 xb：目标文件一旦存在就拒绝写入
        with destination.open("xb") as out:
            while remaining > 0:
                chunk = source.read(
                    min(COPY_BUFFER_SIZE, remaining)
                )

                if not chunk:
                    raise IOError(
                        f"读取提前结束，仍缺少 {remaining} bytes"
                    )

                out.write(chunk)
                remaining -= len(chunk)

    except Exception:
        try:
            if destination.exists():
                destination.unlink()
        except OSError:
            pass

        raise


# ============================================================
# 单个 DAT 的提取流程
# ============================================================

def extract_package(
    package_number: int,
    input_root: Path,
    output_root: Path,
) -> dict:
    package_name = f"DATA{package_number}"
    source_path = input_root / f"{package_name}.DAT"
    output_dir = output_root / f"{package_name}_extracted"
    manifest_path = (
        output_dir / f"extraction_manifest_{package_name}.csv"
    )

    start_time = time.perf_counter()

    log("")
    log("=" * 72)
    log(f"开始处理：{package_name}.DAT")
    log(f"源文件：{source_path}")
    log(f"输出目录：{output_dir}")

    if not source_path.is_file():
        raise FileNotFoundError(
            f"找不到源文件：{source_path}"
        )

    records, terminator_offset, source_size = read_index(source_path)

    log(f"索引终止位置：0x{terminator_offset:X}")
    log(f"索引条目数：{len(records):,}")
    log(f"源文件大小：{source_size:,} bytes")

    # 提取前先验证每条记录的文件名和资源范围
    for record in records:
        record["precheck_error"] = ""

        if record["decode_error"]:
            record["precheck_error"] = record["decode_error"]
            continue

        if not record["name"]:
            record["precheck_error"] = "文件名为空"
            continue

        start_offset = record["data_offset"]
        end_offset = start_offset + record["size"]

        if start_offset < 0 or end_offset > source_size:
            record["precheck_error"] = (
                f"资源范围越界：0x{start_offset:X}–0x{end_offset:X}"
            )

    # 统计原始名称重复情况
    name_counts = Counter(
        record["name"].casefold()
        for record in records
        if record["name"]
    )

    duplicate_name_count = sum(
        count - 1
        for count in name_counts.values()
        if count > 1
    )

    prepare_output_dir(output_dir)

    used_paths: set[str] = set()
    manifest_rows = []

    successful = 0
    failed = 0
    extracted_bytes = 0
    total = len(records)

    with source_path.open("rb") as source:
        for position, record in enumerate(records, start=1):
            name = record["name"]
            status = "FAILED"
            notes = record["precheck_error"]
            actual_path = ""

            try:
                if notes:
                    raise ValueError(notes)

                relative_path = safe_relative_path(name)

                destination, rename_note = make_unique_path(
                    relative_path,
                    output_dir,
                    used_paths,
                )

                if rename_note:
                    notes = rename_note

                copy_resource(
                    source,
                    destination,
                    record["data_offset"],
                    record["size"],
                )

                actual_path = destination.relative_to(
                    output_dir
                ).as_posix()

                status = "OK"
                successful += 1
                extracted_bytes += record["size"]

            except Exception as exc:
                failed += 1

                error_text = f"{type(exc).__name__}: {exc}"
                if notes:
                    notes = f"{notes}；{error_text}"
                else:
                    notes = error_text

            manifest_rows.append({
                "index": record["index"],
                "name": name,
                "offset_units": record["offset_units"],
                "data_offset": record["data_offset"],
                "size": record["size"],
                "record_offset": record["record_offset"],
                "output_path": actual_path,
                "status": status,
                "notes": notes,
            })

            if (
                position % PROGRESS_INTERVAL == 0
                or position == total
            ):
                elapsed = time.perf_counter() - start_time
                log(
                    f"[{package_name}] "
                    f"{position:,}/{total:,} | "
                    f"成功 {successful:,} | "
                    f"失败 {failed:,} | "
                    f"耗时 {elapsed:.1f}s"
                )

    fields = [
        "index",
        "name",
        "offset_units",
        "data_offset",
        "size",
        "record_offset",
        "output_path",
        "status",
        "notes",
    ]

    with manifest_path.open(
        "w",
        newline="",
        encoding="utf-8-sig",
    ) as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(manifest_rows)

    elapsed = time.perf_counter() - start_time

    result = {
        "package": package_name,
        "source": str(source_path),
        "output": str(output_dir),
        "manifest": str(manifest_path),
        "source_size": source_size,
        "record_count": total,
        "terminator_offset": f"0x{terminator_offset:X}",
        "successful": successful,
        "failed": failed,
        "duplicate_name_count": duplicate_name_count,
        "extracted_bytes": extracted_bytes,
        "elapsed_seconds": elapsed,
        "errors": [
            f"索引 {row['index']}：{row['notes']}"
            for row in manifest_rows
            if row["status"] != "OK"
        ],
    }

    log(f"{package_name} 处理完成")
    log(f"成功：{successful:,}")
    log(f"失败：{failed:,}")
    log(f"重复名称涉及的额外条目：{duplicate_name_count:,}")
    log(f"成功提取字节：{extracted_bytes:,}")
    log(f"Manifest：{manifest_path}")
    log(f"耗时：{elapsed:.2f} 秒")

    return result


# ============================================================
# 汇总报告
# ============================================================

def write_summary_report(
    results: list[dict],
    fatal_errors: list[str],
    packages: list[int],
    input_root: Path,
    output_root: Path,
    total_elapsed: float,
) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = f"Extract_DAT_Outer_report_{timestamp}"
    report_path = output_root / f"{base_name}.txt"

    # 避免同一秒运行多次时覆盖旧报告
    suffix = 2
    while report_path.exists():
        report_path = output_root / f"{base_name}_{suffix}.txt"
        suffix += 1

    lines = [
        "《最终兵器彼女》DAT 外层拆包汇总报告",
        f"生成时间：{datetime.now().isoformat(timespec='seconds')}",
        f"输入目录：{input_root}",
        f"输出根目录：{output_root}",
        "本次配置：" + ", ".join(f"DATA{i}" for i in packages),
        "",
    ]

    for result in results:
        lines.extend([
            f"[{result['package']}]",
            f"源文件：{result['source']}",
            f"输出目录：{result['output']}",
            f"Manifest：{result['manifest']}",
            f"源文件大小：{result['source_size']:,} bytes",
            f"索引终止位置：{result['terminator_offset']}",
            f"索引条目数：{result['record_count']:,}",
            f"成功：{result['successful']:,}",
            f"失败：{result['failed']:,}",
            f"重复名称涉及的额外条目：{result['duplicate_name_count']:,}",
            f"成功提取字节：{result['extracted_bytes']:,}",
            f"耗时：{result['elapsed_seconds']:.2f} 秒",
        ])

        if result["errors"]:
            lines.append("异常条目：")
            lines.extend(
                f"  {error}" for error in result["errors"]
            )
        else:
            lines.append("异常条目：无")

        lines.append("")

    lines.extend([
        "[整体]",
        f"计划处理的数据包数：{len(packages)}",
        f"成功完成提取流程的数据包数：{len(results)}",
        f"致命错误数：{len(fatal_errors)}",
        f"总耗时：{total_elapsed:.2f} 秒",
    ])

    if fatal_errors:
        lines.append("")
        lines.append("致命错误：")
        lines.extend(f"  {error}" for error in fatal_errors)

    report_path.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8-sig",
    )

    return report_path


# ============================================================
# 主程序与命令行参数
# ============================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        description="《最终兵器彼女》DAT 通用外层拆包器"
    )

    parser.add_argument(
        "--packages",
        nargs="+",
        required=True,
        metavar="DATA",
        help="指定要拆的数据包，例如 DATA1 DATA2 DATA3",
    )

    parser.add_argument(
        "--input-root",
        type=Path,
        default=INPUT_ROOT,
        help="原始 DAT 所在目录",
    )

    parser.add_argument(
        "--output-root",
        type=Path,
        default=OUTPUT_ROOT,
        help="各 DATA*_extracted 目录的父目录",
    )

    args = parser.parse_args()

    # 校验 DATA 名称并去重，保持用户指定的顺序
    packages = []

    for item in args.packages:
        match = re.fullmatch(r"DATA([0-3])", item.upper())

        if not match:
            parser.error(
                f"无效的数据包名称：{item}；只接受 DATA0～DATA3"
            )

        number = int(match.group(1))

        if number not in packages:
            packages.append(number)

    input_root = args.input_root
    output_root = args.output_root

    log("DAT 外层通用拆包器")
    log(f"输入目录：{input_root}")
    log(f"输出根目录：{output_root}")
    log("本次处理：" + ", ".join(f"DATA{i}" for i in packages))

    # 统一预检查，避免输入路径错误或旧结果被覆盖
    for number in packages:
        source_path = input_root / f"DATA{number}.DAT"

        if not source_path.is_file():
            log(f"错误：源文件不存在：{source_path}")
            return 1

    try:
        precheck_output_dirs(packages, output_root)
    except Exception as exc:
        log(f"输出目录检查失败：{exc}")
        return 1

    output_root.mkdir(parents=True, exist_ok=True)

    results = []
    fatal_errors = []
    overall_start = time.perf_counter()

    for number in packages:
        try:
            result = extract_package(
                number,
                input_root,
                output_root,
            )
            results.append(result)

        except Exception as exc:
            message = (
                f"DATA{number} 处理失败："
                f"{type(exc).__name__}: {exc}"
            )
            fatal_errors.append(message)
            log(message)

    total_elapsed = time.perf_counter() - overall_start

    report_path = write_summary_report(
        results,
        fatal_errors,
        packages,
        input_root,
        output_root,
        total_elapsed,
    )

    log("")
    log("=" * 72)
    log("本次任务结束")
    log(f"完成的数据包：{len(results)}/{len(packages)}")
    log(f"汇总报告：{report_path}")
    log(f"总耗时：{total_elapsed:.2f} 秒")

    has_record_failures = any(
        result["failed"] > 0 for result in results
    )

    if fatal_errors or has_record_failures:
        log("结果存在异常，请检查汇总报告及各包 Manifest。")
        return 1

    log("所有索引条目均已成功提取。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\n收到中断指令。原始 DAT 未被修改；已生成的输出会保留。")
        sys.exit(130)
