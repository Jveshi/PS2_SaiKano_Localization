
# -*- coding: utf-8 -*-
"""
DATA1_DATA3_PSS音视频整合_V3_6.py

支持 DATA1 / DATA3 的 PSS 音视频拆包与整合，支持 MP4(H.264) / MPG(MPEG-2 Program Stream)，并按原始视频动态计算转码码率。
MPG + raw 使用独立 M2V 中间流和 -c:v copy，全程不转码。

正常模式输出：
    audio/       最终 WAV 音频、PTS 记录
    stream/      必要的临时数据
    log/         简要汇总、异常和处理记录
    _preview/    最终预览（MP4 / MPG / Y4M / AVI / MOV / M2V）
    _raw/        按需创建；原始 M2V 视频流拷贝并封装还原音频
    _edit/       回封用编辑目录预留，支持原目录层级

诊断模式仅创建：
    audio/
    stream/
    log/

安全规则：
    输出根目录非空时立即终止，不覆盖现有内容。
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Optional

# ============================================================
# 默认路径
# ============================================================

WORK_ROOT = Path(r"S:\SaiKano\拆包工作")

DEFAULT_INPUTS = {
    "DATA1": WORK_ROOT / "DATA1_extracted",
    "DATA3": WORK_ROOT / "DATA3_extracted",
}

DEFAULT_OUTPUTS = {
    "DATA1": WORK_ROOT / "DATA1_preview",
    "DATA3": WORK_ROOT / "DATA3_preview",
}

DEFAULT_FFMPEG = (
    WORK_ROOT
    / "！脚本结果"
    / "chatGPT的工作"
    / "指令集"
    / "ffmpeg-n9.0-latest-win64-gpl-9.0"
    / "bin"
    / "ffmpeg.exe"
)

# ============================================================
# 音频参数
# ============================================================

PREFIX = bytes.fromhex("FF A0 00 00")
RATE_DEFAULT = 48000
CHANNELS_DEFAULT = 2
BLOCK_BYTES = 512

VIDEO_FILTERS = {
    "raw": None,
    "bwdif-frame": "bwdif=mode=send_frame:parity=auto:deint=all",
    "bwdif-field": "bwdif=mode=send_field:parity=auto:deint=all",
    "yadif-frame": "yadif=mode=send_frame:parity=auto:deint=all",
    "ivtc": "fieldmatch,decimate",
}

PREVIEW_FORMATS = {"mp4", "mpg", "y4m", "avi", "mov", "m2v"}


# ============================================================
# 通用工具
# ============================================================

def log(message: str, logfile: Optional[Path] = None):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line)
    if logfile:
        logfile.parent.mkdir(parents=True, exist_ok=True)
        with logfile.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def run_command(command: list[str], log_path: Optional[Path] = None):
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )

    if result.returncode != 0:
        if log_path:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("w", encoding="utf-8") as f:
                f.write("COMMAND:\n")
                f.write(subprocess.list2cmdline(command) + "\n\n")
                f.write("STDOUT:\n" + result.stdout + "\n\n")
                f.write("STDERR:\n" + result.stderr + "\n")

        raise RuntimeError(
            f"命令失败，退出码 {result.returncode}：\n"
            f"{subprocess.list2cmdline(command)}"
        )

    return result


def ensure_empty_output_root(root: Path):
    """输出目录不存在则创建；存在但非空则终止。"""
    if root.exists():
        if not root.is_dir():
            raise RuntimeError(f"输出路径不是目录：\n{root}")

        try:
            first = next(root.iterdir(), None)
        except OSError as exc:
            raise RuntimeError(
                f"无法检查输出目录：\n{root}\n{exc}"
            ) from exc

        if first is not None:
            raise RuntimeError(
                f"输出目录非空，已停止运行：\n{root}\n\n"
                "请先清空目录，或将现有内容备份到其他位置。"
            )
    else:
        root.mkdir(parents=True, exist_ok=True)


def check_tools(ffmpeg: Path) -> Path:
    if not ffmpeg.is_file():
        raise FileNotFoundError(
            f"找不到 ffmpeg.exe：\n{ffmpeg}\n"
            "请使用 --ffmpeg 指定正确路径。"
        )

    ffprobe = ffmpeg.with_name("ffprobe.exe")
    if not ffprobe.is_file():
        raise FileNotFoundError(
            f"找不到配套的 ffprobe.exe：\n{ffprobe}"
        )

    return ffprobe


def get_duration(ffprobe: Path, file_path: Path) -> Optional[float]:
    if not file_path.is_file():
        return None

    command = [
        str(ffprobe),
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(file_path),
    ]

    try:
        result = run_command(command)
        value = result.stdout.strip()
        return float(value) if value else None
    except Exception:
        return None


def parse_fraction(value: str) -> Optional[float]:
    try:
        if not value or value in {"N/A", "0/0"}:
            return None
        if "/" in value:
            numerator, denominator = value.split("/", 1)
            denominator_value = float(denominator)
            if denominator_value == 0:
                return None
            return float(numerator) / denominator_value
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def probe_video_metrics(ffprobe: Path, source: Path) -> dict:
    """检测 M2V 裸视频流的平均码率与帧率。

    码率按 M2V 视频包总字节数 / 视频流时长计算，避免直接依赖
    MPEG-2 sequence header 中可能只是标称值的 bit_rate。
    """
    command = [
        str(ffprobe), "-v", "error",
        "-select_streams", "v:0",
        "-show_entries",
        "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,duration,bit_rate",
        "-show_entries", "format=duration",
        "-of", "json", str(source),
    ]
    result = run_command(command)
    payload = json.loads(result.stdout or "{}")
    streams = payload.get("streams", [])
    if not streams:
        raise RuntimeError("M2V 未检测到视频流，无法计算编码码率")
    stream = streams[0]

    fps = parse_fraction(stream.get("avg_frame_rate", ""))
    if not fps or fps <= 0:
        fps = parse_fraction(stream.get("r_frame_rate", ""))
    if not fps or fps <= 0:
        raise RuntimeError("无法识别原始视频帧率")

    duration = None
    for value in (stream.get("duration"), payload.get("format", {}).get("duration")):
        try:
            if value not in (None, "N/A") and float(value) > 0:
                duration = float(value)
                break
        except (TypeError, ValueError):
            pass

    # 统计 M2V 裸视频包大小，不涉及 PSS 中的音频或其他容器数据。
    packet_command = [
        str(ffprobe), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=size", "-of", "csv=p=0", str(source),
    ]
    packet_result = run_command(packet_command)
    packet_bytes = 0
    for line in packet_result.stdout.splitlines():
        value = line.strip().split(",", 1)[0]
        try:
            packet_bytes += int(value)
        except ValueError:
            continue

    if not duration or duration <= 0:
        raise RuntimeError("无法取得 M2V 视频时长，无法计算实际平均码率")
    if packet_bytes <= 0:
        raise RuntimeError("无法统计 M2V 视频包大小，无法计算实际平均码率")

    bitrate = packet_bytes * 8.0 / duration
    return {
        "codec": stream.get("codec_name", ""),
        "width": stream.get("width", ""),
        "height": stream.get("height", ""),
        "duration": duration,
        "fps": fps,
        "packet_bytes": packet_bytes,
        "bitrate": bitrate,
    }



def read_mpeg2_bitrate_mode(m2v_path: Path) -> str:
    """从 MPEG-2 elementary stream 的 sequence_header 读取码率模式。

    sequence_header.bit_rate_value 为 18 bit；全 1 (0x3FFFF) 表示
    未指定恒定码率，按 Variable 标记。其他有效值按 Constant 标记。
    """
    data = m2v_path.read_bytes()
    marker = b"\x00\x00\x01\xB3"
    pos = data.find(marker)
    while pos >= 0:
        # start_code(4) + 前 4 字节图像尺寸/宽高比/帧率，随后 18-bit bitrate
        if pos + 11 <= len(data):
            bit_rate_value = int.from_bytes(data[pos + 8:pos + 11], "big") >> 6
            if bit_rate_value == 0x3FFFF:
                return "Variable"
            if bit_rate_value > 0:
                return "Constant"
        pos = data.find(marker, pos + 4)
    return ""


def collect_original_video_info(
    ffprobe: Path, source: Path, m2v_path: Path,
) -> dict:
    """只依据本次从 PSS 提取的 M2V，统计原始视频信息。"""
    if not m2v_path.is_file() or m2v_path.stat().st_size <= 0:
        raise RuntimeError("临时 M2V 不存在或为空，无法统计原始视频信息")

    metrics = probe_video_metrics(ffprobe, m2v_path)
    size = m2v_path.stat().st_size
    duration = metrics["duration"]
    bitrate = size * 8.0 / duration if duration and duration > 0 else None

    probe_command = [
        str(ffprobe), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=max_bit_rate",
        "-of", "json", str(m2v_path),
    ]
    probe_result = run_command(probe_command)
    payload = json.loads(probe_result.stdout or "{}")
    streams = payload.get("streams", [])
    stream = streams[0] if streams else {}
    max_bitrate = stream.get("max_bit_rate") or ""
    try:
        max_bitrate = (
            int(max_bitrate)
            if max_bitrate not in ("", "N/A") else ""
        )
    except (TypeError, ValueError):
        max_bitrate = ""

    return {
        "filename": source.stem,
        "bitrate_mode": read_mpeg2_bitrate_mode(m2v_path),
        "bitrate_kbps": round(bitrate / 1000) if bitrate else "",
        "max_bitrate_kbps": round(max_bitrate / 1000) if max_bitrate else "",
        "file_size_bytes": size,
        "status": "ok" if bitrate else "M2V时长不可用",
    }


def write_original_video_info(output_root: Path, rows: list[dict]):
    """写出原始视频信息汇总 CSV。"""
    log_dir = output_root / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    csv_path = log_dir / "原始视频信息汇总.csv"
    columns = [
        "文件名", "Bit rate mode", "Bit rate (kb/s)",
        "Maximum bit rate (kb/s)", "文件大小（字节）", "读取状态",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "文件名": row.get("filename", ""),
                "Bit rate mode": row.get("bitrate_mode", ""),
                "Bit rate (kb/s)": row.get("bitrate_kbps", ""),
                "Maximum bit rate (kb/s)": row.get("max_bitrate_kbps", ""),
                "文件大小（字节）": row.get("file_size_bytes", ""),
                "读取状态": row.get("status", ""),
            })

def calculate_target_bitrate(metrics: dict, preview_format: str, video_mode: str) -> tuple[int, float]:
    """按 M2V 实际视频码率计算目标码率；IVTC 固定恢复到 24000/1001。"""
    source_fps = float(metrics["fps"])
    if video_mode == "ivtc":
        output_fps = 24000.0 / 1001.0
    else:
        output_fps = source_fps * (2.0 if video_mode == "bwdif-field" else 1.0)
    # MPG 以 M2V 原始平均码率为基准；MP4 使用 0.5 倍基准。
    # 再按输出帧率与 M2V 原始帧率的比例调整，bwdif-field 约翻倍。
    format_factor = 0.5 if preview_format == "mp4" else 1.0
    target = (
        float(metrics["bitrate"])
        * format_factor
        * (output_fps / source_fps)
    )
    return max(256_000, int(round(target / 1000.0) * 1000)), output_fps


# ============================================================
# MPEG-PS / PSS 包扫描及 PTS 解析
# ============================================================

def decode_pts(data: bytes) -> Optional[int]:
    """解析 PES 头部中的 33-bit PTS。"""
    if len(data) < 5:
        return None

    b = data[:5]

    return (
        (((b[0] >> 1) & 0x07) << 30)
        | (b[1] << 22)
        | (((b[2] >> 1) & 0x7F) << 15)
        | (b[3] << 7)
        | ((b[4] >> 1) & 0x7F)
    )


def find_start_code(data: bytes, start: int) -> int:
    return data.find(b"\x00\x00\x01", start)


def parse_pes_header(packet: bytes):
    """
    返回：
        payload_offset, pts, status
    """
    if len(packet) < 6:
        return len(packet), None, "packet_too_short"

    stream_id = packet[3]

    special_ids = {
        0xBC, 0xBE, 0xBF, 0xF0, 0xF1,
        0xF2, 0xF8, 0xFF,
    }

    if stream_id in special_ids:
        return 6, None, "special_stream_id"

    if len(packet) < 9:
        return len(packet), None, "pes_header_too_short"

    flags2 = packet[7]
    header_data_length = packet[8]
    payload_offset = 9 + header_data_length

    if payload_offset > len(packet):
        return len(packet), None, "pes_header_length_invalid"

    pts = None

    if flags2 & 0x80 and header_data_length >= 5:
        pts = decode_pts(packet[9:14])

    return payload_offset, pts, "ok"


def scan_ps(file_path: Path):
    """
    扫描 PSS 中的 MPEG-PS 包。

    收集：
      - 0xBD 私有流音频包
      - 每个音频包的 PTS
      - FF A0 00 00 前缀后的拼接音频流
    """
    data = file_path.read_bytes()
    size = len(data)

    joined_parts = []
    rows = []

    stats = {
        "file_size": size,
        "bd_packets": 0,
        "bd_payload_bytes": 0,
        "prefix_matches": 0,
        "prefix_mismatches": 0,
        "pts_packets": 0,
    }

    pos = 0
    packet_index = 0

    while pos + 4 <= size:
        start = data.find(b"\x00\x00\x01", pos)

        if start < 0 or start + 4 > size:
            break

        stream_id = data[start + 3]

        # Pack header
        if stream_id == 0xBA:
            if start + 14 > size:
                break

            if (data[start + 4] & 0xC0) == 0x40:
                pack_len = 14 + (data[start + 13] & 0x07)
            else:
                pack_len = 12

            pos = start + pack_len
            continue

        # Program end
        if stream_id == 0xB9:
            pos = start + 4
            continue

        if start + 6 > size:
            break

        packet_length = int.from_bytes(
            data[start + 4:start + 6], "big"
        )

        if packet_length > 0:
            packet_end = start + 6 + packet_length
        else:
            nxt = find_start_code(data, start + 6)
            packet_end = nxt if nxt >= 0 else size

        packet_end = min(packet_end, size)

        if packet_end <= start + 6:
            pos = start + 4
            continue

        if stream_id == 0xBD:
            packet = data[start:packet_end]
            payload_offset, pts, header_status = parse_pes_header(packet)
            payload = packet[payload_offset:]

            packet_index += 1
            stats["bd_packets"] += 1
            stats["bd_payload_bytes"] += len(payload)

            prefix_match = payload.startswith(PREFIX)

            if prefix_match:
                stats["prefix_matches"] += 1
                audio_payload = payload[len(PREFIX):]
                joined_parts.append(audio_payload)
            else:
                stats["prefix_mismatches"] += 1
                audio_payload = b""

            if pts is not None:
                stats["pts_packets"] += 1

            pts_seconds = pts / 90000.0 if pts is not None else None

            rows.append({
                "packet_index": packet_index,
                "file_offset": start,
                "packet_size": packet_end - start,
                "payload_size": len(payload),
                "prefix_match": prefix_match,
                "pts_raw": pts if pts is not None else "",
                "pts_seconds": (
                    f"{pts_seconds:.6f}"
                    if pts_seconds is not None else ""
                ),
                "header_status": header_status,
                "audio_bytes_after_prefix": len(audio_payload),
            })

        pos = packet_end

    return b"".join(joined_parts), rows, stats


def parse_ss2(joined: bytes):
    """
    已验证样本的结构：
        SShd @ 0
        SSbd @ 32
        SSbd 声明长度 @ 36
        音频数据 @ 40
    """
    info = {
        "valid": False,
        "reason": "",
        "sample_rate": RATE_DEFAULT,
        "channels": 2,
        "interleave": BLOCK_BYTES,
        "declared_length": 0,
        "audio_data": b"",
    }

    if len(joined) < 40:
        info["reason"] = f"拼接流不足 40 字节：{len(joined)}"
        return info

    if joined[0:4] != b"SShd":
        info["reason"] = f"开头不是 SShd：{joined[:8].hex(' ')}"
        return info

    if joined[32:36] != b"SSbd":
        info["reason"] = f"偏移 32 处不是 SSbd：{joined[32:40].hex(' ')}"
        return info

    sample_rate = int.from_bytes(joined[12:16], "little")
    channels = int.from_bytes(joined[16:20], "little")
    interleave = int.from_bytes(joined[20:24], "little")
    declared_length = int.from_bytes(joined[36:40], "little")
    audio_data = joined[40:40 + declared_length]

    if sample_rate <= 0 or sample_rate > 192000:
        info["reason"] = f"采样率异常：{sample_rate}"
        return info

    if channels not in (1, 2, 4, 6):
        info["reason"] = f"声道数异常：{channels}"
        return info

    if declared_length <= 0:
        info["reason"] = f"SSbd 声明长度异常：{declared_length}"
        return info

    if len(audio_data) != declared_length:
        info["reason"] = (
            f"SSbd 数据长度不匹配：声明 {declared_length}，"
            f"实际 {len(audio_data)}"
        )
        return info

    info.update({
        "valid": True,
        "reason": "ok",
        "sample_rate": sample_rate,
        "channels": channels,
        "interleave": interleave,
        "declared_length": declared_length,
        "audio_data": audio_data,
    })

    return info


# ============================================================
# 音频导出
# ============================================================

def write_wav(
    output_path: Path,
    pcm: bytes,
    sample_rate: int,
    channels: int = 2,
):
    output_path.parent.mkdir(parents=True, exist_ok=True)

    frame_size = channels * 2
    pcm = pcm[:len(pcm) - len(pcm) % frame_size]

    with wave.open(str(output_path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)


def reorder_audio(audio_data: bytes, interleave: int = BLOCK_BYTES) -> bytes:
    """
    将分块左右声道数据重排为交错 PCM。
    默认每 1024 字节：左声道 512 字节 + 右声道 512 字节。
    """
    if interleave <= 0:
        interleave = BLOCK_BYTES

    output = bytearray()
    stride = interleave * 2
    usable = len(audio_data) - len(audio_data) % stride

    for offset in range(0, usable, stride):
        left = audio_data[offset:offset + interleave]
        right = audio_data[offset + interleave:offset + stride]

        count = min(len(left) // 2, len(right) // 2)

        for i in range(count):
            output.extend(left[i * 2:i * 2 + 2])
            output.extend(right[i * 2:i * 2 + 2])

    return bytes(output)


def write_pts_report(
    output_path: Path,
    source_path: Path,
    rows: list[dict],
    stats: dict,
):
    """将每个 BD 包的 PTS 保存为 UTF-8 TXT 表格。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", encoding="utf-8-sig", newline="") as f:
        f.write(f"源文件：{source_path}\n")
        f.write(f"文件大小：{stats.get('file_size', 0)} bytes\n")
        f.write(f"BD 音频包数量：{stats.get('bd_packets', 0)}\n")
        f.write(f"包含 PTS 的包数量：{stats.get('pts_packets', 0)}\n")
        f.write(f"匹配音频前缀的包数量：{stats.get('prefix_matches', 0)}\n")
        f.write(f"未匹配音频前缀的包数量：{stats.get('prefix_mismatches', 0)}\n\n")
        f.write("PTS 按 90 kHz 时钟换算为秒；本报告只记录，不自动校正音轨。\n")
        f.write("时间值来自 MPEG-PS 包中的 PTS，尚不代表已验证的音画同步偏移。\n\n")

        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        writer.writerow([
            "包序号",
            "文件偏移",
            "包大小",
            "Payload大小",
            "音频前缀匹配",
            "PTS原始值",
            "PTS秒",
            "头部解析状态",
            "前缀后音频字节数",
        ])

        for row in rows:
            writer.writerow([
                row["packet_index"],
                f"0x{row['file_offset']:X}",
                row["packet_size"],
                row["payload_size"],
                "是" if row["prefix_match"] else "否",
                row["pts_raw"],
                row["pts_seconds"],
                row["header_status"],
                row["audio_bytes_after_prefix"],
            ])


