
# -*- coding: utf-8 -*-
"""
SaiKano DATA1 / DATA3 PSS 批量回封工具 V1_1（MP4 / MPG / M2V 支持改版）

功能：
1. DATA1、DATA3、DATA1+DATA3、指定目录四种模式
2. 递归扫描 _edit，不扫描 _preview
3. 按相对路径匹配原始 PSS
4. 每次启动先逐个读取原始PSS视频ES容量、MPEG-2码率和输入素材参数
5. 全批次只允许 MP4、MPG、M2V 三种格式中的一种
6. MP4 强制按对应原始PSS码率进行CBR重编码
7. MPG/M2V 预检通过则直接使用ES，不通过则经用户确认后重新编码
8. 新 PSS 按相对路径写入 reencode，JSON报告放在 report 子目录
9. 音频支持 keep / embedded / external；M2V 不支持 embedded
10. 不覆盖已有 PSS、报告和批量日志

注意：
本版本只负责 PSS 批量回封，不构建 DATA 包，不写入 ISO。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import traceback

from fractions import Fraction
from pathlib import Path


# ============================================================
# 默认路径
# ============================================================

BASE = Path(r"S:\SaiKano\拆包工作")

DEFAULT_WORKS = {
    "DATA1": BASE / "DATA1_preview",
    "DATA3": BASE / "DATA3_preview",
}

DEFAULT_ORIGINALS = {
    "DATA1": BASE / "DATA1_extracted",
    "DATA3": BASE / "DATA3_extracted",
}

DEFAULT_FFMPEG_DIR = (
    BASE
    / "！脚本结果"
    / "chatGPT的工作"
    / "指令集"
    / "ffmpeg-n9.0-latest-win64-gpl-9.0"
    / "bin"
)

# 扫描常见视频扩展名；classify_video_format 会拒绝不支持的格式。
VIDEO_EXTS = {
    ".mp4", ".mpg", ".mpeg", ".mpe", ".m2v",
    ".mkv", ".mov", ".avi", ".m4v"
}

AUDIO_EXTS = [
    ".wav", ".mp3", ".flac", ".aac",
    ".m4a", ".ogg", ".wma", ".opus"
]


# ============================================================
# 基础函数
# ============================================================

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()

    with path.open("rb") as f:
        for block in iter(
            lambda: f.read(8 * 1024 * 1024),
            b""
        ):
            h.update(block)

    return h.hexdigest()


def load_json(path: Path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def write_json(path: Path, data):
    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )


def write_csv(path: Path, rows, fields):
    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    with path.open(
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
            extrasaction="ignore"
        )

        writer.writeheader()
        writer.writerows(rows)


def find_audio(audio_root: Path, relative_video: Path):

    base = (
        audio_root
        / relative_video.parent
        / relative_video.stem
    )

    for ext in AUDIO_EXTS:
        candidate = base.with_suffix(ext)

        if candidate.is_file():
            return candidate

    # 兼容扩展名大小写
    if base.parent.is_dir():

        for p in base.parent.iterdir():

            if (
                p.is_file()
                and p.stem.casefold() == base.name.casefold()
                and p.suffix.lower() in AUDIO_EXTS
            ):
                return p

    return None


# ============================================================
# 视频帧率检查
# ============================================================

def probe_rate(ffprobe: Path, video: Path):

    if not ffprobe.is_file():
        raise FileNotFoundError(
            f"找不到 ffprobe：{ffprobe}"
        )

    cmd = [
        str(ffprobe),
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries",
        "stream=avg_frame_rate,r_frame_rate",
        "-of", "json",
        str(video)
    ]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace"
    )

    if proc.returncode != 0:
        raise RuntimeError(
            f"ffprobe 读取失败：{video}\n"
            f"{proc.stderr[-3000:]}"
        )

    data = json.loads(proc.stdout)
    streams = data.get("streams", [])

    if len(streams) != 1:
        raise ValueError(
            f"无法唯一确定视频流：{video}"
        )

    stream = streams[0]

    rate = (
        stream.get("avg_frame_rate")
        or stream.get("r_frame_rate")
    )

    if not rate or rate in ("0/0", "N/A"):
        raise ValueError(
            f"视频帧率未知：{video}"
        )

    return Fraction(rate)


# ============================================================
# 扫描编辑视频和原始 PSS
# ============================================================

def collect_jobs(
    edit_root: Path,
    original_root: Path,
    audio_root: Path,
    audio_mode: str
):

    if not edit_root.is_dir():
        raise FileNotFoundError(
            f"_edit 目录不存在：{edit_root}"
        )

    videos = sorted(
        p for p in edit_root.rglob("*")
        if p.is_file()
        and p.suffix.lower() in VIDEO_EXTS
    )

    if not videos:
        raise ValueError(
            f"_edit 中没有找到视频：{edit_root}"
        )

    jobs = []
    skipped = []

    for video in videos:

        rel = video.relative_to(edit_root)

        original = (
            original_root / rel
        ).with_suffix(".PSS")

        # 兼容原始 PSS 扩展名大小写
        if not original.is_file():

            parent = original.parent

            if parent.is_dir():

                matches = [
                    p for p in parent.iterdir()
                    if (
                        p.is_file()
                        and p.stem.casefold() == rel.stem.casefold()
                        and p.suffix.lower() == ".pss"
                    )
                ]

                if len(matches) == 1:
                    original = matches[0]

        if not original.is_file():

            skipped.append({
                "relative_video": rel.as_posix(),
                "reason": "找不到对应原始 PSS",
                "original_expected": str(original),
                "audio_root": str(audio_root)
            })

            continue

        audio = None

        if audio_mode == "external":

            audio = find_audio(
                audio_root,
                rel
            )

            if audio is None:

                skipped.append({
                    "relative_video": rel.as_posix(),
                    "reason": "没有找到对应独立音频",
                    "original_expected": str(original),
                    "audio_root": str(audio_root)
                })

                continue

        jobs.append({
            "relative": rel,
            "video": video,
            "original": original,
            "audio": audio
        })

    return jobs, skipped


# ============================================================
# 单个视频回封
# ============================================================

def run_one(
    encoder: Path,
    job: dict,
    output: Path,
    report_dir: Path,
    audio_mode: str,
    ffmpeg: Path,
    ffprobe: Path,
    width: int | None,
    height: int | None,
    fps: str | None,
    bitrate: str | None,
    max_attempts: int,
    min_bitrate: int,
    scan_mode: str
):

    output.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    report_dir.mkdir(
        parents=True,
        exist_ok=True
    )

    with tempfile.TemporaryDirectory(
        prefix="saikano_pss_"
    ) as td:

        temp_out = Path(td) / output.name

        cmd = [
            sys.executable,
            str(encoder),

            "--original",
            str(job["original"]),

            "--video",
            str(job["video"]),

            "--audio-mode",
            audio_mode,

            "--output",
            str(temp_out),

            "--preflight-decision",
            "continue",

            "--max-encode-attempts",
            str(max_attempts),

            "--min-bitrate-kbps",
            str(min_bitrate),

            "--ffmpeg",
            str(ffmpeg),

            "--ffprobe",
            str(ffprobe)
        ]

        if width is not None:
            cmd += ["--width", str(width)]
        if height is not None:
            cmd += ["--height", str(height)]
        if fps is not None:
            cmd += ["--fps", fps]
        if bitrate:
            cmd += ["--bitrate", bitrate]
        cmd += ["--scan-mode", scan_mode]

        if audio_mode == "external":

            cmd += [
                "--audio",
                str(job["audio"])
            ]

        proc = subprocess.run(
            cmd,
            input="\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace"
        )

        if proc.returncode != 0:
            raise RuntimeError(
                f"回封进程失败，返回码={proc.returncode}\n"
                f"{proc.stdout[-12000:]}"
            )

        if not temp_out.is_file():
            raise RuntimeError(
                "回封核心没有生成最终 PSS"
            )

        original_size = (
            job["original"].stat().st_size
        )

        output_size = temp_out.stat().st_size

        if output_size != original_size:
            raise RuntimeError(
                "新旧 PSS 长度不一致："
                f"{output_size} != {original_size}"
            )

        report_src = temp_out.with_suffix(
            temp_out.suffix + ".report.json"
        )

        if not report_src.is_file():
            raise RuntimeError(
                "单文件核心没有生成成功报告"
            )

        report = load_json(report_src)

        report["output_pss"] = str(output)
        report["batch_relative_path"] = (
            job["relative"].as_posix()
        )

        report["batch_audio_source"] = (
            str(job["audio"])
            if job["audio"]
            else None
        )

        report["batch_sha256"] = (
            sha256_file(temp_out)
        )

        # 先完成报告读取和校验，再写入正式输出目录
        report_target = (
            report_dir
            / (output.name + ".report.json")
        )

        if output.exists() or report_target.exists():
            raise FileExistsError(
                f"输出文件已存在：{output}"
            )

        shutil.copy2(
            temp_out,
            output
        )

        write_json(
            report_target,
            report
        )

        return {
            "relative_path": job["relative"].as_posix(),
            "original_pss": str(job["original"]),
            "edited_video": str(job["video"]),
            "audio_input": (
                str(job["audio"])
                if job["audio"]
                else ""
            ),
            "output_pss": str(output),
            "output_size": output.stat().st_size,
            "sha256": sha256_file(output),
            "report": str(report_target),
            "status": "SUCCESS"
        }


def preflight_one(encoder: Path, job: dict, ffmpeg: Path, ffprobe: Path,
                  width: int | None, height: int | None, fps: str | None,
                  scan_mode: str):
    """调用单文件核心的只读预检模式，返回结构化结果，不生成PSS。"""
    with tempfile.TemporaryDirectory(prefix="saikano_preflight_") as td:
        temp_output = Path(td) / "preflight.PSS"
        cmd = [
            sys.executable, str(encoder),
            "--original", str(job["original"]),
            "--video", str(job["video"]),
            "--audio-mode", "keep",
            "--output", str(temp_output),
            "--preflight-only",
            "--ffmpeg", str(ffmpeg),
            "--ffprobe", str(ffprobe),
        ]
        if width is not None:
            cmd += ["--width", str(width)]
        if height is not None:
            cmd += ["--height", str(height)]
        if fps is not None:
            cmd += ["--fps", fps]
        cmd += ["--scan-mode", scan_mode]

        proc = subprocess.run(
            cmd, input="\n", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace"
        )
        preflight_path = temp_output.with_suffix(temp_output.suffix + ".preflight.json")
        skipped_path = temp_output.with_suffix(temp_output.suffix + ".skipped.report.json")
        if preflight_path.is_file():
            result = json.loads(preflight_path.read_text(encoding="utf-8"))
            result["preflight_process_log"] = proc.stdout[-5000:]
            return result
        if skipped_path.is_file():
            result = json.loads(skipped_path.read_text(encoding="utf-8"))
            result["preflight_process_log"] = proc.stdout[-5000:]
            return result
        raise RuntimeError(
            f"预检进程未生成报告，返回码={proc.returncode}\n{proc.stdout[-8000:]}"
        )


def classify_video_format(path: Path):
    suffix = path.suffix.lower()
    if suffix == ".mp4":
        return "MP4"
    if suffix in {".mpg", ".mpeg", ".mpe"}:
        return "MPG"
    if suffix == ".m2v":
        return "M2V"
    return None


# ============================================================
# 单个 DATA 工作目录批量处理
# ============================================================

def process_one_package(
    package: str,
    work: Path,
    original_root: Path,
    audio_mode: str,
    ffmpeg: Path,
    ffprobe: Path,
    width: int | None,
    height: int | None,
    fps: str | None,
    bitrate: str | None,
    max_attempts: int,
    min_bitrate: int,
    encoder: Path,
    scan_mode: str
):

    edit_root = work / "_edit"
    audio_root = work / "audio"
    output_root = work / "reencode"
    log_root = work / "log" / "reencode_log"

    if not work.is_dir():
        raise FileNotFoundError(
            f"工作目录不存在：{work}"
        )

    if not original_root.is_dir():
        raise FileNotFoundError(
            f"原始 PSS 根目录不存在：{original_root}"
        )

    if not encoder.is_file():
        raise FileNotFoundError(
            f"缺少自适应码率核心：{encoder}"
        )

    if not ffmpeg.is_file():
        raise FileNotFoundError(
            f"找不到 ffmpeg：{ffmpeg}"
        )

    if not ffprobe.is_file():
        raise FileNotFoundError(
            f"找不到 ffprobe：{ffprobe}"
        )

    jobs, skipped = collect_jobs(
        edit_root,
        original_root,
        audio_root,
        audio_mode
    )

    all_video_files = sorted(
        p for p in edit_root.rglob("*")
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS
    )
    input_formats = {classify_video_format(p) for p in all_video_files}
    if None in input_formats:
        unsupported = [str(p) for p in all_video_files if classify_video_format(p) is None]
        raise ValueError("_edit中存在不支持的输入格式：\n" + "\n".join(unsupported))
    if len(input_formats) > 1:
        raise ValueError(
            "一次批量回封只能使用一种视频格式；当前检测到："
            + "、".join(sorted(input_formats))
            + "。请将MP4、MPG、M2V分批放入_edit后分别运行。"
        )
    batch_input_format = next(iter(input_formats)) if input_formats else None
    if batch_input_format == "M2V" and audio_mode == "embedded":
        raise ValueError("M2V没有内置音轨；请将音频模式改为keep或external")

    print(f"\n====== 编码 {package} 视频 ======", flush=True)
    if batch_input_format == "MP4":
        print("输入格式：MP4。本批次所有素材都将重新压制为原始PSS对应的MPEG-2 CBR。", flush=True)
    elif batch_input_format in {"MPG", "M2V"}:
        print(f"输入格式：{batch_input_format}。正在逐个检查是否可以直接使用原始MPEG-2 ES。", flush=True)
    print(f"本次处理 {len(jobs)} 条视频；另有 {len(skipped)} 条跳过。", flush=True)

    # --------------------------------------------------------
    # 预检输出路径
    # --------------------------------------------------------

    preflight_rows = []
    collisions = []
    output_by_video = {}

    for job in jobs:

        rel = job["relative"]

        out = (
            output_root
            / rel.parent
            / (rel.stem + ".PSS")
        )

        report = (
            output_root
            / rel.parent
            / "report"
            / (out.name + ".report.json")
        )

        output_by_video[str(job["video"])] = (out, report)
        preflight_rows.append({
            "relative_video": rel.as_posix(),
            "original_pss": str(job["original"]),
            "video": str(job["video"]),
            "audio": (
                str(job["audio"])
                if job["audio"]
                else ""
            ),
            "output_pss": str(out),
            "output_exists": out.exists(),
            "report_exists": report.exists(),
            "video_size": job["video"].stat().st_size,
            "original_pss_size": job["original"].stat().st_size
        })

        if out.exists() or report.exists():
            collisions.append(
                str(out if out.exists() else report)
            )

    fixed_logs = [
        log_root / "batch_summary.json",
        log_root / "batch_log.txt",
        log_root / "preflight_report.csv",
        log_root / "success.csv",
        log_root / "failed.csv",
        log_root / "skipped.csv"
    ]

    existing_logs = [
        str(p) for p in fixed_logs
        if p.exists()
    ]

    # 不覆盖任何旧输出或旧日志
    if collisions:
        raise FileExistsError(
            "检测到已有 PSS 或报告，停止本批次。\n"
            "请先人工归档旧输出：\n"
            + "\n".join(collisions)
        )

    if existing_logs:
        raise FileExistsError(
            "检测到已有批量日志，停止本批次。\n"
            "请先将旧日志归档：\n"
            + "\n".join(existing_logs)
        )

    if not jobs:
        raise ValueError(
            "没有可回封的有效任务。"
        )

    # --------------------------------------------------------
    # 对整批视频逐个预检；任何正式回封都必须在预检之后
    # --------------------------------------------------------
    preflight_details = []
    jobs_to_run = []
    direct_ready = 0
    need_reencode = 0
    bitrate_skipped = []

    for job in jobs:
        rel = job["relative"]
        print(f"预检 {rel.as_posix()} ...", flush=True)
        try:
            detail = preflight_one(
                encoder, job, ffmpeg, ffprobe, width, height, fps, scan_mode
            )
        except Exception as exc:
            detail = {
                "status": "PREFLIGHT_ERROR",
                "reason": f"{type(exc).__name__}: {exc}",
                "passed": False,
                "checks": [],
            }

        detail["relative_video"] = rel.as_posix()
        detail["original_pss"] = str(job["original"])
        detail["video"] = str(job["video"])
        detail["format"] = batch_input_format
        preflight_details.append(detail)

        if detail.get("status") in {"SKIPPED_NO_REPLACEMENT", "PREFLIGHT_ERROR"}:
            bitrate_skipped.append({
                "relative_video": rel.as_posix(),
                "reason": detail.get("reason", "原始PSS码率信息无效或预检失败，跳过替换"),
                "original_expected": str(job["original"]),
                "audio_root": str(audio_root),
            })
            continue

        jobs_to_run.append(job)
        if batch_input_format in {"MPG", "M2V"}:
            if detail.get("passed"):
                direct_ready += 1
            else:
                need_reencode += 1

    skipped.extend(bitrate_skipped)

    # 生成易读的预检行，保留每个不通过项及其原因。
    for row, detail in zip(preflight_rows, preflight_details):
        row["input_format"] = batch_input_format
        row["preflight_passed"] = detail.get("passed") if batch_input_format in {"MPG", "M2V"} else "N/A"
        row["preflight_status"] = detail.get("status", detail.get("action", "CHECKED"))
        row["failed_checks"] = json.dumps(
            [x for x in detail.get("checks", []) if not x.get("passed")],
            ensure_ascii=False
        )
        row["original_video_es_bytes"] = detail.get("original_video_es_bytes")
        row["input_video_es_bytes"] = detail.get("input_video_es_bytes")
        row["original_declared_bitrate_kbps"] = detail.get("original_sequence_info", {}).get("declared_bitrate_kbps")
        row["original_bitrate_field_status"] = detail.get("original_sequence_info", {}).get("mpeg2_rate_field_status")
        row["original_maximum_bitrate_kbps"] = max((x.get("max_bitrate", 0) or 0) for x in detail.get("original_stream_side_data", []) if isinstance(x, dict)) / 1000.0 if detail.get("original_stream_side_data") else None
        row["original_actual_average_bitrate_kbps"] = next((x[1] for x in detail.get("original_bitrate_candidates", []) if isinstance(x, (list, tuple)) and len(x) == 2 and x[0] == "ACTUAL_VIDEO_ES_AVERAGE_BIT_RATE"), None)
        row["selected_cbr_target_kbps"] = detail.get("original_cbr_target_kbps")
        row["original_bitrate_source"] = detail.get("original_bitrate_source")
        row["direct_mux_packet_size"] = detail.get("direct_mux_packet_size")

    if batch_input_format == "MP4":
        print(f"MP4预检完成：{len(jobs_to_run)} 个视频均按规则强制重新压制；不会直接将MP4写入PSS。", flush=True)

    # MPG/M2V 批次必须把整批预检结果交给用户确认。
    if batch_input_format in {"MPG", "M2V"} and jobs_to_run:
        print("\n====== MPEG-2 批次预检结果 ======", flush=True)
        print(f"视频总数：{len(all_video_files)}；可直接使用：{direct_ready}；需要重新压制：{need_reencode}；"
              f"码率无效/预检异常跳过：{len(bitrate_skipped)}", flush=True)
        for detail in preflight_details:
            if not detail.get("passed"):
                failed = [x for x in detail.get("checks", []) if not x.get("passed")]
                reasons = "；".join(
                    f"{x.get('check')}: {x.get('detail')}" for x in failed
                ) or detail.get("reason") or detail.get("status", "预检未通过")
                print(f"  不通过：{detail.get('relative_video')} —— {reasons}", flush=True)
        try:
            answer = input("预检完成，是否继续？继续后：合格视频直接使用，不合格视频按原始PSS码率重新压制。[y/N] ").strip().lower()
        except EOFError:
            answer = "n"
        if answer not in {"y", "yes", "是", "继续"}:
            log_root.mkdir(parents=True, exist_ok=True)
            write_csv(
                log_root / "preflight_report.csv", preflight_rows,
                list(preflight_rows[0].keys()) if preflight_rows else []
            )
            write_csv(log_root / "skipped.csv", skipped,
                      ["relative_video", "reason", "original_expected", "audio_root"])
            write_json(log_root / "batch_summary.json", {
                "package": package, "input_format": batch_input_format,
                "reencode_scan_mode": scan_mode,
                "video_count": len(all_video_files), "direct_ready": direct_ready,
                "need_reencode": need_reencode, "bitrate_skipped": len(bitrate_skipped),
                "status": "PREFLIGHT_ABORTED_BY_USER",
                "preflight_details": preflight_details,
            })
            (log_root / "batch_log.txt").write_text(
                "用户在预检后选择退出；未执行任何PSS回封。\n"
                + json.dumps(preflight_details, ensure_ascii=False, indent=2),
                encoding="utf-8"
            )
            print(f"已退出，预检报告写入：{log_root}", flush=True)
            return {
                "package": package, "input_format": batch_input_format,
                "status": "PREFLIGHT_ABORTED_BY_USER", "log_root": str(log_root),
                "direct_ready": direct_ready, "need_reencode": need_reencode,
            }

    jobs = jobs_to_run
    if not jobs:
        log_root.mkdir(parents=True, exist_ok=True)
        write_csv(log_root / "preflight_report.csv", preflight_rows,
                  list(preflight_rows[0].keys()) if preflight_rows else [])
        write_csv(log_root / "skipped.csv", skipped,
                  ["relative_video", "reason", "original_expected", "audio_root"])
        write_json(log_root / "batch_summary.json", {
            "package": package, "input_format": batch_input_format,
            "reencode_scan_mode": scan_mode,
            "status": "NO_REPLACEABLE_VIDEO", "preflight_details": preflight_details,
        })
        print("所有视频均因原始PSS码率无效或预检错误而跳过。", flush=True)
        return {"package": package, "status": "NO_REPLACEABLE_VIDEO", "log_root": str(log_root)}

    # 预检通过后再创建并写入批量日志
    log_root.mkdir(
        parents=True,
        exist_ok=True
    )

    write_csv(
        log_root / "preflight_report.csv",
        preflight_rows,
        [
            "relative_video",
            "original_pss",
            "video",
            "audio",
            "output_pss",
            "output_exists",
            "report_exists",
            "video_size",
            "original_pss_size",
            "input_format",
            "preflight_passed",
            "preflight_status",
            "failed_checks",
            "original_video_es_bytes",
            "input_video_es_bytes",
            "original_declared_bitrate_kbps",
            "original_bitrate_field_status",
            "original_maximum_bitrate_kbps",
            "original_actual_average_bitrate_kbps",
            "selected_cbr_target_kbps",
            "original_bitrate_source",
            "direct_mux_packet_size"
        ]
    )

    write_csv(
        log_root / "skipped.csv",
        skipped,
        [
            "relative_video",
            "reason",
            "original_expected",
            "audio_root"
        ]
    )

    # --------------------------------------------------------
    # 正式批量回封
    # --------------------------------------------------------

    success = []
    failed = []
    batch_log = []

    for idx, job in enumerate(jobs, 1):

        rel = job["relative"]

        output = (
            output_root
            / rel.parent
            / (rel.stem + ".PSS")
        )

        report_dir = (
            output_root
            / rel.parent
            / "report"
        )

        batch_log.append(
            f"\n[{idx}/{len(jobs)}] {rel.as_posix()}"
        )
        print(f"正在处理 {rel.stem}（{idx}/{len(jobs)}）", flush=True)

        try:

            result = run_one(
                encoder,
                job,
                output,
                report_dir,
                audio_mode,
                ffmpeg,
                ffprobe,
                width,
                height,
                fps,
                bitrate,
                max_attempts,
                min_bitrate,
                scan_mode
            )

            success.append(result)

            batch_log.append(
                f"SUCCESS: {output} "
                f"({result['output_size']:,} bytes)"
            )

        except Exception as exc:

            failed.append({
                "relative_path": rel.as_posix(),
                "original_pss": str(job["original"]),
                "edited_video": str(job["video"]),
                "audio_input": (
                    str(job["audio"])
                    if job["audio"]
                    else ""
                ),
                "expected_output": str(output),
                "error": (
                    f"{type(exc).__name__}: {exc}"
                )
            })

            # 清理本次失败产生的不完整输出
            if output.exists():
                output.unlink()

            batch_log.append(
                traceback.format_exc()
            )

    # --------------------------------------------------------
    # 输出批量报告
    # --------------------------------------------------------

    fields = [
        "relative_path",
        "original_pss",
        "edited_video",
        "audio_input",
        "output_pss",
        "output_size",
        "sha256",
        "report",
        "status"
    ]

    write_csv(
        log_root / "success.csv",
        success,
        fields
    )

    write_csv(
        log_root / "failed.csv",
        failed,
        [
            "relative_path",
            "original_pss",
            "edited_video",
            "audio_input",
            "expected_output",
            "error"
        ]
    )

    (log_root / "batch_log.txt").write_text(
        "\n".join(batch_log),
        encoding="utf-8"
    )

    summary = {
        "package": package,
        "work_directory": str(work),
        "original_pss_root": str(original_root),
        "audio_mode": audio_mode,
        "reencode_scan_mode": scan_mode,
        "input_format": batch_input_format,
        "edit_video_count": len(all_video_files),
        "eligible_jobs": len(jobs),
        "direct_ready_count": direct_ready,
        "need_reencode_count": need_reencode,
        "success_count": len(success),
        "failed_count": len(failed),
        "skipped_count": len(skipped),
        "output_root": str(output_root),
        "log_root": str(log_root),
        "width_override": width,
        "height_override": height,
        "fps_override": fps,
        "bitrate_override": bitrate,
        "status": (
            "PSS_BATCH_COMPLETED"
            if not failed
            else "PSS_BATCH_PARTIAL_FAILURE"
        ),
        "note": (
            "仅完成 PSS 批量回封和离线校验；"
            "未构建 DATA 包或写入 ISO。"
        )
    }

    write_json(
        log_root / "batch_summary.json",
        summary
    )

    failed_names = [Path(x["relative_path"]).name for x in failed]
    print(
        f"{package}：{len(success)} 条成功，{len(failed)} 条失败，{len(skipped)} 条跳过。",
        flush=True
    )
    if failed_names:
        print("失败视频：" + "、".join(failed_names), flush=True)
    print(f"输出目录：{output_root}", flush=True)
    print(f"日志目录：{log_root}", flush=True)
    return summary


# ============================================================
# 命令行入口
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description=(
            "SaiKano DATA1 / DATA3 "
            "PSS 批量回封工具 V1"
        )
    )

    parser.add_argument(
        "--mode",
        choices=["DATA1", "DATA3", "BOTH", "CUSTOM"],
        default="DATA1"
    )

    parser.add_argument(
        "--work-dir",
        type=Path,
        help="CUSTOM 模式工作目录"
    )

    parser.add_argument(
        "--original-root",
        type=Path,
        help="CUSTOM 模式原始 PSS 根目录"
    )

    parser.add_argument(
        "--data1-original-root",
        type=Path,
        default=DEFAULT_ORIGINALS["DATA1"]
    )

    parser.add_argument(
        "--data3-original-root",
        type=Path,
        default=DEFAULT_ORIGINALS["DATA3"]
    )

    parser.add_argument(
        "--audio-mode",
        choices=["keep", "embedded", "external"],
        default="keep"
    )

    parser.add_argument(
        "--ffmpeg",
        type=Path,
        default=DEFAULT_FFMPEG_DIR / "ffmpeg.exe"
    )

    parser.add_argument(
        "--ffprobe",
        type=Path,
        default=DEFAULT_FFMPEG_DIR / "ffprobe.exe"
    )

    parser.add_argument(
        "--width",
        type=int,
        default=None,
        help="可选覆盖值，必须与对应原始PSS一致；默认逐个读取原始PSS"
    )

    parser.add_argument(
        "--height",
        type=int,
        default=None,
        help="可选覆盖值，必须与对应原始PSS一致；默认逐个读取原始PSS"
    )

    parser.add_argument(
        "--fps",
        default=None,
        help="可选覆盖值，必须与对应原始PSS一致；默认逐个读取原始PSS"
    )

    parser.add_argument(
        "--reencode-scan-mode",
        choices=["auto", "progressive", "tff", "bff"],
        default="auto",
        help="重新编码扫描方式：auto跟随原始PSS；progressive逐行；tff上场优先；bff下场优先。仅影响重新编码，不影响直接使用合格MPEG-2 ES"
    )

    parser.add_argument(
        "--bitrate",
        default=None,
        help="高级调试：手动覆盖原始PSS读取到的CBR目标码率；正常使用请省略"
    )

    parser.add_argument(
        "--max-encode-attempts",
        type=int,
        default=8
    )

    parser.add_argument(
        "--min-bitrate-kbps",
        type=int,
        default=250
    )

    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent

    encoder = (
        script_dir
        / "PSS联合回封工具_自适应码率测试版.py"
    )

    if not encoder.is_file():
        raise FileNotFoundError(
            f"缺少自适应码率核心：{encoder}"
        )

    selections = []

    if args.mode in ("DATA1", "BOTH"):

        selections.append((
            "DATA1",
            DEFAULT_WORKS["DATA1"],
            args.data1_original_root
        ))

    if args.mode in ("DATA3", "BOTH"):

        selections.append((
            "DATA3",
            DEFAULT_WORKS["DATA3"],
            args.data3_original_root
        ))

    if args.mode == "CUSTOM":

        if not args.work_dir:
            parser.error(
                "CUSTOM 模式必须提供 --work-dir"
            )

        if not args.original_root:
            parser.error(
                "CUSTOM 模式必须提供 --original-root"
            )

        selections.append((
            "CUSTOM",
            args.work_dir,
            args.original_root
        ))

    if (
        args.mode in ("DATA1", "DATA3")
        and args.original_root
    ):

        selections = [(
            args.mode,
            selections[0][1],
            args.original_root
        )]

    # 一次程序启动（包括BOTH）全局只能使用一种视频格式。
    global_formats = set()
    unsupported_global = []
    for _package, work, _original_root in selections:
        edit_root = work / "_edit"
        if not edit_root.is_dir():
            continue
        for video_file in edit_root.rglob("*"):
            if not video_file.is_file():
                continue
            suffix = video_file.suffix.lower()
            if suffix in VIDEO_EXTS:
                kind = classify_video_format(video_file)
                if kind is None:
                    unsupported_global.append(str(video_file))
                else:
                    global_formats.add(kind)
    if unsupported_global:
        parser.error("发现不支持的视频格式：\n" + "\n".join(unsupported_global))
    if len(global_formats) > 1:
        parser.error(
            "一次程序启动只能处理一种输入格式；当前DATA工作目录合计检测到："
            + "、".join(sorted(global_formats))
            + "。请按MP4、MPG、M2V分别运行。"
        )

    results = []

    for package, work, original_root in selections:
        try:
            result = process_one_package(
                package=package,
                work=work,
                original_root=original_root,
                audio_mode=args.audio_mode,
                ffmpeg=args.ffmpeg,
                ffprobe=args.ffprobe,
                width=args.width,
                height=args.height,
                fps=args.fps,
                bitrate=args.bitrate,
                max_attempts=args.max_encode_attempts,
                min_bitrate=args.min_bitrate_kbps,
                encoder=encoder,
                scan_mode=args.reencode_scan_mode
            )
        except Exception as exc:
            result = {
                "package": package,
                "work_directory": str(work),
                "original_pss_root": str(original_root),
                "status": "PACKAGE_PRECHECK_OR_BATCH_ERROR",
                "error": f"{type(exc).__name__}: {exc}"
            }
            print(f"\n{package} 批次未能启动或异常中止：{result['error']}", flush=True)
        results.append(result)

    print("\n====== 视频编码结果 ======", flush=True)
    for result in results:
        print(f"[{result.get('package')}] {result.get('status')}", flush=True)
        if result.get("output_root"):
            print(f"输出目录：{result['output_root']}", flush=True)
        if result.get("log_root"):
            print(f"日志目录：{result['log_root']}", flush=True)
        if result.get("failed_count"):
            print(f"失败数量：{result['failed_count']}", flush=True)
    print("\n当前版本仅完成 PSS 回封与离线校验，尚未集成 DATA 外层封装和 ISO 写回。", flush=True)
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
