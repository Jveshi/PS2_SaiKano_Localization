# -*- coding: utf-8 -*-
"""
PSS音频编码核心_V1.py

将任意常见音频输入（MP3/WAV/AAC/FLAC/MP4等）解码为原始PSS所需的
PCM格式，并按已验证的 SShd/SSbd + 512字节声道分块规则重建BD私有音频流。

重要：
- original.pss：原始PSS，只用于读取音频参数、原始音频时长上限和BD PES模板。
- base.pss：已经完成视频回封的PSS，作为最终输出的底板。
- input_audio：新的音频文件，支持FFmpeg可解码的输入格式。
- 不修改输入文件；输出到独立文件。
- 当前版本仅针对已验证的双声道、16-bit PCM、512-byte声道分块结构。
- 若PES槽位不能无损合法填充，脚本会停止，不会猜测写入。
"""

from __future__ import annotations
import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from collections import Counter

PREFIX = b"\xFF\xA0\x00\x00"
START = b"\x00\x00\x01"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_pts(header: bytes):
    if len(header) < 14:
        return None
    flags = (header[7] >> 6) & 3
    def dec(b):
        if len(b) != 5:
            return None
        return (((b[0] >> 1) & 7) << 30) | (b[1] << 22) | (((b[2] >> 1) & 0x7F) << 15) | (b[3] << 7) | ((b[4] >> 1) & 0x7F)
    if flags in (2, 3):
        return dec(header[9:14])
    return None


def parse_pes_payload_offset(packet: bytes, stream_id: int) -> int:
    # BD 和 E0-EF 均为 MPEG-2 PES 风格头部。
    if stream_id in (0xBD,) or 0xE0 <= stream_id <= 0xEF:
        if len(packet) < 9:
            raise ValueError("PES头部不足9字节")
        if (packet[6] & 0xC0) != 0x80:
            raise ValueError(f"不是预期的MPEG-2 PES头：{packet[:12].hex(' ')}")
        off = 9 + packet[8]
        if off > len(packet):
            raise ValueError("PES header_data_length 超出包长度")
        return off
    return 6


def scan_ps(data: bytes):
    """按PS包长度顺序扫描，避免在PES payload内部误识别起始码。"""
    packets = []
    pos = 0
    size = len(data)
    while pos + 4 <= size:
        start = data.find(START, pos)
        if start < 0 or start + 4 > size:
            break
        sid = data[start + 3]

        if sid == 0xBA:  # Pack Header
            if start + 14 > size:
                raise ValueError(f"Pack Header截断：{start:#x}")
            if (data[start + 4] & 0xC0) == 0x40:
                packet_end = start + 14 + (data[start + 13] & 7)
            else:
                packet_end = start + 12
            if packet_end > size:
                raise ValueError("Pack Header越界")
            packets.append({"sid": sid, "start": start, "end": packet_end, "header_len": None})
            pos = packet_end
            continue

        if sid == 0xB9:
            packets.append({"sid": sid, "start": start, "end": start + 4, "header_len": None})
            pos = start + 4
            continue

        if start + 6 > size:
            break
        plen = int.from_bytes(data[start + 4:start + 6], "big")
        if plen:
            packet_end = start + 6 + plen
        else:
            nxt = data.find(START, start + 6)
            packet_end = nxt if nxt >= 0 else size
        if packet_end > size or packet_end <= start + 6:
            raise ValueError(f"非法PS包长度：offset={start:#x}, sid={sid:02X}")

        packet = data[start:packet_end]
        hlen = parse_pes_payload_offset(packet, sid) if sid == 0xBD or 0xE0 <= sid <= 0xEF else 6
        packets.append({"sid": sid, "start": start, "end": packet_end, "header_len": hlen})
        pos = packet_end
    return packets


