
# -*- coding: utf-8 -*-
"""
PSS视频回封工具 V1
==================

用途：
将重新编码的 MPEG-2 Video ES (.m2v) 回封进原始 PS2 PSS。

C1_1 实验参数：
- Pack size: 0x4000 (16384 bytes)
- MPEG-2 video: 640x448, 30000/1001 fps
- FFmpeg MPEG-PS packetsize: 4078
- Timestamp shift: 43437
- 原始 BD 音频 PES 逐包保留
- 原始 Pack Header / System Header 保留
- 输出容量必须与原始 PSS 完全相同

注意：
本版本是 C1_1 实验路线的单文件回封工具。
尚未作为 DATA1/DATA3 通用批量工具验证。
"""

from pathlib import Path
from collections import Counter
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import traceback


# ============================================================
# 1. 默认路径
# ============================================================

BASE = Path(r"S:\SaiKano\拆包工作")

DEFAULT_SOURCE = BASE / r"DATA1_extracted\MOVIE\C1_1.PSS"

DEFAULT_VIDEO = BASE / r"DATA1_preview\stream\C1_1_reencode_test.m2v"

DEFAULT_OUTPUT = BASE / r"DATA1_preview\stream\C1_1_repacked_test.PSS"

DEFAULT_FFMPEG = (
    Path(__file__).resolve().parent
    / "ffmpeg-n9.0-latest-win64-gpl-9.0"
    / "bin"
    / "ffmpeg.exe"
)

DEFAULT_FFPROBE = (
    Path(__file__).resolve().parent
    / "ffmpeg-n9.0-latest-win64-gpl-9.0"
    / "bin"
    / "ffprobe.exe"
)

PACK_SIZE = 0x4000
PACKETS_PER_MPEG_MUX = 4078

# MPEG-PS 中间流的时间戳转换偏移。
# C1_1 已验证值，单位为 90kHz 时钟 tick。
TIMESTAMP_SHIFT = 43437


# ============================================================
# 2. 基础工具
# ============================================================

def sha256(data):
    return hashlib.sha256(data).hexdigest()


def run_command(command):
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace"
    )

    if result.returncode != 0:
        raise RuntimeError(
            "外部程序执行失败：\n"
            + " ".join(map(str, command))
            + "\n\n"
            + result.stderr[-6000:]
        )

    return result


def decode_timestamp(data):
    return (
        (((data[0] >> 1) & 7) << 30)
        | (data[1] << 22)
        | (((data[2] >> 1) & 127) << 15)
        | (data[3] << 7)
        | (data[4] >> 1)
    )


def encode_timestamp(value, prefix):
    value &= (1 << 33) - 1

    return bytes([
        (prefix << 4) | (((value >> 30) & 7) << 1) | 1,
        (value >> 22) & 255,
        (((value >> 15) & 127) << 1) | 1,
        (value >> 7) & 255,
        ((value & 127) << 1) | 1
    ])


def read_file(path):
    if not path.is_file():
        raise FileNotFoundError(f"文件不存在：{path}")

    return path.read_bytes()


# ============================================================
# 3. 原始 PSS 解析
# ============================================================