def extract_audio(
    source: Path,
    rel: Path,
    output_root: Path,
    ffmpeg: Path,
    audio_route: str,
    diagnostic: bool,
    logfile: Path,
):
    audio_dir = output_root / "audio" / rel.parent
    wav_path = audio_dir / f"{source.stem}.wav"
    pts_path = audio_dir / "PTS" / f"{source.stem}.txt"

    stream_dir = output_root / "stream" / rel.parent
    stream_dir.mkdir(parents=True, exist_ok=True)

    result = {
        "audio_status": "unknown",
        "audio_path": "",
        "audio_duration": "",
        "pts_path": "",
        "first_pts": "",
        "notes": "",
    }

    try:
        joined, pts_rows, stats = scan_ps(source)

        # 无论音轨是否有效，均尽量保存包扫描与 PTS 记录。
        write_pts_report(pts_path, source, pts_rows, stats)
        result["pts_path"] = str(pts_path)

        pts_values = [
            row["pts_raw"] for row in pts_rows
            if row["pts_raw"] != ""
        ]

        if pts_values:
            result["first_pts"] = pts_values[0]

        if diagnostic:
            (stream_dir / f"{source.stem}_joined.bin").write_bytes(joined)

        if stats["bd_packets"] == 0:
            result["audio_status"] = "no_audio"
            result["notes"] = "没有发现 0xBD 私有流音频包"
            return result

        if stats["prefix_matches"] == 0:
            result["audio_status"] = "prefix_mismatch"
            result["notes"] = "没有音频包匹配 FF A0 00 00"
            return result

        ss = parse_ss2(joined)

        if not ss["valid"]:
            result["audio_status"] = "invalid_header"
            result["notes"] = ss["reason"]
            return result

        audio_data = ss["audio_data"]
        sample_rate = ss["sample_rate"]
        channels = ss["channels"]
        interleave = ss["interleave"] or BLOCK_BYTES

        if diagnostic:
            ss2_path = stream_dir / f"{source.stem}_SS2候选流.ss2"
            ss2_path.write_bytes(joined)

            (stream_dir / f"{source.stem}_音频数据.bin").write_bytes(
                audio_data
            )

            route_a = reorder_audio(audio_data, interleave)
            write_wav(
                stream_dir / f"{source.stem}_A_重排.wav",
                route_a,
                sample_rate,
                channels,
            )

            route_b_path = stream_dir / f"{source.stem}_B_FFmpeg.wav"
            route_b_log = (
                output_root / "log" / f"{source.stem}_FFmpeg音频诊断.log"
            )

            try:
                run_command([
                    str(ffmpeg), "-y",
                    "-f", "ads",
                    "-i", str(ss2_path),
                    "-map", "0:a:0",
                    "-c:a", "pcm_s16le",
                    str(route_b_path),
                ], route_b_log)

                if (
                    not route_b_path.is_file()
                    or route_b_path.stat().st_size <= 44
                ):
                    raise RuntimeError("FFmpeg 未生成有效 WAV")

            except Exception as exc:
                result["notes"] = f"FFmpeg 音频诊断失败：{exc}"

            result["audio_status"] = "diagnostic_only"
            result["notes"] = (
                f"诊断完成；A 路线 WAV：{source.stem}_A_重排.wav；"
                f"B 路线 WAV：{source.stem}_B_FFmpeg.wav"
            )
            return result

        if audio_route == "reorder":
            pcm = reorder_audio(audio_data, interleave)
            write_wav(wav_path, pcm, sample_rate, channels)

        else:
            ss2_path = stream_dir / f"{source.stem}_temporary.ss2"
            ss2_path.write_bytes(joined)

            error_log = output_root / "log" / f"{source.stem}_FFmpeg音频.log"

            run_command([
                str(ffmpeg), "-y",
                "-f", "ads",
                "-i", str(ss2_path),
                "-map", "0:a:0",
                "-c:a", "pcm_s16le",
                str(wav_path),
            ], error_log)

        if not wav_path.is_file() or wav_path.stat().st_size <= 44:
            wav_path.unlink(missing_ok=True)
            result["audio_status"] = "audio_decode_failed"
            result["notes"] = "未生成有效 WAV"
            return result

        try:
            with wave.open(str(wav_path), "rb") as wf:
                frames = wf.getnframes()
                rate = wf.getframerate()
                duration = frames / rate if rate else 0

                if frames <= 0 or duration <= 0:
                    raise RuntimeError("WAV 没有有效音频帧")

        except Exception as exc:
            wav_path.unlink(missing_ok=True)
            result["audio_status"] = "invalid_wav"
            result["notes"] = f"WAV 检查失败：{exc}"
            return result

        result["audio_status"] = "ok"
        result["audio_path"] = str(wav_path)
        result["audio_duration"] = f"{duration:.3f}"
        result["notes"] = (
            f"{rate} Hz，{channels} 声道；PTS 包数 {stats['pts_packets']}"
        )

        return result

    except Exception as exc:
        result["audio_status"] = "error"
        result["notes"] = str(exc)
        log(f"音频处理失败：{source}：{exc}", logfile)
        return result

    finally:
        # 正常模式清理临时数据；诊断模式保留中间文件。
        if not diagnostic:
            try:
                for item in stream_dir.glob(f"{source.stem}_*"):
                    if item.is_file():
                        item.unlink()
            except OSError:
                pass