def extract_original_audio(original: bytes, packets):
    parts = []
    bd_rows = []
    for p in packets:
        if p["sid"] != 0xBD:
            continue
        pkt = original[p["start"]:p["end"]]
        hlen = p["header_len"]
        payload = pkt[hlen:]
        if not payload.startswith(PREFIX):
            raise ValueError(f"BD PES缺少 FF A0 00 00 前缀：{p['start']:#x}")
        chunk = payload[len(PREFIX):]
        parts.append(chunk)
        bd_rows.append({
            "start": p["start"], "end": p["end"],
            "packet_size": p["end"] - p["start"],
            "header_len": hlen,
            "capacity": len(chunk),
            "pts": parse_pts(pkt[:hlen]),
        })
    if not bd_rows:
        raise ValueError("原始PSS没有找到BD音频PES")
    return b"".join(parts), bd_rows


def parse_ss2(joined: bytes):
    if len(joined) < 40:
        raise ValueError("拼接后的SS2流不足40字节")
    if joined[:4] != b"SShd" or joined[32:36] != b"SSbd":
        raise ValueError(f"不符合已验证的SShd/SSbd结构：{joined[:40].hex(' ')}")
    sample_rate = int.from_bytes(joined[12:16], "little")
    channels = int.from_bytes(joined[16:20], "little")
    interleave = int.from_bytes(joined[20:24], "little")
    declared = int.from_bytes(joined[36:40], "little")
    if not (8000 <= sample_rate <= 192000):
        raise ValueError(f"采样率异常：{sample_rate}")
    if channels != 2:
        raise ValueError(f"当前编码核心仅验证了双声道，原始声道数={channels}")
    if interleave != 512:
        raise ValueError(f"当前编码核心仅验证了512字节声道块，原始值={interleave}")
    if declared <= 0 or len(joined) != 40 + declared:
        raise ValueError(f"SSbd长度不匹配：声明={declared}, 实际拼接={len(joined)-40}")
    if declared % (channels * 2):
        raise ValueError("原始SSbd长度不是16-bit双声道采样帧的整数倍")
    return {
        "sample_rate": sample_rate,
        "channels": channels,
        "bits_per_sample": 16,
        "interleave": interleave,
        "declared_length": declared,
        "max_frames": declared // (channels * 2),
        "duration_seconds": declared / (channels * 2 * sample_rate),
        "header40": joined[:40],
        "audio_data": joined[40:],
    }


def find_ffmpeg(user_path=None):
    if user_path:
        p = Path(user_path)
        if p.is_file():
            return str(p)
        raise FileNotFoundError(f"指定的FFmpeg不存在：{p}")
    found = shutil.which("ffmpeg")
    if not found:
        raise FileNotFoundError("未找到ffmpeg，请使用 --ffmpeg 指定 ffmpeg.exe")
    return found