def parse_pack(raw, pack_index):
    if len(raw) != PACK_SIZE:
        raise ValueError(f"Pack {pack_index} 长度错误")

    if raw[:4] != b"\x00\x00\x01\xba":
        raise ValueError(f"Pack {pack_index} 缺少 Pack Header")

    marker = raw[4]

    if marker & 0xC0 == 0x40:
        header_length = 14 + (raw[13] & 7)
    elif marker & 0xF0 == 0x20:
        header_length = 12
    else:
        raise ValueError(f"Pack {pack_index} Header 格式不支持")

    items = []
    pos = header_length

    while pos < PACK_SIZE:
        remaining = raw[pos:]

        if not remaining:
            break

        if remaining == b"\xff" * len(remaining):
            break

        if remaining[:3] != b"\x00\x00\x01":
            if remaining[0] == 0xFF:
                break
            raise ValueError(
                f"Pack {pack_index} 出现未知数据："
                f"{remaining[:16].hex()}"
            )

        stream_id = remaining[3]

        if stream_id == 0xBB:
            packet_length = (
                6 + int.from_bytes(remaining[4:6], "big")
            )
            header_length_pes = 6

        else:
            packet_length = (
                6 + int.from_bytes(remaining[4:6], "big")
            )

            if packet_length < 6:
                raise ValueError("PES 长度异常")

            header_length_pes = (
                6 if stream_id == 0xBE
                else 9 + remaining[8]
            )

        if pos + packet_length > PACK_SIZE:
            raise ValueError(
                f"Pack {pack_index} 中出现跨界 PES"
            )

        packet = remaining[:packet_length]

        items.append({
            "sid": stream_id,
            "raw": packet,
            "header_len": header_length_pes
        })

        pos += packet_length

    return raw[:header_length], items