# ============================================================
# 视频处理与音视频封装
# ============================================================

def extract_m2v(source: Path, destination: Path, ffmpeg: Path, error_log: Path):
    """从 PSS 提取原始 MPEG-2 elementary stream，视频流只复制不转码。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(ffmpeg), "-y", "-i", str(source),
        "-map", "0:v:0", "-an", "-c:v", "copy",
        "-f", "mpeg2video", str(destination),
    ]
    run_command(command, error_log)
    if not destination.is_file() or destination.stat().st_size <= 0:
        raise RuntimeError("FFmpeg 未能提取有效 M2V 视频流")


def render_video(
    m2v_input: Path,
    temporary_video: Path,
    ffmpeg: Path,
    video_mode: str,
    preview_format: str,
    target_bitrate: int,
    error_log: Path,
    wav_path: Optional[Path] = None,
):
    """按指定格式生成预览视频。AVI/MOV 在此直接使用已还原 WAV，不读 PSS 音轨。"""
    temporary_video.parent.mkdir(parents=True, exist_ok=True)

    if preview_format == "m2v":
        shutil.copy2(m2v_input, temporary_video)
        return

    command = [str(ffmpeg), "-y", "-i", str(m2v_input)]
    audio_ok = wav_path is not None and wav_path.is_file() and preview_format in {"avi", "mov"}
    if audio_ok:
        command += ["-i", str(wav_path)]

    command += ["-map", "0:v:0"]
    if audio_ok:
        command += ["-map", "1:a:0"]
    else:
        command += ["-an"]

    vf = VIDEO_FILTERS[video_mode]
    if vf:
        command += ["-vf", vf]

    if video_mode == "ivtc":
        # fieldmatch/decimate 输出 24000/1001；禁止额外帧混合或强制补帧。
        command += ["-fps_mode", "passthrough"]

    bitrate_text = str(target_bitrate)
    maxrate_text = str(int(target_bitrate * 1.5))
    bufsize_text = str(int(target_bitrate * 2))

    if preview_format == "mp4":
        command += [
            "-c:v", "libx264", "-preset", "medium",
            "-b:v", bitrate_text, "-maxrate", maxrate_text,
            "-bufsize", bufsize_text, "-pix_fmt", "yuv420p",
            "-an", str(temporary_video),
        ]
    elif preview_format == "mpg":
        command += [
            "-c:v", "mpeg2video", "-b:v", bitrate_text,
            "-maxrate", maxrate_text, "-minrate", bitrate_text,
            "-bufsize", bufsize_text, "-pix_fmt", "yuv420p",
            "-an", "-f", "mpeg2video", str(temporary_video),
        ]
    elif preview_format == "y4m":
        command += [
            "-pix_fmt", "yuv420p", "-c:v", "rawvideo",
            "-f", "yuv4mpegpipe", str(temporary_video),
        ]
    elif preview_format == "avi":
        command += [
            "-c:v", "utvideo", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", str(temporary_video),
        ]
    elif preview_format == "mov":
        command += [
            "-c:v", "prores_ks", "-profile:v", "3",
            "-pix_fmt", "yuv422p10le",
            "-colorspace", "bt709",
            "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-c:a", "pcm_s16le",
            str(temporary_video),
        ]
    else:
        raise RuntimeError(f"未支持的预览格式：{preview_format}")

    run_command(command, error_log)
    if not temporary_video.is_file() or temporary_video.stat().st_size <= 0:
        raise RuntimeError("FFmpeg 未生成有效预览视频")


def probe_stream_types(ffprobe: Path, path: Path) -> list[str]:
    """用 JSON 读取流类型，避免 CSV 输出中的附加列/分隔符干扰判断。"""
    command = [
        str(ffprobe), "-v", "error",
        "-show_entries", "stream=codec_type",
        "-of", "json", str(path),
    ]
    result = run_command(command)
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"FFprobe 返回的流信息不是有效 JSON：{exc}") from exc

    streams = payload.get("streams", [])
    return [
        str(item.get("codec_type", "")).strip().lower()
        for item in streams
        if isinstance(item, dict) and item.get("codec_type")
    ]


def mux_audio(
    video_input: Path,
    wav_path: Optional[Path],
    final_video: Path,
    ffmpeg: Path,
    preview_format: str,
    error_log: Path,
):
    """将已从 PSS 私有音频结构还原的 WAV 封装/编码；绝不直接读取 PSS 音轨。"""
    final_video.parent.mkdir(parents=True, exist_ok=True)
    audio_ok = wav_path is not None and wav_path.is_file()
    command = [str(ffmpeg), "-y", "-i", str(video_input)]
    if audio_ok:
        command += ["-i", str(wav_path)]
    command += ["-map", "0:v:0"]
    if audio_ok:
        command += ["-map", "1:a:0"]
    else:
        command += ["-an"]

    if preview_format == "mp4":
        command += ["-c:v", "copy"]
        if audio_ok:
            command += ["-c:a", "aac", "-b:a", "192k"]
        command += ["-movflags", "+faststart", str(final_video)]
    elif preview_format == "mpg":
        command += ["-c:v", "copy"]
        if audio_ok:
            command += ["-c:a", "mp2", "-b:a", "192k"]
        command += ["-f", "mpeg", str(final_video)]
    else:
        raise RuntimeError(f"不能使用通用音视频封装处理格式：{preview_format}")

    run_command(command, error_log)
    if not final_video.is_file() or final_video.stat().st_size <= 0:
        raise RuntimeError("FFmpeg 未生成最终预览文件")


def make_raw_comparison(
    m2v_input: Path, source: Path, rel: Path, output_root: Path, ffmpeg: Path,
    ffprobe: Path, wav_path: Optional[Path], logfile: Path,
):
    """生成 _raw 对照：复用本次提取的 M2V，视频 copy + WAV 转 MP2。"""
    raw_video = output_root / "_raw" / rel.with_suffix(".mpg")
    error_log = output_root / "log" / f"{source.stem}_RAW封装.log"
    mux_audio(m2v_input, wav_path, raw_video, ffmpeg, "mpg", error_log)
    streams = probe_stream_types(ffprobe, raw_video)
    if "video" not in streams:
        raise RuntimeError("_raw 对照文件缺少视频流")
    if wav_path and wav_path.is_file() and "audio" not in streams:
        raise RuntimeError("_raw 对照文件未封装有效音频")
    log(f"原始对照已生成：{raw_video}", logfile)
    return "ok"


def process_video(
    source: Path,
    m2v_input: Path,
    rel: Path,
    output_root: Path,
    ffmpeg: Path,
    ffprobe: Path,
    video_mode: str,
    preview_format: str,
    audio_info: dict,
    logfile: Path,
):
    extension = {"mp4": ".mp4", "mpg": ".mpg", "y4m": ".y4m",
                 "avi": ".avi", "mov": ".mov", "m2v": ".m2v"}[preview_format]
    final_video = output_root / "_preview" / rel.with_suffix(extension)
    temp_m2v = m2v_input
    silent_video = output_root / "stream" / rel.with_name(
        rel.stem + ".silent" + {
            "mp4": ".mp4", "mpg": ".m2v", "y4m": ".y4m",
            "avi": ".avi", "mov": ".mov", "m2v": ".m2v",
        }[preview_format]
    )
    error_log = output_root / "log" / f"{source.stem}_FFmpeg视频.log"

    result = {
        "video_status": "unknown", "video_duration": "",
        "mux_status": "not_attempted", "notes": "",
        "source_video_bitrate_kbps": "", "source_video_fps": "",
        "output_video_fps": "", "target_video_bitrate_kbps": "",
        "preview_path": "", "preview_size_bytes": "",
    }

    audio_text = audio_info.get("audio_path", "")
    audio_path = Path(audio_text) if audio_text else None
    audio_ok = (
        audio_info.get("audio_status") == "ok"
        and audio_path is not None and audio_path.is_file()
    )

    try:
        # M2V 已由主流程从 PSS 提取；下游操作统一复用这一份。
        if not temp_m2v.is_file() or temp_m2v.stat().st_size <= 0:
            raise RuntimeError("临时 M2V 不存在或为空")

        if preview_format == "m2v":
            final_video.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(temp_m2v, final_video)
            result["video_duration"] = get_duration(ffprobe, final_video) or ""
            result["video_status"] = "ok"
            result["mux_status"] = "video_only"
            result["notes"] = "M2V 独立提取；原始 MPEG-2 视频流直接拷贝；无音轨"
        else:
            # 所有格式的探测、滤镜和转码均以 M2V 为输入。
            metrics = probe_video_metrics(ffprobe, temp_m2v)
            target_bitrate, output_fps = calculate_target_bitrate(
                metrics, preview_format, video_mode
            )
            result["source_video_bitrate_kbps"] = round(metrics["bitrate"] / 1000)
            result["source_video_fps"] = round(metrics["fps"], 3)
            result["output_video_fps"] = round(output_fps, 3)

            is_raw_copy = preview_format == "mpg" and video_mode == "raw"
            if is_raw_copy:
                log(
                    "视频处理方式：PSS→M2V→MPG；视频流直接拷贝；"
                    "视频转码=否；目标码率=不适用", logfile
                )
                shutil.copy2(temp_m2v, silent_video)
            else:
                # 仅 MPG/MP4 实际执行目标码率控制；MOV/AVI/Y4M 不设目标码率。
                if preview_format in {"mpg", "mp4"}:
                    result["target_video_bitrate_kbps"] = round(target_bitrate / 1000)
                    bitrate_note = (
                        f"目标码率={result['target_video_bitrate_kbps']} kbps"
                    )
                else:
                    result["target_video_bitrate_kbps"] = ""
                    bitrate_note = "码率限制=无"

                log(
                    f"视频编码参数：原始平均码率={result['source_video_bitrate_kbps']} kbps；"
                    f"原始帧率={result['source_video_fps']} fps；"
                    f"输出帧率={result['output_video_fps']} fps；"
                    f"{bitrate_note}；模式={video_mode}", logfile,
                )
                render_video(
                    temp_m2v, silent_video, ffmpeg, video_mode, preview_format,
                    target_bitrate, error_log,
                    audio_path if audio_ok else None,
                )

            if preview_format in {"avi", "mov", "y4m"}:
                final_video.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(silent_video), str(final_video))
            else:
                mux_audio(
                    silent_video, audio_path if audio_ok else None,
                    final_video, ffmpeg, preview_format, error_log,
                )

            streams = probe_stream_types(ffprobe, final_video)
            if "video" not in streams:
                raise RuntimeError("最终文件缺少视频流")
            if (
                preview_format in {"mpg", "mp4", "avi", "mov"}
                and audio_ok and "audio" not in streams
            ):
                raise RuntimeError("原始音频有效，但最终文件未检测到音频流")
            if preview_format == "y4m" and "audio" in streams:
                raise RuntimeError("Y4M 不应包含音频流")

            result["video_duration"] = get_duration(ffprobe, final_video) or ""
            result["video_status"] = "ok"
            result["mux_status"] = (
                "video_only" if preview_format == "y4m" or not audio_ok
                else "muxed"
            )
            if result["target_video_bitrate_kbps"]:
                bitrate_note = (
                    f"目标码率={result['target_video_bitrate_kbps']} kbps"
                )
            elif is_raw_copy:
                bitrate_note = "视频流直接拷贝"
            else:
                bitrate_note = "码率限制=无"
            result["notes"] = (
                f"格式={preview_format.upper()}；模式={video_mode}；"
                f"输出帧率={result['output_video_fps']} fps；{bitrate_note}；"
                f"音频={'已封装' if audio_ok and preview_format != 'y4m' else '独立 WAV/无音轨'}"
            )

            # _raw 复用同一份 M2V，不重复从 PSS 拆流。
            if preview_format in {"mpg", "y4m", "avi", "mov"} and video_mode != "raw":
                raw_status = make_raw_comparison(
                    temp_m2v, source, rel, output_root, ffmpeg, ffprobe,
                    audio_path if audio_ok else None, logfile,
                )
                result["notes"] += f"；_raw对照={raw_status}"

        if final_video.is_file():
            result["preview_path"] = str(final_video.relative_to(output_root))
            result["preview_size_bytes"] = final_video.stat().st_size
        return result

    except Exception as exc:
        result["video_status"] = "error"
        result["mux_status"] = "error"
        result["notes"] = str(exc)
        log(f"视频处理失败：{source}：{exc}", logfile)
        return result
    finally:
        # stream 仍是缓存区：本函数只清理中间视频；
        # 临时 M2V 由主流程在原始信息统计、音频和视频处理全部结束后统一清理。
        for temporary in (silent_video,):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


# ============================================================
# 汇总及文件发现
# ============================================================

def write_summary(output_root: Path, rows: list[dict]):
    log_dir = output_root / "log"
    log_dir.mkdir(parents=True, exist_ok=True)

    csv_path = log_dir / "处理汇总.csv"

    columns = [
        "相对路径",
        "音频状态",
        "音频时长秒",
        "PTS文件",
        "首个PTS原始值",
        "视频状态",
        "视频时长秒",
        "原始视频码率kbps",
        "原始视频帧率fps",
        "输出视频帧率fps",
        "目标视频码率kbps",
        "封装状态",
        "预览格式",
        "视频模式",
        "预览文件",
        "预览文件大小字节",
        "备注",
    ]

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=columns,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def discover_pss(input_root: Path, only: Optional[str] = None):
    files = sorted(
        (
            p for p in input_root.rglob("*")
            if p.is_file() and p.suffix.lower() == ".pss"
        ),
        key=lambda p: str(p.relative_to(input_root)).lower(),
    )

    if only:
        wanted = only.replace("\\", "/").lower()

        files = [
            p for p in files
            if (
                p.name.lower() == wanted
                or str(p.relative_to(input_root)).replace("\\", "/").lower()
                == wanted
            )
        ]

    return files


# ============================================================
# 主程序
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="DATA1 / DATA3 PSS 音视频整合工具 V3.6"
    )

    parser.add_argument(
        "--package",
        choices=["DATA1", "DATA3"],
        help="拆包目标：DATA1 或 DATA3",
    )

    parser.add_argument(
        "--data",
        type=Path,
        help="自定义输入拆包目录",
    )

    parser.add_argument(
        "--output",
        type=Path,
        help="自定义输出目录",
    )

    parser.add_argument(
        "--ffmpeg",
        type=Path,
        default=DEFAULT_FFMPEG,
        help="ffmpeg.exe 完整路径",
    )

    parser.add_argument(
        "--audio-route",
        choices=["reorder", "ffmpeg"],
        default="reorder",
        help="音频路线：reorder（默认）或 ffmpeg",
    )

    parser.add_argument(
        "--video-mode",
        choices=list(VIDEO_FILTERS.keys()),
        default=None,
        help="视频处理方式：raw（默认）、bwdif-frame、bwdif-field、yadif-frame、ivtc；m2v 模式禁止填写",
    )

    parser.add_argument(
        "--preview-format",
        choices=["mp4", "mpg", "y4m", "avi", "mov", "m2v"],
        default="mpg",
        help="预览格式：mpg（默认）、mp4、y4m、avi、mov、m2v",
    )

    parser.add_argument(
        "--diagnostic",
        action="store_true",
        help="仅进行音频诊断，不处理视频",
    )

    parser.add_argument(
        "--only",
        help="只处理指定文件名或相对路径",
    )

    args = parser.parse_args()

    # M2V 是独立提取模式，严格拒绝用户显式传入任何 --video-mode（包括 raw）。
    video_mode_was_explicit = any(
        token == "--video-mode" or token.startswith("--video-mode=")
        for token in sys.argv[1:]
    )
    if args.preview_format == "m2v":
        if video_mode_was_explicit:
            parser.error("--preview-format m2v 是独立模式，不接受 --video-mode 参数（包括 raw）。")
        args.video_mode = "m2v"
    else:
        args.video_mode = args.video_mode or "raw"
        if args.preview_format in {"y4m", "avi", "mov"} and args.video_mode != "ivtc":
            parser.error(f"--preview-format {args.preview_format} 只能与 --video-mode ivtc 一起使用。")

    package = args.package

    if package is None:
        print("选择拆包目标：")
        print("  DATA1")
        print("  DATA3")

        while True:
            package = input("请输入 DATA1 或 DATA3：").strip().upper()

            if package in ("DATA1", "DATA3"):
                break

            print("输入无效，请明确输入 DATA1 或 DATA3。")

    input_root = args.data or DEFAULT_INPUTS[package]
    output_root = args.output or DEFAULT_OUTPUTS[package]
    ffmpeg = args.ffmpeg

    try:
        input_root = input_root.resolve()
        output_root = output_root.resolve()
        ffmpeg = ffmpeg.resolve()

        if not input_root.is_dir():
            raise FileNotFoundError(f"输入目录不存在：\n{input_root}")

        ffprobe = check_tools(ffmpeg)

        # 创建任何子目录前，先检查整个输出根目录。
        ensure_empty_output_root(output_root)

        # 两种模式都创建这三个目录。
        (output_root / "audio").mkdir(parents=True, exist_ok=True)
        (output_root / "stream").mkdir(parents=True, exist_ok=True)
        (output_root / "log").mkdir(parents=True, exist_ok=True)

        # 只有正常模式创建视频输出与回封预留目录。
        if not args.diagnostic:
            (output_root / "_preview").mkdir(parents=True, exist_ok=True)
            (output_root / "_edit").mkdir(parents=True, exist_ok=True)
            if (args.preview_format in {"mpg", "y4m", "avi", "mov"}
                    and args.video_mode not in {"raw", "m2v"}):
                (output_root / "_raw").mkdir(parents=True, exist_ok=True)

        logfile = output_root / "log" / "运行记录.log"

        log(f"目标包：{package}", logfile)
        log(f"输入目录：{input_root}", logfile)
        log(f"输出目录：{output_root}", logfile)
        log(
            f"模式：{'音频诊断' if args.diagnostic else '正常整合'}",
            logfile,
        )
        if not args.diagnostic:
            log(f"预览格式：{args.preview_format.upper()}", logfile)
            log(f"视频模式：{args.video_mode}", logfile)

        files = discover_pss(input_root, args.only)

        if not files:
            raise RuntimeError(
                f"没有找到符合条件的 .PSS 文件：\n{input_root}"
                + (f"\n筛选条件：{args.only}" if args.only else "")
            )

        log(f"待处理 PSS 文件数量：{len(files)}", logfile)

        summary_rows = []
        original_video_rows = []

        for index, source in enumerate(files, 1):
            rel = source.relative_to(input_root)
            log(f"[{index}/{len(files)}] {rel}", logfile)

            temp_m2v = output_root / "stream" / rel.with_name(
                rel.stem + ".source.m2v"
            )
            try:
                # 每个 PSS 只提取一次 M2V；它是本文件所有视频相关工作的统一源头。
                extract_m2v(source, temp_m2v, ffmpeg, output_root / "log" / f"{source.stem}_M2V提取.log")
                original_info = collect_original_video_info(
                    ffprobe=ffprobe,
                    source=source,
                    m2v_path=temp_m2v,
                )
            except Exception as exc:
                original_info = {
                    "filename": source.stem, "bitrate_mode": "",
                    "bitrate_kbps": "", "max_bitrate_kbps": "",
                    "file_size_bytes": "", "status": f"读取失败：{exc}",
                }
                log(f"原始视频信息读取失败：{source}：{exc}", logfile)
            original_video_rows.append(original_info)

            try:
                audio_info = extract_audio(
                    source=source,
                    rel=rel,
                    output_root=output_root,
                    ffmpeg=ffmpeg,
                    audio_route=args.audio_route,
                    diagnostic=args.diagnostic,
                    logfile=logfile,
                )

                video_info = {
                    "video_status": "diagnostic_skipped",
                    "video_duration": "",
                    "source_video_bitrate_kbps": "",
                    "source_video_fps": "",
                    "output_video_fps": "",
                    "target_video_bitrate_kbps": "",
                    "preview_path": "",
                    "preview_size_bytes": "",
                    "mux_status": "diagnostic_skipped",
                    "notes": "",
                }

                if not args.diagnostic:
                    video_info = process_video(
                        source=source,
                        m2v_input=temp_m2v,
                        rel=rel,
                        output_root=output_root,
                        ffmpeg=ffmpeg,
                        ffprobe=ffprobe,
                        video_mode=args.video_mode,
                        preview_format=args.preview_format,
                        audio_info=audio_info,
                        logfile=logfile,
                    )
            finally:
                # 音频、视频、原始信息统计均结束后，统一清理临时 M2V。
                try:
                    temp_m2v.unlink(missing_ok=True)
                except OSError:
                    pass

            notes = "；".join(
                item for item in [
                    audio_info.get("notes", ""),
                    video_info.get("notes", ""),
                ] if item
            )

            summary_rows.append({
                "相对路径": str(rel),
                "音频状态": audio_info.get("audio_status", ""),
                "音频时长秒": audio_info.get("audio_duration", ""),
                "PTS文件": audio_info.get("pts_path", ""),
                "首个PTS原始值": audio_info.get("first_pts", ""),
                "视频状态": video_info.get("video_status", ""),
                "视频时长秒": video_info.get("video_duration", ""),
                "原始视频码率kbps": video_info.get("source_video_bitrate_kbps", ""),
                "原始视频帧率fps": video_info.get("source_video_fps", ""),
                "输出视频帧率fps": video_info.get("output_video_fps", ""),
                "目标视频码率kbps": video_info.get("target_video_bitrate_kbps", ""),
                "封装状态": video_info.get("mux_status", ""),
                "预览格式": args.preview_format if not args.diagnostic else "",
                "视频模式": args.video_mode if not args.diagnostic else "",
                "预览文件": video_info.get("preview_path", ""),
                "预览文件大小字节": video_info.get("preview_size_bytes", ""),
                "备注": notes,
            })

            log(
                f"完成：音频={audio_info.get('audio_status')}，"
                f"视频={video_info.get('video_status')}，"
                f"封装={video_info.get('mux_status')}",
                logfile,
            )

        write_summary(output_root, summary_rows)
        write_original_video_info(output_root, original_video_rows)

        log("全部处理完成。", logfile)
        log(f"原始视频信息汇总：{output_root / 'log' / '原始视频信息汇总.csv'}", logfile)
        log(
            f"汇总表：{output_root / 'log' / '处理汇总.csv'}",
            logfile,
        )

        if args.diagnostic:
            log("诊断模式：未创建 _preview 和 _edit。", logfile)
        else:
            log(f"视频输出：{output_root / '_preview'}", logfile)
            log(f"预览格式：{args.preview_format.upper()}", logfile)
            log(f"音频输出：{output_root / 'audio'}", logfile)
            log(f"回封预留目录：{output_root / '_edit'}", logfile)

    except Exception as exc:
        print("\n运行终止：")
        print(exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