def decode_audio_to_pcm(audio_path: Path, ffmpeg: str, sample_rate: int, channels: int, temp_pcm: Path):
    cmd = [
        ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(audio_path),
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-ac", str(channels), "-ar", str(sample_rate),
        "-c:a", "pcm_s16le", "-f", "s16le", str(temp_pcm),
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise RuntimeError("FFmpeg解码失败：\n" + result.stderr[-5000:])
    if not temp_pcm.exists() or temp_pcm.stat().st_size == 0:
        raise RuntimeError("FFmpeg没有生成PCM数据")


def pcm_to_game_layout(pcm: bytes, interleave: int = 512):
    """交错PCM -> L块512字节 + R块512字节；保留末尾不足512字节的完整样本块。"""
    if len(pcm) % 4:
        raise ValueError("PCM长度不是双声道16-bit采样帧的整数倍")
    left = bytearray()
    right = bytearray()
    for i in range(0, len(pcm), 4):
        left.extend(pcm[i:i + 2])
        right.extend(pcm[i + 2:i + 4])
    out = bytearray()
    for off in range(0, len(left), interleave):
        l = left[off:off + interleave]
        r = right[off:off + interleave]
        if len(l) != len(r):
            raise ValueError("左右声道尾块长度不一致")
        out.extend(l)
        out.extend(r)
    return bytes(out)


def game_layout_to_pcm(raw: bytes, interleave: int = 512):
    out = bytearray()
    stride = interleave * 2
    pos = 0
    while pos < len(raw):
        remain = len(raw) - pos
        if remain % 2:
            raise ValueError("游戏音频尾块不是左右声道等长数据")
        half = min(interleave, remain // 2)
        left = raw[pos:pos + half]
        right = raw[pos + half:pos + half * 2]
        if len(left) != len(right) or len(left) % 2:
            raise ValueError("游戏音频声道块边界异常")
        for i in range(0, half, 2):
            out.extend(left[i:i + 2])
            out.extend(right[i:i + 2])
        pos += half * 2
    return bytes(out)


def make_padding_pes(total_size: int):
    """生成总长度精确等于total_size的MPEG Padding PES。"""
    if total_size < 6 or total_size - 6 > 0xFFFF:
        raise ValueError(f"无法用单个BE Padding PES填充{total_size}字节")
    return b"\x00\x00\x01\xBE" + (total_size - 6).to_bytes(2, "big") + (b"\xFF" * (total_size - 6))


def make_bd_pes(old_packet: bytes, header_len: int, chunk: bytes, stuffing: int = 0):
    header = bytearray(old_packet[:header_len])
    if stuffing:
        if stuffing < 0 or header_len < 9 or header[8] + stuffing > 255:
            raise ValueError("PES header stuffing长度非法")
        header[8] += stuffing
    payload = (b"\xFF" * stuffing) + PREFIX + chunk
    pes_len = (header_len - 6) + stuffing + len(PREFIX) + len(chunk)
    if not (0 <= pes_len <= 0xFFFF):
        raise ValueError("重建后的BD PES长度超出16-bit范围")
    header[4:6] = pes_len.to_bytes(2, "big")
    return bytes(header) + payload


def build_replacement(original: bytes, base: bytes, audio_input: Path, output: Path, ffmpeg_arg=None):
    if len(original) != len(base):
        raise ValueError("原始PSS与视频底板PSS长度不同，拒绝封装")
    orig_packets = scan_ps(original)
    base_packets = scan_ps(base)
    orig_joined, orig_bd = extract_original_audio(original, orig_packets)
    base_joined, base_bd = extract_original_audio(base, base_packets)
    orig_ss = parse_ss2(orig_joined)
    base_ss = parse_ss2(base_joined)

    # 结构模板必须一致：BD数量、每包可用音频容量、PTS均相同。
    if len(orig_bd) != len(base_bd):
        raise ValueError("原始PSS与视频底板的BD PES数量不同")
    for i, (a, b) in enumerate(zip(orig_bd, base_bd)):
        if a["capacity"] != b["capacity"]:
            raise ValueError(f"第{i+1}个BD PES容量与原始模板不同")
        if a["pts"] != b["pts"]:
            raise ValueError(f"第{i+1}个BD PES的PTS与原始模板不同")

    ffmpeg = find_ffmpeg(ffmpeg_arg)
    frame_bytes = orig_ss["channels"] * 2
    with tempfile.TemporaryDirectory(prefix="pss_audio_") as td:
        pcm_path = Path(td) / "decoded.s16le"
        decode_audio_to_pcm(audio_input, ffmpeg, orig_ss["sample_rate"], orig_ss["channels"], pcm_path)
        pcm = pcm_path.read_bytes()

    if len(pcm) % frame_bytes:
        raise ValueError("FFmpeg输出PCM未按完整采样帧对齐")
    input_frames_before_trim = len(pcm) // frame_bytes
    trimmed = input_frames_before_trim > orig_ss["max_frames"]
    if trimmed:
        pcm = pcm[:orig_ss["max_frames"] * frame_bytes]
    frames_before_block_align = len(pcm) // frame_bytes
    # SSbd 的 512-byte-per-channel 交错要求每声道块完整。
    # 16-bit PCM 下，一个完整交错块对应 512/2 = 256 个立体声采样帧。
    frames_per_interleave = orig_ss["interleave"] // 2
    aligned_frames = frames_before_block_align - (frames_before_block_align % frames_per_interleave)
    pcm = pcm[:aligned_frames * frame_bytes]
    frames = aligned_frames
    if frames == 0:
        raise ValueError("音频不足一个完整的512字节/声道交错块")

    game_audio = pcm_to_game_layout(pcm, orig_ss["interleave"])
    header40 = bytearray(orig_ss["header40"])
    header40[36:40] = len(game_audio).to_bytes(4, "little")
    new_joined = bytes(header40) + game_audio

    # 使用原始BD包容量作为分段模板；每包维持原位置和最大占位长度。
    # 音频数据耗尽后，后续BD包改为等长BE Padding PES，不保留无数据的音频PTS。
    output_data = bytearray(base)
    cursor = 0
    used_bd = 0
    padding_pes_count = 0
    padding_bytes = 0
    last_gap = 0

    for p in base_packets:
        if p["sid"] != 0xBD:
            continue
        old_packet = base[p["start"]:p["end"]]
        capacity = p["end"] - p["start"] - p["header_len"] - len(PREFIX)
        remaining = len(new_joined) - cursor

        if remaining <= 0:
            replacement = make_padding_pes(len(old_packet))
            padding_pes_count += 1
            padding_bytes += len(replacement)
        else:
            take = min(capacity, remaining)
            chunk = new_joined[cursor:cursor + take]
            cursor += take
            used_bd += 1
            # 1-5字节的小尾差用合法PES stuffing补齐；>=6字节用独立BE Padding PES。
            gap = len(old_packet) - (p["header_len"] + len(PREFIX) + len(chunk))
            if 0 < gap < 6:
                replacement = make_bd_pes(old_packet, p["header_len"], chunk, stuffing=gap)
            else:
                replacement = make_bd_pes(old_packet, p["header_len"], chunk)
                if gap >= 6:
                    replacement += make_padding_pes(gap)
                    padding_pes_count += 1
                    padding_bytes += gap
                    last_gap = gap

        if len(replacement) != len(old_packet):
            raise RuntimeError("替换包长度与原始占位长度不一致")
        output_data[p["start"]:p["end"]] = replacement

    if cursor != len(new_joined):
        raise ValueError(f"音频数据未能全部分配：剩余{len(new_joined)-cursor}字节")
    if len(output_data) != len(base):
        raise RuntimeError("输出PSS长度发生变化")

    # 重新扫描并提取，验证SSbd长度、音频内容、BD数量、PTS与包位置。
    final_bytes = bytes(output_data)
    final_packets = scan_ps(final_bytes)
    final_joined, final_bd = extract_original_audio(final_bytes, final_packets)
    final_ss = parse_ss2(final_joined)
    if final_ss["audio_data"] != game_audio:
        raise RuntimeError("回读SSbd音频数据与目标音频不一致")
    if game_layout_to_pcm(final_ss["audio_data"], orig_ss["interleave"]) != pcm:
        raise RuntimeError("游戏音频排列逆向还原PCM失败")
    if len(final_bd) != used_bd:
        raise RuntimeError(f"回封后BD PES数量异常：期望{used_bd}，实际{len(final_bd)}")
    # 已使用的音频PES的PTS必须与模板一致。
    for i in range(used_bd):
        if final_bd[i]["pts"] != base_bd[i]["pts"]:
            raise RuntimeError(f"回封后第{i+1}个音频PTS发生变化")

    base_pack_offsets = [p["start"] for p in base_packets if p["sid"] == 0xBA]
    final_pack_offsets = [p["start"] for p in final_packets if p["sid"] == 0xBA]
    if base_pack_offsets != final_pack_offsets:
        raise RuntimeError("回封后Pack Header位置发生变化")
    base_video_packets = [base[p["start"]:p["end"]] for p in base_packets if 0xE0 <= p["sid"] <= 0xEF]
    final_video_packets = [final_bytes[p["start"]:p["end"]] for p in final_packets if 0xE0 <= p["sid"] <= 0xEF]
    if base_video_packets != final_video_packets:
        raise RuntimeError("回封后视频PES数据发生变化")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(final_bytes)

    report = {
        "status": "OFFLINE_VALIDATED",
        "original_pss": "",
        "base_video_pss": "",
        "audio_input": str(audio_input),
        "output_pss": str(output),
        "ffmpeg": ffmpeg,
        "file_size": len(final_bytes),
        "file_size_matches_base": len(final_bytes) == len(base),
        "sample_rate": orig_ss["sample_rate"],
        "channels": orig_ss["channels"],
        "bits_per_sample": 16,
        "interleave_bytes_per_channel": orig_ss["interleave"],
        "original_audio_pcm_bytes": orig_ss["declared_length"],
        "original_audio_frames": orig_ss["max_frames"],
        "original_audio_duration_seconds": orig_ss["duration_seconds"],
        "input_pcm_frames_before_trim": input_frames_before_trim,
        "input_pcm_duration_before_trim_seconds": input_frames_before_trim / orig_ss["sample_rate"],
        "trimmed_to_original_audio_limit": trimmed,
        "decoded_frames_before_block_alignment": frames_before_block_align,
        "discarded_tail_frames_for_512byte_block_alignment": frames_before_block_align - frames,
        "output_pcm_frames": frames,
        "output_audio_duration_seconds": frames / orig_ss["sample_rate"],
        "output_game_audio_bytes": len(game_audio),
        "ssbd_length_updated": int.from_bytes(final_joined[36:40], "little"),
        "bd_pes_total_in_output": len(final_bd),
        "bd_pes_with_audio": used_bd,
        "pack_header_count": len(final_pack_offsets),
        "pack_header_positions_unchanged": base_pack_offsets == final_pack_offsets,
        "video_pes_count": len(final_video_packets),
        "video_pes_byte_identical_to_base": base_video_packets == final_video_packets,
        "bd_pes_replaced_by_padding": len(base_bd) - used_bd,
        "padding_pes_count": padding_pes_count,
        "padding_bytes_total": padding_bytes,
        "last_partial_slot_padding_bytes": last_gap,
        "audio_data_exact_match": final_ss["audio_data"] == game_audio,
        "pcm_roundtrip_exact_match": game_layout_to_pcm(final_ss["audio_data"], orig_ss["interleave"]) == pcm,
        "base_sha256": sha256(base),
        "output_sha256": sha256(final_bytes),
        "warning": "离线结构验证不等于PS2/PCSX2实际音频解码验证。",
    }
    report["original_pss"] = "(see command line)"
    report["base_video_pss"] = "(see command line)"
    report_path = output.with_suffix(output.suffix + ".report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main():
    ap = argparse.ArgumentParser(description="PSS音频编码与BD PES回封核心")
    ap.add_argument("--original", required=True, type=Path, help="原始PSS，用于读取原始音频参数和时长上限")
    ap.add_argument("--base", required=True, type=Path, help="已完成视频回封的PSS，作为输出底板")
    ap.add_argument("--audio", required=True, type=Path, help="新音频文件：MP3/WAV/AAC/FLAC/MP4等")
    ap.add_argument("--output", required=True, type=Path, help="输出PSS路径，不覆盖输入")
    ap.add_argument("--ffmpeg", default=None, help="ffmpeg.exe完整路径；省略则从PATH查找")
    args = ap.parse_args()
    for p in (args.original, args.base, args.audio):
        if not p.is_file():
            raise FileNotFoundError(p)
    if args.output.resolve() in {args.original.resolve(), args.base.resolve(), args.audio.resolve()}:
        raise ValueError("输出路径不能覆盖任何输入文件")

    original = args.original.read_bytes()
    base = args.base.read_bytes()
    # 对音频模板及视频底板执行独立解析。
    report = build_replacement(original, base, args.audio, args.output, args.ffmpeg)
    report["original_pss"] = str(args.original)
    report["base_video_pss"] = str(args.base)
    report_path = args.output.with_suffix(args.output.suffix + ".report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\n[FAILED] {exc}")
        raise