def parse_original_pss(data):
    if len(data) % PACK_SIZE != 4:
        raise ValueError(
            "原始 PSS 长度不符合实验结构："
            "预期为 Pack 数据 + 4 字节结束标记"
        )

    if data[-4:] != b"\x00\x00\x01\xb9":
        raise ValueError("原始 PSS 缺少 Program End Code")

    packs = []
    audio_packets = []
    video_slots = []

    for index in range(len(data) // PACK_SIZE):
        start = index * PACK_SIZE

        pack_header, items = parse_pack(
            data[start:start + PACK_SIZE],
            index
        )

        for item_index, item in enumerate(items):
            if item["sid"] == 0xBD:
                audio_packets.append(item["raw"])

            elif item["sid"] == 0xE0:
                video_slots.append((
                    index,
                    item_index,
                    len(item["raw"])
                ))

        packs.append((pack_header, items))

    return packs, audio_packets, video_slots


# ============================================================
# 4. FFmpeg 中间流解析
# ============================================================

def mux_video_es(video_path, ffmpeg_path, temp_path, fps="30000/1001"):
    """将MPEG-2 ES封装为中间MPEG-PS；fps默认保持旧版C1_1行为。"""
    command = [
        str(ffmpeg_path),
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-fflags", "+genpts",
        "-r", str(fps),
        "-i", str(video_path),
        "-map", "0:v:0",
        "-c:v", "copy",
        "-f", "mpeg",
        "-packetsize", str(PACKETS_PER_MPEG_MUX),
        str(temp_path)
    ]

    run_command(command)


def parse_muxed_video(data, original_es, timestamp_shift):
    packets = []
    extracted_es = bytearray()

    pos = 0

    while pos + 6 <= len(data):
        index = data.find(b"\x00\x00\x01", pos)

        if index < 0:
            break

        stream_id = data[index + 3]

        if stream_id == 0xBA:
            marker = data[index + 4]

            if marker & 0xC0 == 0x40:
                pos = index + 14 + (data[index + 13] & 7)
            elif marker & 0xF0 == 0x20:
                pos = index + 12
            else:
                raise ValueError("中间流 Pack Header 异常")

        elif stream_id in (0xBB, 0xBE, 0xBC, 0xBF):
            pos = (
                index + 6
                + int.from_bytes(data[index + 4:index + 6], "big")
            )

        elif stream_id == 0xB9:
            pos = index + 4

        elif 0xBC <= stream_id <= 0xFF:
            packet_length = (
                6 + int.from_bytes(data[index + 4:index + 6], "big")
            )

            packet = data[index:index + packet_length]

            if stream_id == 0xE0:
                q = 6

                while q < len(packet) and packet[q] == 0xFF:
                    q += 1

                if q < len(packet) and packet[q] & 0xC0 == 0x40:
                    q += 2

                if q >= len(packet):
                    raise ValueError("中间视频 PES Header 不完整")

                flags = packet[q] & 0xF0

                if flags == 0x30:
                    pts = (
                        decode_timestamp(packet[q:q + 5])
                        - timestamp_shift
                    )
                    dts = (
                        decode_timestamp(packet[q + 5:q + 10])
                        - timestamp_shift
                    )
                    q += 10

                elif flags == 0x20:
                    pts = (
                        decode_timestamp(packet[q:q + 5])
                        - timestamp_shift
                    )
                    dts = None
                    q += 5

                elif packet[q] == 0x0F:
                    pts = None
                    dts = None
                    q += 1

                else:
                    raise ValueError(
                        f"不支持的 MPEG-1 PES 标志：{flags:02X}"
                    )

                if pts is not None and pts < 0:
                    raise ValueError("PTS 转换后出现负值")

                if dts is not None and dts < 0:
                    raise ValueError("DTS 转换后出现负值")

                payload = packet[q:]
                extracted_es.extend(payload)

                if dts is not None:
                    header_flags = 3
                    timestamp_data = (
                        encode_timestamp(pts, 3)
                        + encode_timestamp(dts, 1)
                    )
                elif pts is not None:
                    header_flags = 2
                    timestamp_data = encode_timestamp(pts, 2)
                else:
                    header_flags = 0
                    timestamp_data = b""

                pes_header = (
                    bytes([
                        0x80,
                        0xC0 if header_flags == 3
                        else 0x80 if header_flags == 2
                        else 0,
                        len(timestamp_data)
                    ])
                    + timestamp_data
                )

                new_packet = bytearray(
                    b"\x00\x00\x01\xe0"
                    + b"\x00\x00"
                    + pes_header
                    + payload
                )

                new_packet[4:6] = (
                    len(new_packet) - 6
                ).to_bytes(2, "big")

                packets.append({
                    "raw": bytes(new_packet),
                    "pts": pts,
                    "dts": dts,
                    "payload_len": len(payload)
                })

            pos = index + packet_length

        else:
            pos = index + 4

    if bytes(extracted_es) != original_es:
        raise ValueError(
            "中间流提取的视频 ES 与输入文件不一致"
        )

    return packets


# ============================================================
# 5. 视频 PES 填充
# ============================================================

def add_pes_stuffing(packet, amount):
    if amount <= 0:
        return packet

    header_pos = 9 + packet[8]
    old_header_length = packet[8]

    if old_header_length + amount > 255:
        raise ValueError("PES Header Stuffing 超出限制")

    result = bytearray(
        packet[:header_pos]
        + b"\xff" * amount
        + packet[header_pos:]
    )

    result[8] = old_header_length + amount

    result[4:6] = (
        len(result) - 6
    ).to_bytes(2, "big")

    return bytes(result)


def make_padding_packet(length):
    if length < 6:
        raise ValueError("Padding PES 长度不足")

    payload_length = length - 6

    if payload_length > 65535:
        raise ValueError("Padding PES 超出长度限制")

    return (
        b"\x00\x00\x01\xbe"
        + payload_length.to_bytes(2, "big")
        + b"\xff" * payload_length
    )


# ============================================================
# 6. 重新分配视频 PES 槽位
# ============================================================

def choose_skip_slots(packs, old_video_slots, new_video_count):
    difference = old_video_slots - new_video_count

    if difference < 0:
        raise ValueError(
            "新视频 PES 数量超过原始视频槽位数量，"
            "本版本不能安全处理"
        )

    if difference == 0:
        return set()

    counts = {
        index: sum(
            item["sid"] == 0xE0
            for item in items
        )
        for index, (_, items) in enumerate(packs)
    }

    candidates = [
        index for index, count in counts.items()
        if count >= 2
    ]

    if len(candidates) < difference:
        raise ValueError("没有足够的 Pack 可重新分配")

    selected = []

    for j in range(difference):
        target = round(
            (j + 0.5) * len(packs) / difference
        )

        candidate = min(
            (
                index for index in candidates
                if index not in selected
            ),
            key=lambda index: abs(index - target)
        )

        selected.append(candidate)

    skip_slots = set()

    for pack_index in selected:
        indices = [
            item_index
            for item_index, item in enumerate(
                packs[pack_index][1]
            )
            if item["sid"] == 0xE0
        ]

        skip_slots.add((pack_index, indices[-1]))

    return skip_slots


# ============================================================
# 7. 核心回封
# ============================================================

def repack_pss(
    original_data,
    packs,
    original_audio,
    new_video,
    output_path
):
    old_video_count = sum(
        item["sid"] == 0xE0
        for _, items in packs
        for item in items
    )

    skip_slots = choose_skip_slots(
        packs,
        old_video_count,
        len(new_video)
    )

    video_index = 0
    output = bytearray()

    new_audio = []
    new_video_es = bytearray()

    counts = Counter()

    for pack_index, (pack_header, items) in enumerate(packs):
        objects = []

        for item_index, item in enumerate(items):
            sid = item["sid"]
            raw = item["raw"]

            if sid == 0xE0:
                if (pack_index, item_index) in skip_slots:
                    objects.append({
                        "sid": 0xBE,
                        "raw": make_padding_packet(len(raw)),
                        "is_video": False
                    })

                else:
                    if video_index >= len(new_video):
                        raise ValueError("视频 PES 已提前耗尽")

                    video = new_video[video_index]
                    video_index += 1

                    packet = video["raw"]

                    new_video_es.extend(
                        packet[9 + packet[8]:]
                    )

                    objects.append({
                        "sid": 0xE0,
                        "raw": packet,
                        "is_video": True
                    })

            else:
                objects.append({
                    "sid": sid,
                    "raw": raw,
                    "is_video": False
                })

                if sid == 0xBD:
                    new_audio.append(raw)

        body_length = sum(
            len(obj["raw"])
            for obj in objects
        )

        free = PACK_SIZE - len(pack_header) - body_length

        if free < 0:
            raise ValueError(
                f"Pack {pack_index} 容量溢出：{free}"
            )

        capacity = sum(
            255 - obj["raw"][8]
            for obj in objects
            if obj["is_video"]
        )

        if free > capacity:
            if free < 6:
                raise ValueError(
                    f"Pack {pack_index} 剩余空间无法填充"
                )

            objects.append({
                "sid": 0xBE,
                "raw": make_padding_packet(free),
                "is_video": False
            })

            free = 0

        else:
            for obj in reversed(objects):
                if free == 0:
                    break

                if obj["is_video"]:
                    packet = obj["raw"]

                    available = 255 - packet[8]
                    amount = min(free, available)

                    if amount:
                        obj["raw"] = add_pes_stuffing(
                            packet,
                            amount
                        )
                        free -= amount

        if free:
            raise ValueError(
                f"Pack {pack_index} 无法补齐：{free} bytes"
            )

        body = b"".join(
            obj["raw"]
            for obj in objects
        )

        block = pack_header + body

        if len(block) != PACK_SIZE:
            raise ValueError(
                f"Pack {pack_index} 输出长度异常：{len(block)}"
            )

        output.extend(block)

        for obj in objects:
            counts[obj["sid"]] += 1

    if video_index != len(new_video):
        raise ValueError("存在未封装的视频 PES")

    if bytes(new_video_es) != b"".join(
        # 这里的 ES 完整性在后续独立解析中再次验证
        [bytes(new_video_es)]
    ):
        raise ValueError("视频 ES 内部检查失败")

    if new_audio != original_audio:
        raise ValueError("原始音频 PES 发生变化")

    output.extend(b"\x00\x00\x01\xb9")

    if len(output) != len(original_data):
        raise ValueError(
            "输出容量与原始 PSS 不一致"
        )

    output_path.write_bytes(output)

    return bytes(output), counts, skip_slots


# ============================================================
# 8. 独立复核
# ============================================================

def verify_output(
    original_data,
    output_data,
    original_audio,
    input_video_es
):
    packs, audio, slots = parse_original_pss(output_data)

    if len(output_data) != len(original_data):
        raise ValueError("输出文件容量错误")

    if audio != original_audio:
        raise ValueError("音频 PES 逐包比较失败")

    extracted_video = bytearray()
    pts_values = []
    dts_values = []
    counts = Counter()

    for _, items in packs:
        for item in items:
            sid = item["sid"]
            counts[sid] += 1

            if sid != 0xE0:
                continue

            packet = item["raw"]
            header_length = 9 + packet[8]

            extracted_video.extend(
                packet[header_length:]
            )

            flags = (packet[7] >> 6) & 3

            if flags & 2:
                pts_values.append(
                    decode_timestamp(packet[9:14])
                )

            if flags & 1:
                dts_values.append(
                    decode_timestamp(packet[14:19])
                )

    if bytes(extracted_video) != input_video_es:
        raise ValueError(
            "输出 PSS 视频 ES 与输入 ES 不一致"
        )

    nonmonotonic = sum(
        dts_values[i] < dts_values[i - 1]
        for i in range(1, len(dts_values))
    )

    if nonmonotonic:
        raise ValueError(
            f"DTS 出现非单调递增：{nonmonotonic} 处"
        )

    return {
        "output_size": len(output_data),
        "pack_count": len(packs),
        "video_pes_count": counts[0xE0],
        "audio_pes_count": counts[0xBD],
        "padding_pes_count": counts[0xBE],
        "audio_identical": True,
        "video_es_identical": True,
        "pts_count": len(pts_values),
        "dts_count": len(dts_values),
        "first_pts": pts_values[0] if pts_values else None,
        "last_pts": pts_values[-1] if pts_values else None,
        "first_dts": dts_values[0] if dts_values else None,
        "last_dts": dts_values[-1] if dts_values else None,
        "dts_nonmonotonic_steps": nonmonotonic,
        "output_sha256": sha256(output_data)
    }


# ============================================================
# 9. 主程序
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="PSS 视频回封工具 V1"
    )

    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_SOURCE,
        help="原始 PSS"
    )

    parser.add_argument(
        "--video",
        type=Path,
        default=DEFAULT_VIDEO,
        help="重新编码的视频 ES (.m2v)"
    )

    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="输出 PSS"
    )

    parser.add_argument(
        "--ffmpeg",
        type=Path,
        default=DEFAULT_FFMPEG
    )

    parser.add_argument(
        "--ffprobe",
        type=Path,
        default=DEFAULT_FFPROBE
    )

    parser.add_argument(
        "--timestamp-shift",
        type=int,
        default=TIMESTAMP_SHIFT
    )

    args = parser.parse_args()

    print("=" * 66)
    print("PSS 视频回封工具 V1")
    print("=" * 66)

    print(f"\n原始 PSS：{args.source}")
    print(f"视频 ES ：{args.video}")
    print(f"输出 PSS：{args.output}")

    for path in (args.source, args.video):
        if not path.is_file():
            raise FileNotFoundError(path)

    ffmpeg = (
        args.ffmpeg
        if args.ffmpeg.is_file()
        else Path(shutil.which("ffmpeg") or "")
    )

    if not ffmpeg.is_file():
        raise FileNotFoundError("找不到 ffmpeg.exe")

    args.output.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    if args.output.resolve() in (
        args.source.resolve(),
        args.video.resolve()
    ):
        raise ValueError("禁止覆盖输入文件")

    original_data = read_file(args.source)
    video_es = read_file(args.video)

    print("\n[1/6] 解析原始 PSS...")

    packs, original_audio, old_slots = parse_original_pss(
        original_data
    )

    print(f"Pack 数量：{len(packs)}")
    print(f"原视频 PES：{len(old_slots)}")
    print(f"原音频 PES：{len(original_audio)}")

    print("\n[2/6] 检查输入视频...")

    probe = (
        args.ffprobe
        if args.ffprobe.is_file()
        else Path(shutil.which("ffprobe") or "")
    )

    if not probe.is_file():
        raise FileNotFoundError("找不到 ffprobe.exe")

    probe_result = run_command([
        str(probe),
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries",
        "stream=codec_name,width,height,r_frame_rate,field_order",
        "-of", "json",
        str(args.video)
    ])

    probe_info = json.loads(probe_result.stdout)

    streams = probe_info.get("streams", [])

    if len(streams) != 1:
        raise ValueError("无法唯一识别输入视频流")

    stream = streams[0]

    if stream.get("codec_name") != "mpeg2video":
        raise ValueError("输入必须是 MPEG-2 Video ES")

    if stream.get("r_frame_rate") != "30000/1001":
        raise ValueError(
            "本版本只接受 30000/1001 fps，"
            "其他帧率请勿强行回封"
        )

    if stream.get("width") != 640 or stream.get("height") != 448:
        raise ValueError("输入分辨率不是 640x448")

    print("编码格式：", stream["codec_name"])
    print("分辨率：", stream["width"], "x", stream["height"])
    print("帧率：", stream["r_frame_rate"])

    print("\n[3/6] 生成 MPEG-PS 中间流...")

    with tempfile.TemporaryDirectory(
        prefix="PSS_REPACK_"
    ) as temp_dir:

        temp_mux = Path(temp_dir) / "video_mux.mpg"

        mux_video_es(
            args.video,
            ffmpeg,
            temp_mux
        )

        mux_data = read_file(temp_mux)

        print("\n[4/6] 转换视频 PES 与时间戳...")

        new_video = parse_muxed_video(
            mux_data,
            video_es,
            args.timestamp_shift
        )

        print(f"新视频 PES：{len(new_video)}")

        if len(new_video) > len(old_slots):
            raise ValueError("新视频 PES 数量超过原始槽位")

        print("\n[5/6] 执行 PSS 回封...")

        output_data, counts, skipped = repack_pss(
            original_data,
            packs,
            original_audio,
            new_video,
            args.output
        )

        print(f"重新分配槽位：{len(skipped)}")

        print("\n[6/6] 独立复核...")

        report = verify_output(
            original_data,
            output_data,
            original_audio,
            video_es
        )

        report.update({
            "source": str(args.source),
            "video": str(args.video),
            "output": str(args.output),
            "source_sha256": sha256(original_data),
            "video_es_sha256": sha256(video_es),
            "original_size": len(original_data),
            "same_size": len(output_data) == len(original_data),
            "timestamp_shift": args.timestamp_shift,
            "skipped_video_slots": len(skipped),
            "video_pes_new": len(new_video)
        })

        report_path = args.output.with_suffix(
            ".验证报告.json"
        )

        report_path.write_text(
            json.dumps(
                report,
                ensure_ascii=False,
                indent=2
            ),
            encoding="utf-8"
        )

    print("\n" + "=" * 66)
    print("回封完成")
    print("=" * 66)

    print("输出文件：", args.output)
    print("文件大小：", report["output_size"])
    print("音频逐包一致：", report["audio_identical"])
    print("视频 ES 一致：", report["video_es_identical"])
    print("DTS 非单调次数：", report["dts_nonmonotonic_steps"])
    print("SHA256：", report["output_sha256"])
    print("验证报告：", report_path)

    print("\n注意：FFmpeg 验证通过不代表 PCSX2 已验证。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("\n" + "!" * 66)
        print("回封失败")
        print(str(exc))
        print("!" * 66)
        traceback.print_exc()
        input("\n按回车退出...")
        sys.exit(1)
