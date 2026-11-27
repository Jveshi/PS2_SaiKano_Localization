# -*- coding: utf-8 -*-
"""PSS 视频 + 音频单文件联合回封工具（MP4 / MPG / M2V）

MP4：按对应原始PSS读取到的码率进行MPEG-2 CBR重编码，并以原始视频ES大小为容量上限。
MPG / M2V：预检Main@Main、帧率、分辨率、扫描方式、视频ES容量及PSS槽位布局；
通过时直接使用原始MPEG-2 ES，不重新编码；未通过时经用户确认后按原始PSS码率CBR重编码。

依赖同目录：PSS视频回封工具_V1.py、PSS音频编码核心_V1.py，以及FFmpeg / FFprobe。
容量比较只计算视频ES，不计音轨或PSS封装开销。
当前封装范围：经验证的0x4000-byte Pack + 4-byte B9结束码、MPEG-2 E0视频PES、
BD/SSbd私有音频、双声道16-bit PCM、512-byte/channel interleave。
不满足结构时会停止，不会猜测封装。
"""
from __future__ import annotations
import argparse, hashlib, importlib.util, json, shutil, subprocess, sys, tempfile, traceback
from fractions import Fraction
from pathlib import Path

# 分辨率、帧率、码率均从每个目标原始PSS独立读取，不再写死C1_1参数。
VIDEO_BITRATE = None
DEFAULT_MIN_BITRATE_KBPS = 250
DEFAULT_MAX_ENCODE_ATTEMPTS = 8
GOP = 15
B_FRAMES = 2
MUX_PACKET_SIZE = 4078
PACK_SIZE = 0x4000
END_CODE = b"\x00\x00\x01\xB9"
MASK33 = (1 << 33) - 1

HERE = Path(__file__).resolve().parent
FFMPEG_CANDIDATES = [
    HERE / "ffmpeg-n9.0-latest-win64-gpl-9.0" / "bin" / "ffmpeg.exe",
    Path(r"S:\SaiKano\拆包工作\！脚本结果\chatGPT的工作\指令集\ffmpeg-n9.0-latest-win64-gpl-9.0\bin\ffmpeg.exe"),
]

def load_module(path: Path, name: str):
    if not path.is_file():
        raise FileNotFoundError(f"缺少核心脚本：{path}")
    spec = importlib.util.spec_from_file_location(name, path)
    if not spec or not spec.loader:
        raise RuntimeError(f"无法加载核心脚本：{path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

def find_tool(name: str) -> Path:
    for p in FFMPEG_CANDIDATES:
        candidate = p if name == "ffmpeg" else p.with_name("ffprobe.exe")
        if candidate.is_file():
            return candidate
    found = shutil.which(name)
    if found:
        return Path(found)
    raise FileNotFoundError(f"找不到 {name}。请将 FFmpeg/FFprobe 放入脚本指定目录或加入 PATH。")

def run(cmd):
    p = subprocess.run([str(x) for x in cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode:
        raise RuntimeError("外部程序执行失败：\n" + p.stderr[-8000:])
    return p

def probe(ffprobe: Path, path: Path):
    return json.loads(run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", path]).stdout)

def sha256(data: bytes):
    return hashlib.sha256(data).hexdigest()

def decode_ts(b: bytes) -> int:
    if len(b) != 5:
        raise ValueError("PTS/DTS字段长度不是5字节")
    if not (b[0] & 1 and b[2] & 1 and b[4] & 1):
        raise ValueError("PTS/DTS marker bit 异常")
    return (((b[0] >> 1) & 7) << 30) | (b[1] << 22) | (((b[2] >> 1) & 0x7F) << 15) | (b[3] << 7) | ((b[4] >> 1) & 0x7F)

def pes_timestamps(packet: bytes):
    """读取 MPEG-1 或 MPEG-2 PES 头中的 PTS/DTS。"""
    if len(packet) < 7 or packet[:3] != b"\x00\x00\x01":
        raise ValueError("视频 PES 起始结构异常")

    if len(packet) >= 9 and (packet[6] & 0xC0) == 0x80:
        flags = (packet[7] >> 6) & 3
        hlen = packet[8]
        if 9 + hlen > len(packet):
            raise ValueError("MPEG-2 PES header_data_length 越界")
        if flags == 2:
            if hlen < 5: raise ValueError("PTS字段不完整")
            return decode_ts(packet[9:14]), None
        if flags == 3:
            if hlen < 10: raise ValueError("PTS/DTS字段不完整")
            return decode_ts(packet[9:14]), decode_ts(packet[14:19])
        if flags == 0:
            return None, None
        raise ValueError(f"不支持的 MPEG-2 PTS_DTS_flags：{flags}")

    q = 6
    while q < len(packet) and packet[q] == 0xFF:
        q += 1
    if q < len(packet) and (packet[q] & 0xC0) == 0x40:
        q += 2
    if q >= len(packet):
        raise ValueError("MPEG-1 PES 头不完整")
    marker = packet[q] & 0xF0
    if marker == 0x30:
        if q + 10 > len(packet): raise ValueError("MPEG-1 PTS/DTS字段不完整")
        return decode_ts(packet[q:q+5]), decode_ts(packet[q+5:q+10])
    if marker == 0x20:
        if q + 5 > len(packet): raise ValueError("MPEG-1 PTS字段不完整")
        return decode_ts(packet[q:q+5]), None
    if packet[q] == 0x0F:
        return None, None
    raise ValueError(f"无法识别 MPEG-1 PES 时间戳标志：0x{packet[q]:02X}")

def first_mux_video_timestamps(data: bytes):
    """顺序解析 MPEG-PS，不在 PES payload 内盲搜起始码。"""
    pos = 0
    while pos + 6 <= len(data):
        i = data.find(b"\x00\x00\x01", pos)
        if i < 0 or i + 4 > len(data): break
        sid = data[i+3]
        if sid == 0xBA:
            if i + 14 > len(data): raise ValueError("中间流 Pack Header 截断")
            marker = data[i+4]
            if marker & 0xC0 == 0x40: end = i + 14 + (data[i+13] & 7)
            elif marker & 0xF0 == 0x20: end = i + 12
            else: raise ValueError("中间流 Pack Header 格式不支持")
            pos = end
            continue
        if sid == 0xB9:
            pos = i + 4
            continue
        if i + 6 > len(data): break
        plen = int.from_bytes(data[i+4:i+6], "big")
        if plen == 0:
            raise ValueError("中间流出现长度为0的PES，当前自动对齐器不支持")
        end = i + 6 + plen
        if end > len(data): raise ValueError("中间流PES越界")
        if sid == 0xE0:
            return pes_timestamps(data[i:end])
        pos = end
    raise ValueError("中间 MPEG-PS 中没有找到 E0 视频 PES")

def original_first_video_timestamps(packs):
    for _, items in packs:
        for item in items:
            if item["sid"] == 0xE0:
                return pes_timestamps(item["raw"])
    raise ValueError("原始 PSS 中没有 E0 视频 PES")

def signed_mod_delta(new: int, old: int) -> int:
    d = (new - old) & MASK33
    if d >= (1 << 32):
        d -= (1 << 33)
    return d

TIMESTAMP_SHIFT_TOLERANCE_TICKS = 90

def calculate_timestamp_shift(original_ts, mux_ts,
                               tolerance_ticks=TIMESTAMP_SHIFT_TOLERANCE_TICKS):
    """计算统一PTS/DTS偏移；以PTS为锚，不分别改动两类时间戳。"""
    op, od = original_ts
    mp, md = mux_ts
    pairs = []
    if op is not None and mp is not None:
        pairs.append(("PTS", signed_mod_delta(mp, op)))
    if od is not None and md is not None:
        pairs.append(("DTS", signed_mod_delta(md, od)))
    if not pairs:
        raise ValueError("原始视频与新视频均未提供可用于自动对齐的PTS/DTS")

    values = dict(pairs)
    if "PTS" in values:
        shift = values["PTS"]
        anchor = "PTS"
    else:
        shift = values["DTS"]
        anchor = "DTS"

    differences = {name: value - shift for name, value in pairs}
    max_difference = max(abs(v) for v in differences.values())
    detail = {
        "method": "PTS_ANCHOR_SHARED_SHIFT" if anchor == "PTS" else "DTS_ANCHOR_SHARED_SHIFT",
        "original_pts": op,
        "original_dts": od,
        "mux_pts": mp,
        "mux_dts": md,
        "pts_offset_90khz": values.get("PTS"),
        "dts_offset_90khz": values.get("DTS"),
        "offset_difference_90khz": differences,
        "max_offset_difference_ticks": max_difference,
        "tolerance_ticks": tolerance_ticks,
        "tolerance_ms": tolerance_ticks / 90.0,
        "selected_anchor": anchor,
        "selected_shared_shift_90khz": shift,
        "within_tolerance": max_difference <= tolerance_ticks,
    }
    if max_difference > tolerance_ticks:
        raise ValueError(
            "PTS/DTS推算的偏移差超过容许范围："
            f"{pairs}；最大差值={max_difference} ticks，"
            f"容许={tolerance_ticks} ticks。停止自动回封。"
        )
    if shift < 0:
        raise ValueError(f"自动推算的统一时间戳偏移为负数({shift})，当前路线不安全，停止。")
    return shift, detail
def choose_skip_slots_by_capacity(packs, old_count, new_packets):
    """按原始 Pack 容量规划 E0 跳槽；优化版，保持旧版 V2 的选择规则。

    优化点：
    1. 新视频 PES 长度只计算一次前缀和；
    2. 每个 Pack 的槽位只排序一次，并预先计算各跳槽数对应的容量；
    3. 状态只保存整数，不再为每次转移复制完整 selected 集合；
    4. 采用分块检查点回溯，避免保存“Pack数 × 状态数”规模的全部路径。

    状态转移顺序仍与旧版 V2 一致：按已有状态顺序遍历，每个 Pack 内 k 从小到大，
    同一新状态只保留第一次到达的路径。因此在相同输入下，跳槽选择与旧版算法一致。
    """
    import time

    started = time.perf_counter()
    slots_by_pack = []
    actual_old = 0

    for pack_index, (_, items) in enumerate(packs):
        slots = [
            (item_index, len(item["raw"]))
            for item_index, item in enumerate(items)
            if item["sid"] == 0xE0
        ]

        if slots:
            slots_by_pack.append((pack_index, slots))
            actual_old += len(slots)

    if actual_old != old_count:
        raise ValueError(
            f"视频槽位统计不一致：{old_count}/{actual_old}"
        )

    diff = old_count - len(new_packets)

    if diff < 0:
        raise ValueError(
            f"新视频PES数量({len(new_packets)})超过原始槽位({old_count})"
        )

    if diff == 0:
        packet_index = 0
        for pack_index, slots in slots_by_pack:
            old_capacity = sum(length for _, length in slots)
            new_size = sum(
                len(new_packets[packet_index + i]["raw"])
                for i in range(len(slots))
            )
            if new_size > old_capacity:
                raise ValueError(
                    f"容量规划失败：Pack {pack_index} 新PES总长 {new_size} > 原始E0槽容量 {old_capacity}"
                )
            packet_index += len(slots)
        return set()

    # 新 PES 字节长度前缀和：
    # 任意连续区间的总字节数可以在 O(1) 时间内查询。
    packet_prefix = [0]

    for packet in new_packets:
        packet_prefix.append(
            packet_prefix[-1] + len(packet["raw"])
        )

    # 预处理每个含 E0 的 Pack。
    # 无 E0 的 Pack 不影响状态，可以安全跳过。
    prepared = []

    for pack_index, slots in slots_by_pack:
        ordered_slots = sorted(
            slots,
            key=lambda x: (x[1], -x[0])
        )

        lengths = [
            length for _, length in ordered_slots
        ]

        total_capacity = sum(lengths)

        smallest_prefix = [0]

        for length in lengths:
            smallest_prefix.append(
                smallest_prefix[-1] + length
            )

        max_skip = min(len(slots), diff)

        capacities = [
            total_capacity - smallest_prefix[k]
            for k in range(max_skip + 1)
        ]

        prepared.append({
            "pack_index": pack_index,
            "slots": slots,
            "ordered_slots": ordered_slots,
            "capacities": capacities,
            "count": len(slots),
        })

    # suffix_slots[j]：
    # 从第 j 个有效 Pack 起，剩余可跳过的 E0 槽位总数。
    suffix_slots = [0] * (len(prepared) + 1)

    for j in range(len(prepared) - 1, -1, -1):
        suffix_slots[j] = (
            suffix_slots[j + 1] + prepared[j]["count"]
        )

    # 每个有效 Pack 之前已经出现的旧 E0 槽位数。
    old_seen_before = []
    old_seen = 0

    for info in prepared:
        old_seen_before.append(old_seen)
        old_seen += info["count"]

    def advance_states(states, j, need_predecessors=False):
        """处理一个 Pack；返回有序状态列表及可选的本层前驱映射。"""

        info = prepared[j]
        n = info["count"]
        old_before = old_seen_before[j]
        remaining_after = suffix_slots[j + 1]
        capacities = info["capacities"]

        next_states = []

        predecessors = (
            {} if need_predecessors else None
        )

        for skipped_so_far in states:
            start = old_before - skipped_so_far

            max_k = min(
                n,
                diff - skipped_so_far
            )

            for k in range(max_k + 1):
                new_skipped = skipped_so_far + k

                # 剩余 Pack 即使全部跳过也无法达到 diff，
                # 则此状态无须继续。
                if new_skipped + remaining_after < diff:
                    continue

                end = old_before + n - new_skipped

                if end > len(new_packets):
                    continue

                needed = (
                    packet_prefix[end]
                    - packet_prefix[start]
                )

                if needed > capacities[k]:
                    continue

                # 与旧版 dict 的“首次到达即保留”规则一致。
                if predecessors is not None:
                    if new_skipped not in predecessors:
                        predecessors[new_skipped] = skipped_so_far
                        next_states.append(new_skipped)

                else:
                    # 前向阶段只需判重，但必须保留原有插入顺序。
                    if new_skipped not in seen_next:
                        seen_next.add(new_skipped)
                        next_states.append(new_skipped)

        return next_states, predecessors

    # 前向阶段只保留有序可达状态。
    # 每隔一定数量的 Pack 保存一次检查点。
    checkpoint_interval = 256

    checkpoints = {
        0: [0]
    }

    states = [0]
    seen_next = set()

    for j in range(len(prepared)):
        seen_next.clear()

        states, _ = advance_states(
            states,
            j,
            need_predecessors=False
        )

        if not states:
            pack_index = prepared[j]["pack_index"]

            raise ValueError(
                f"容量规划失败：处理到 Pack {pack_index} 时无可行分配"
            )

        layer = j + 1

        if (
            layer % checkpoint_interval == 0
            or layer == len(prepared)
        ):
            checkpoints[layer] = states.copy()

    if diff not in states:
        raise ValueError(
            "无法在原始 Pack 容量内分配全部新视频PES"
        )

    # 从末端按块回溯。
    # 每块重新计算一次前驱，避免保存所有中间路径。
    selected = set()
    current_skipped = diff
    block_end = len(prepared)

    while block_end > 0:
        block_start = (
            (block_end - 1) // checkpoint_interval
        ) * checkpoint_interval

        block_states = checkpoints.get(block_start)

        if block_states is None:
            raise RuntimeError(
                f"容量规划内部错误：缺少第{block_start}层检查点"
            )

        local_predecessors = []
        replay_states = block_states

        # 从检查点重新计算当前区块。
        for j in range(block_start, block_end):
            replay_states, pred = advance_states(
                replay_states,
                j,
                need_predecessors=True
            )

            if not replay_states:
                raise RuntimeError(
                    f"容量规划回溯重算失败：第{j}层无可行状态"
                )

            local_predecessors.append(pred)

        if current_skipped not in replay_states:
            raise RuntimeError(
                "容量规划回溯状态与前向结果不一致"
            )

        # 反向恢复当前区块中的跳槽选择。
        for local_index in range(
            len(local_predecessors) - 1,
            -1,
            -1
        ):
            j = block_start + local_index
            info = prepared[j]
            pred = local_predecessors[local_index]

            if current_skipped not in pred:
                raise RuntimeError(
                    f"容量规划回溯失败："
                    f"Pack {info['pack_index']} 缺少前驱状态"
                )

            previous_skipped = pred[current_skipped]

            skipped_here = (
                current_skipped - previous_skipped
            )

            if skipped_here:
                for item_index, _ in (
                    info["ordered_slots"][:skipped_here]
                ):
                    selected.add(
                        (info["pack_index"], item_index)
                    )

            current_skipped = previous_skipped

        block_end = block_start

    if current_skipped != 0:
        raise RuntimeError(
            "容量规划回溯未回到初始状态"
        )

    if len(selected) != diff:
        raise RuntimeError(
            f"容量规划回溯跳槽数异常：{len(selected)}/{diff}"
        )

    elapsed = time.perf_counter() - started

    print(
        f"容量规划完成：Pack={len(prepared)}（含E0），"
        f"旧槽={old_count}，"
        f"新PES={len(new_packets)}，"
        f"跳槽={len(selected)}，"
        f"检查点间隔={checkpoint_interval}，"
        f"耗时={elapsed:.2f}s",
        flush=True,
    )

    return selected


def parse_bitrate_kbps(value: str) -> float:
    text = str(value).strip().lower()
    if text.endswith("k"):
        return float(text[:-1])
    if text.endswith("m"):
        return float(text[:-1]) * 1000.0
    return float(text) / 1000.0 if float(text) > 100000 else float(text)

def format_bitrate(kbps: float) -> str:
    return f"{max(1, int(round(kbps)))}k"

def encode_m2v(ffmpeg: Path, ffprobe: Path, video_path: Path, out_path: Path,
               bitrate: str, fps: str, expected_frames: int, width: int, height: int,
               scan_mode: str):
    if scan_mode not in {"progressive", "tff", "bff"}:
        raise ValueError(f"无效的编码扫描方式：{scan_mode}")
    scan_flags = {
        "progressive": ["-flags:v", "-ilme-ildct"],
        "tff": ["-flags:v", "+ilme+ildct", "-top:v", "1"],
        "bff": ["-flags:v", "+ilme+ildct", "-top:v", "0"],
    }[scan_mode]
    encode_cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", video_path,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", f"fps={fps}:start_time=0",
        "-fps_mode", "cfr", "-frames:v", str(expected_frames), "-c:v", "mpeg2video",
        *scan_flags, "-pix_fmt", "yuv420p", "-b:v", bitrate, "-minrate", bitrate,
        "-maxrate", bitrate, "-bufsize", "2M", "-g", str(GOP), "-bf", str(B_FRAMES),
        "-r", fps, "-f", "mpeg2video", out_path]
    run(encode_cmd)
    m2v_probe = probe(ffprobe, out_path)
    streams = [x for x in m2v_probe.get("streams", []) if x.get("codec_type") == "video"]
    if len(streams) != 1 or streams[0].get("codec_name") != "mpeg2video":
        raise ValueError("M2V编码结果不是单一MPEG-2视频流")
    if streams[0].get("profile") != "Main" or streams[0].get("level") != 8:
        raise ValueError(
            f"M2V编码结果不是MPEG-2 Main@Main：profile={streams[0].get('profile')}，"
            f"level={streams[0].get('level')}"
        )
    actual_field_order = str(streams[0].get("field_order") or "unknown").lower()
    if scan_mode == "progressive" and actual_field_order != "progressive":
        raise ValueError(f"逐行编码结果场序标记异常：{actual_field_order}")
    if scan_mode == "tff" and actual_field_order not in {"tt", "tb"}:
        raise ValueError(f"TFF编码结果场序标记异常：{actual_field_order}")
    if scan_mode == "bff" and actual_field_order not in {"bb", "bt"}:
        raise ValueError(f"BFF编码结果场序标记异常：{actual_field_order}")
    count = int(json.loads(run([ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames", "-of", "json", out_path]).stdout)["streams"][0]["nb_read_frames"])
    if count != expected_frames:
        raise ValueError(f"M2V帧数不符：期望{expected_frames}，实际{count}")
    if (streams[0].get("width"), streams[0].get("height")) != (width, height):
        raise ValueError("M2V分辨率与目标不符")
    return out_path.read_bytes(), count

def find_best_slot_fit(ffmpeg: Path, video_core, packs, m2v_path: Path, video_es: bytes,
                       video_slot_candidates, orig_ts, fps: str, timestamp_shift_override,
                       mux_packet_size_override: int | None = None):
    """兼容性回退：严格复刻旧版成功路线。

    1) 使用 V1 核心 mux_video_es，默认沿用 4078；直接MPEG-2路线可传入独立 packetsize；
    2) parse_muxed_video 直接解析原始视频 PES，不对 PES payload 二次切分；
    3) 只在原始 E0 槽位内做按 Pack 容量的跳槽规划；
    4) 原始 BE Padding、BD 音频及其他对象均不改动。
    """
    if len(video_slot_candidates) == 0:
        raise ValueError("原始 PSS 没有可用 E0 视频槽位")

    notes = []
    original_mux_packet_size = getattr(video_core, "PACKETS_PER_MPEG_MUX", MUX_PACKET_SIZE)
    mux_packet_size = int(mux_packet_size_override or original_mux_packet_size)
    with tempfile.TemporaryDirectory(prefix=f"pss_mux_{mux_packet_size}_") as td:
        mux_path = Path(td) / "video_mux.mpg"
        video_core.PACKETS_PER_MPEG_MUX = mux_packet_size
        try:
            video_core.mux_video_es(m2v_path, ffmpeg, mux_path, fps=fps)
        finally:
            video_core.PACKETS_PER_MPEG_MUX = original_mux_packet_size
        mux_data = mux_path.read_bytes()
        mux_ts = first_mux_video_timestamps(mux_data)

        if timestamp_shift_override is None:
            shift, shift_detail = calculate_timestamp_shift(orig_ts, mux_ts)
        else:
            shift = timestamp_shift_override
            shift_detail = {"method": "MANUAL_OVERRIDE", "manual_override": shift}

        source_packets = video_core.parse_muxed_video(mux_data, video_es, shift)
        skip = choose_skip_slots_by_capacity(
            packs,
            len(video_slot_candidates),
            source_packets,
        )
        used_slots = len(video_slot_candidates) - len(skip)
        note = {
            "mux_packet_size": mux_packet_size,
            "mux_method": f"FFMPEG_MPEG_PS_PACKETSIZE_{mux_packet_size}",
            "mux_first_pts_dts": mux_ts,
            "timestamp_shift_detail": shift_detail,
            "source_video_pes": len(source_packets),
            "fit": True,
            "fitted_video_pes": len(source_packets),
            "used_original_slots": used_slots,
            "unused_candidate_slots": len(skip),
            "timestamped_source_pes": sum(1 for p in source_packets if p.get("pts") is not None),
            "pes_resplit": False,
            "padding_slots_reused_as_video": 0,
        }
        notes.append(note)
        return {
            "rank": (used_slots, len(source_packets), -mux_packet_size),
            "fitted": source_packets,
            "skipped": skip,
            "shift": shift,
            "shift_detail": shift_detail,
            "mux_ts": mux_ts,
            "mux_packet_size": mux_packet_size,
            "source_packets": len(source_packets),
            "used_slots": used_slots,
            "notes": notes,
        }, notes

class OriginalBitrateUnavailable(RuntimeError):
    pass


def read_bits(data: bytes, bit_pos: int, count: int):
    """从 MPEG-2 bitstream 中读取 count 位，返回 (value, new_bit_pos)。"""
    if count < 0 or bit_pos < 0 or bit_pos + count > len(data) * 8:
        raise ValueError("MPEG-2 位字段越界")
    value = 0
    for i in range(count):
        p = bit_pos + i
        value = (value << 1) | ((data[p >> 3] >> (7 - (p & 7))) & 1)
    return value, bit_pos + count


MPEG2_FRAME_RATES = {
    1: Fraction(24000, 1001),
    2: Fraction(24, 1),
    3: Fraction(25, 1),
    4: Fraction(30000, 1001),
    5: Fraction(30, 1),
    6: Fraction(50, 1),
    7: Fraction(60000, 1001),
    8: Fraction(60, 1),
}


def parse_mpeg2_sequence_info(es: bytes):
    """读取 MPEG-2 Sequence Header / Sequence Extension 的关键字段。"""
    pos = es.find(b"\x00\x00\x01\xB3")
    if pos < 0:
        raise ValueError("视频 ES 中找不到 MPEG-2 Sequence Header (B3)")
    bit = (pos + 4) * 8
    width, bit = read_bits(es, bit, 12)
    height, bit = read_bits(es, bit, 12)
    aspect, bit = read_bits(es, bit, 4)
    frame_code, bit = read_bits(es, bit, 4)
    bit_rate_value, bit = read_bits(es, bit, 18)
    marker, bit = read_bits(es, bit, 1)
    vbv, bit = read_bits(es, bit, 10)
    constrained, bit = read_bits(es, bit, 1)
    load_intra, bit = read_bits(es, bit, 1)

    # Sequence Extension (B5, extension_start_code_identifier=1)
    profile_level = None
    progressive_sequence = None
    bit_rate_extension = 0
    ext_pos = es.find(b"\x00\x00\x01\xB5", pos + 4)
    while ext_pos >= 0:
        ext_bit = (ext_pos + 4) * 8
        ext_id, q = read_bits(es, ext_bit, 4)
        if ext_id == 1:
            profile_level, q = read_bits(es, q, 8)
            progressive_sequence, q = read_bits(es, q, 1)
            _chroma, q = read_bits(es, q, 2)
            _h_ext, q = read_bits(es, q, 2)
            _v_ext, q = read_bits(es, q, 2)
            bit_rate_extension, q = read_bits(es, q, 12)
            break
        ext_pos = es.find(b"\x00\x00\x01\xB5", ext_pos + 4)

    frame_rate = MPEG2_FRAME_RATES.get(frame_code)
    # Sequence Extension 的帧率扩展字段位于 bit_rate_extension 之后。
    if frame_rate is not None:
        ext_pos = es.find(b"\x00\x00\x01\xB5", pos + 4)
        while ext_pos >= 0:
            ext_bit = (ext_pos + 4) * 8
            ext_id, q = read_bits(es, ext_bit, 4)
            if ext_id == 1:
                q += 8 + 1 + 2 + 2 + 2 + 12 + 1 + 8 + 1
                fr_n, q = read_bits(es, q, 2)
                fr_d, q = read_bits(es, q, 5)
                frame_rate *= Fraction(fr_n + 1, fr_d + 1)
                break
            ext_pos = es.find(b"\x00\x00\x01\xB5", ext_pos + 4)

    combined_rate = (bit_rate_extension << 18) | bit_rate_value
    vbr_marker = combined_rate == ((1 << 30) - 1)
    declared_bps = None if vbr_marker or combined_rate <= 0 else combined_rate * 400

    profile_name = None
    level_code = None
    if profile_level is not None:
        profile_id = (profile_level >> 5) & 0x07
        profile_name = {
            1: "High", 2: "Main", 3: "SNR Scalable",
            4: "Spatial Scalable", 5: "High",
        }.get(profile_id, f"Unknown({profile_id})")
        level_code = (profile_level >> 1) & 0x0F

    return {
        "width": width,
        "height": height,
        "aspect_ratio_code": aspect,
        "frame_rate_code": frame_code,
        "frame_rate": str(frame_rate) if frame_rate else None,
        "bit_rate_value": bit_rate_value,
        "bit_rate_extension": bit_rate_extension,
        "declared_bitrate_bps": declared_bps,
        "declared_bitrate_kbps": declared_bps / 1000.0 if declared_bps else None,
        "vbr_marker": vbr_marker,
        "mpeg2_rate_field_status": "VBR_OR_UNSPECIFIED" if vbr_marker else ("FIXED_DECLARED_VALUE" if declared_bps else "INVALID_OR_MISSING"),
        "profile_and_level_indication": profile_level,
        "profile_from_sequence_extension": profile_name,
        "level_code_from_sequence_extension": level_code,
        "progressive_sequence": bool(progressive_sequence) if progressive_sequence is not None else None,
        "sequence_marker_bit_valid": marker == 1,
        "vbv_buffer_size_value": vbv,
        "constrained_parameters_flag": constrained,
        "load_intra_quantiser_matrix": load_intra,
    }


def get_video_stream(probe_data: dict, label: str):
    streams = [s for s in probe_data.get("streams", []) if s.get("codec_type") == "video"]
    if len(streams) != 1:
        raise ValueError(f"{label}必须且仅有一条视频流，实际{len(streams)}条")
    return streams[0]


def count_video_frames(ffprobe: Path, path: Path):
    data = json.loads(run([
        ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
        "-show_entries", "stream=nb_read_frames", "-of", "json", path
    ]).stdout)
    streams = data.get("streams", [])
    if not streams or not streams[0].get("nb_read_frames"):
        raise ValueError(f"无法准确统计视频帧数：{path}")
    return int(streams[0]["nb_read_frames"])


def rates_equivalent(a, b, relative_tolerance=0.0011):
    """比较名义帧率；容纳 30000/1001 与 30 这类常见表示差异。"""
    if a is None or b is None:
        return False
    try:
        fa, fb = Fraction(a), Fraction(b)
    except Exception:
        return False
    if fa <= 0 or fb <= 0:
        return False
    return abs(float(fa - fb)) / float(fb) <= relative_tolerance


def resolve_scan_mode(requested, original_sequence, original_stream):
    """auto 模式优先按原始 MPEG-2 sequence 标志，其次按 ffprobe 场序推断。"""
    if requested != "auto":
        return requested
    progressive = original_sequence.get("progressive_sequence")
    if progressive is True:
        return "progressive"
    field_order = str(original_stream.get("field_order") or "unknown").lower()
    if field_order in {"tt", "tb"}:
        return "tff"
    if field_order in {"bb", "bt"}:
        return "bff"
    if progressive is False:
        # 隔行 sequence 但场序未知时，采用 PS2 常见的上场优先编码标记。
        return "tff"
    return "progressive"


def parse_rate(value, fallback=None):
    try:
        rate = Fraction(str(value))
        return rate if rate > 0 else fallback
    except Exception:
        return fallback


def extract_pes_video_payload(packet: bytes) -> bytes:
    """剥离单个 E0 PES 的 MPEG-1 / MPEG-2 PES 头，返回视频 ES payload。"""
    if len(packet) < 7 or packet[:4] != b"\x00\x00\x01\xE0":
        raise ValueError("原始 E0 PES 结构异常")
    q = 6
    while q < len(packet) and packet[q] == 0xFF:
        q += 1
    if q < len(packet) and (packet[q] & 0xC0) == 0x40:
        q += 2
    if q >= len(packet):
        raise ValueError("原始视频 PES 头不完整")
    if (packet[q] & 0xC0) == 0x80:
        if q + 3 > len(packet):
            raise ValueError("MPEG-2 PES 头不完整")
        header_data_length = packet[q + 2]
        payload_pos = q + 3 + header_data_length
    else:
        marker = packet[q] & 0xF0
        if marker == 0x30:
            payload_pos = q + 10
        elif marker == 0x20:
            payload_pos = q + 5
        elif packet[q] == 0x0F:
            payload_pos = q + 1
        else:
            raise ValueError(f"无法识别原始 MPEG-1 PES 头：0x{packet[q]:02X}")
    if payload_pos > len(packet):
        raise ValueError("视频 PES 头长度越界")
    return packet[payload_pos:]


def extract_original_video_es(packs):
    es = bytearray()
    for _pack_header, items in packs:
        for item in items:
            if item["sid"] == 0xE0:
                es.extend(extract_pes_video_payload(item["raw"]))
    return bytes(es)


def extract_input_video_es(ffmpeg: Path, video_path: Path, suffix: str, temp_dir: Path):
    """M2V 直接读取；MPG 仅做视频流 copy-remux，不进行解码或重新编码。"""
    if suffix == ".m2v":
        return video_path.read_bytes(), video_path
    extracted = temp_dir / (video_path.stem + "_extracted.m2v")
    run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", video_path, "-map", "0:v:0", "-c:v", "copy", "-an", "-sn", "-dn",
        "-f", "mpeg2video", extracted
    ])
    return extracted.read_bytes(), extracted


def select_original_cbr_target(original_stream: dict, sequence_info: dict,
                               original_es: bytes, original_duration: float):
    """按声明码率 -> 最大码率 -> 视频 ES 实际平均码率选择 CBR 目标。"""
    candidates = []
    declared = sequence_info.get("declared_bitrate_kbps")
    if declared and declared > 0:
        candidates.append(("MPEG2_SEQUENCE_BIT_RATE", float(declared)))
    elif not sequence_info.get("vbr_marker"):
        stream_rate = original_stream.get("bit_rate")
        try:
            stream_rate = float(stream_rate) / 1000.0
        except (TypeError, ValueError):
            stream_rate = None
        if stream_rate and stream_rate > 0:
            candidates.append(("FFPROBE_STREAM_BIT_RATE", stream_rate))

    max_rates = []
    for side in original_stream.get("side_data_list", []):
        value = side.get("max_bitrate")
        try:
            value = float(value) / 1000.0
        except (TypeError, ValueError):
            continue
        if value > 0:
            max_rates.append(value)
    if max_rates:
        candidates.append(("MAXIMUM_BIT_RATE", max(max_rates)))

    if original_duration > 0 and original_es:
        average = len(original_es) * 8.0 / original_duration / 1000.0
        if average > 0:
            candidates.append(("ACTUAL_VIDEO_ES_AVERAGE_BIT_RATE", average))

    if not candidates:
        raise OriginalBitrateUnavailable(
            "原始 MPEG-2 视频无法取得有效 Bit rate、Maximum bit rate 或视频 ES 实际平均码率"
        )
    # 优先级顺序已在 candidates 中固定；不取最大值，避免把备用字段误当首选。
    return candidates[0], candidates


def write_skip_report(output: Path, original_path: Path, video_path: Path,
                      reason: str, details: dict):
    report = {
        "status": "SKIPPED_NO_REPLACEMENT",
        "original_pss": str(original_path),
        "input_video": str(video_path),
        "reason": reason,
        "details": details,
        "note": "本视频未执行替换，原始 PSS 未被修改。",
    }
    report_path = output.with_suffix(output.suffix + ".skipped.report.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[跳过] {reason}\n跳过报告：{report_path}")
    return report_path


def choose_audio(audio_mode: str, video_path: Path, audio_path: Path | None):
    if audio_mode == "keep": return None
    if audio_mode == "embedded": return video_path
    if audio_mode == "external":
        if not audio_path or not audio_path.is_file():
            raise FileNotFoundError("音频模式为external，但没有提供有效音频文件")
        return audio_path
    raise ValueError("未知音频模式")

def main():
    ap = argparse.ArgumentParser(description="PSS单文件视频+音频联合回封工具（MP4/MPG/M2V）")
    ap.add_argument("--original", type=Path, required=True, help="原始PSS路径")
    ap.add_argument("--video", type=Path, required=True, help="输入视频：MP4、MPG或M2V；单次只允许一种格式")
    ap.add_argument("--audio-mode", choices=["keep", "embedded", "external"], default="keep",
                    help="keep保留原音频；embedded使用输入容器内音轨；external使用独立音频")
    ap.add_argument("--audio", type=Path, help="独立音频路径，仅external模式需要")
    ap.add_argument("--output", type=Path, help="最终PSS路径；默认输出到原始PSS旁的_repacked目录")
    ap.add_argument("--ffmpeg", type=Path, help="ffmpeg.exe路径")
    ap.add_argument("--ffprobe", type=Path, help="ffprobe.exe路径")
    ap.add_argument("--width", type=int, default=None, help="仅用于覆盖原始PSS读取到的目标宽度")
    ap.add_argument("--height", type=int, default=None, help="仅用于覆盖原始PSS读取到的目标高度")
    ap.add_argument("--fps", default=None, help="仅用于覆盖原始PSS读取到的目标帧率")
    ap.add_argument("--scan-mode", choices=["auto", "progressive", "tff", "bff"], default="auto",
                    help="重新编码扫描方式；auto按原始PSS推断，tff上场优先，bff下场优先")
    ap.add_argument("--bitrate", default=None,
                    help="高级调试：手动覆盖原始PSS码率；正常使用请省略，自动读取原始码率")
    ap.add_argument("--fixed-bitrate", action="store_true", help="调试选项：码率超容量或回封失败时不再降低码率")
    ap.add_argument("--min-bitrate-kbps", type=int, default=DEFAULT_MIN_BITRATE_KBPS)
    ap.add_argument("--max-encode-attempts", type=int, default=DEFAULT_MAX_ENCODE_ATTEMPTS)
    ap.add_argument("--timestamp-shift", type=int, default=None,
                    help="手动指定90kHz时间戳偏移；默认自动推算")
    ap.add_argument("--preflight-decision", choices=["ask", "continue", "exit"], default="ask",
                    help="MPG/M2V预检不通过时：ask询问、continue重新编码、exit跳过")
    ap.add_argument("--preflight-only", action="store_true",
                    help="仅执行单文件预检并输出JSON，不进行回封；供批量工具汇总")
    args = ap.parse_args()
    if args.max_encode_attempts < 1 or args.max_encode_attempts > 30:
        raise ValueError("--max-encode-attempts 必须在1至30之间")
    if args.min_bitrate_kbps < 100:
        raise ValueError("--min-bitrate-kbps 不应低于100")

    original_path, video_path = args.original.resolve(), args.video.resolve()
    if not original_path.is_file() or not video_path.is_file():
        raise FileNotFoundError("原始PSS或输入视频不存在")
    suffix = video_path.suffix.lower()
    if suffix not in {".mp4", ".mpg", ".mpeg", ".mpe", ".m2v"}:
        raise ValueError(f"不支持的输入格式：{suffix}；本工具只接受MP4、MPG、M2V")
    input_kind = "MP4" if suffix == ".mp4" else "M2V" if suffix == ".m2v" else "MPG"
    if input_kind == "M2V" and args.audio_mode == "embedded":
        raise ValueError("M2V没有音轨，不支持embedded音频模式；请使用keep或external")

    output = args.output.resolve() if args.output else original_path.parent / "_repacked" / (original_path.stem + "_联合回封.PSS")
    audio_path = args.audio.resolve() if args.audio else None
    if output in {original_path, video_path} or (audio_path and output == audio_path):
        raise ValueError("输出路径不能覆盖任何输入文件")
    output.parent.mkdir(parents=True, exist_ok=True)
    sidecars = [
        output,
        output.with_suffix(".m2v"),
        output.with_name(output.stem + "_视频底板.PSS"),
        output.with_suffix(output.suffix + ".report.json"),
        output.with_suffix(output.suffix + ".failed.report.json"),
        output.with_suffix(output.suffix + ".skipped.report.json"),
        output.with_suffix(output.suffix + ".preflight.json"),
    ]
    existing_sidecars = [str(p) for p in sidecars if p.exists()]
    if existing_sidecars:
        raise FileExistsError("输出文件或报告已存在，拒绝覆盖：\n" + "\n".join(existing_sidecars))

    ffmpeg = args.ffmpeg.resolve() if args.ffmpeg else find_tool("ffmpeg")
    ffprobe = args.ffprobe.resolve() if args.ffprobe else find_tool("ffprobe")
    for tool_path in (ffmpeg, ffprobe):
        if not tool_path.is_file():
            raise FileNotFoundError(tool_path)
    video_core = load_module(HERE / "PSS视频回封工具_V1.py", "pss_video_core_v1")
    audio_core = load_module(HERE / "PSS音频编码核心_V1.py", "pss_audio_core_v1")

    print("[1/7] 预检原始PSS结构与原始MPEG-2视频轨")
    original_data = original_path.read_bytes()
    if len(original_data) % PACK_SIZE != 4 or original_data[-4:] != END_CODE:
        raise ValueError("原始PSS不符合当前已验证结构：0x4000 Pack序列 + B9结束码")
    packs, original_audio_packets, old_video_slots = video_core.parse_original_pss(original_data)
    if not old_video_slots:
        raise ValueError("原始PSS没有可替换的E0视频PES槽位")
    original_es = extract_original_video_es(packs)
    if not original_es:
        raise ValueError("无法从原始PSS提取视频ES")

    original_probe = probe(ffprobe, original_path)
    original_stream = get_video_stream(original_probe, "原始PSS")
    try:
        original_sequence = parse_mpeg2_sequence_info(original_es)
    except Exception as exc:
        original_sequence = {"parse_error": str(exc)}
    original_width = int(original_stream.get("width") or original_sequence.get("width") or 0)
    original_height = int(original_stream.get("height") or original_sequence.get("height") or 0)
    original_fps = parse_rate(original_sequence.get("frame_rate")) or parse_rate(
        original_stream.get("r_frame_rate") or original_stream.get("avg_frame_rate")
    )
    if args.width is not None and args.width != original_width:
        raise ValueError(f"--width={args.width} 与原始PSS宽度 {original_width} 不一致")
    if args.height is not None and args.height != original_height:
        raise ValueError(f"--height={args.height} 与原始PSS高度 {original_height} 不一致")
    if args.fps is not None and not rates_equivalent(Fraction(args.fps), original_fps):
        raise ValueError(f"--fps={args.fps} 与原始PSS帧率 {original_fps} 不一致")
    if not original_fps or original_width <= 0 or original_height <= 0:
        raise ValueError("无法从原始PSS可靠读取分辨率或帧率")
    target_width, target_height, target_fps = original_width, original_height, str(original_fps)
    target_scan_mode = resolve_scan_mode(args.scan_mode, original_sequence, original_stream)
    original_frames = count_video_frames(ffprobe, original_path)
    original_duration = original_frames / float(original_fps)
    (bitrate_source, bitrate_candidates) = (None, [])
    try:
        (bitrate_source, selected_rate), bitrate_candidates = select_original_cbr_target(
            original_stream, original_sequence, original_es, original_duration
        )
    except OriginalBitrateUnavailable as exc:
        write_skip_report(output, original_path, video_path, str(exc), {
            "original_sequence": original_sequence,
            "original_stream_bit_rate": original_stream.get("bit_rate"),
            "original_stream_side_data": original_stream.get("side_data_list"),
            "original_video_es_bytes": len(original_es),
            "original_video_duration_seconds": original_duration,
        })
        return

    if args.bitrate:
        selected_rate = parse_bitrate_kbps(args.bitrate)
        bitrate_source = "MANUAL_DEBUG_OVERRIDE"
    if selected_rate <= 0:
        write_skip_report(output, original_path, video_path, "原始PSS可用码率不是正数", {
            "selected_bitrate_kbps": selected_rate,
            "bitrate_candidates": bitrate_candidates,
            "original_sequence": original_sequence,
        })
        return

    video_slot_candidates = []
    for pack_index, (_, items) in enumerate(packs):
        for item_index, item in enumerate(items):
            if item["sid"] == 0xE0:
                video_slot_candidates.append((pack_index, item_index, len(item["raw"])))
    orig_ts = original_first_video_timestamps(packs)
    print(f"原始PSS：{original_width}x{original_height}，{target_fps} fps，"
          f"视频ES={len(original_es):,} bytes，原始声明码率={original_sequence.get('declared_bitrate_kbps')} kbps")
    print(f"CBR目标={format_bitrate(selected_rate)}（来源：{bitrate_source}）；"
          f"原始E0槽={len(video_slot_candidates)}；BD音频PES={len(original_audio_packets)}；首包PTS/DTS={orig_ts}")

    print("[2/7] 探测输入素材并执行格式预检")
    src_probe = probe(ffprobe, video_path)
    source_stream = get_video_stream(src_probe, "输入视频")
    source_frames = count_video_frames(ffprobe, video_path)
    source_sequence = None
    source_es = None
    source_es_path = None
    preflight_checks = []
    preflight_pass = False
    source_rate = parse_rate(source_stream.get("avg_frame_rate")) or parse_rate(source_stream.get("r_frame_rate"))
    input_extract_temp = tempfile.TemporaryDirectory(prefix="pss_input_extract_")
    if input_kind in {"MPG", "M2V"}:
        try:
            source_es, source_es_path = extract_input_video_es(ffmpeg, video_path, suffix, Path(input_extract_temp.name))
            source_sequence = parse_mpeg2_sequence_info(source_es)
        except Exception as exc:
            preflight_checks.append({"check": "MPEG2_ES_EXTRACT", "passed": False, "detail": str(exc)})
        if source_sequence:
            source_rate = parse_rate(source_sequence.get("frame_rate")) or source_rate
        profile = str(source_stream.get("profile") or "")
        level = source_stream.get("level")
        checks = [
            ("codec", source_stream.get("codec_name") == "mpeg2video",
             f"实际={source_stream.get('codec_name')}，要求=mpeg2video"),
            ("profile", profile.casefold() == "main",
             f"实际={profile or '未知'}，要求=Main"),
            ("level", level == 8,
             f"实际={level}，要求Main Level（ffprobe level=8）"),
            ("resolution", (source_stream.get("width"), source_stream.get("height")) == (target_width, target_height),
             f"实际={source_stream.get('width')}x{source_stream.get('height')}，要求={target_width}x{target_height}"),
            ("frame_rate", rates_equivalent(source_rate, original_fps) and source_rate <= 30,
             f"实际={source_rate}，目标={original_fps}（允许0.11%名义帧率容差），且必须不超过30fps"),
        ]
        for name, passed, detail in checks:
            preflight_checks.append({"check": name, "passed": bool(passed), "detail": detail})
        original_field_order = str(original_stream.get("field_order") or "unknown").lower()
        input_field_order = str(source_stream.get("field_order") or "unknown").lower()
        if original_field_order != "unknown":
            passed = input_field_order == original_field_order
            preflight_checks.append({"check": "field_order", "passed": passed,
                "detail": f"输入={input_field_order}，原始={original_field_order}"})
        if source_sequence is not None:
            original_progressive = original_sequence.get("progressive_sequence")
            input_progressive = source_sequence.get("progressive_sequence")
            if original_progressive is not None and input_progressive is not None:
                passed = original_progressive == input_progressive
                preflight_checks.append({"check": "scan_mode", "passed": passed,
                    "detail": f"输入progressive_sequence={input_progressive}，原始={original_progressive}"})
        if source_es is not None:
            passed = len(source_es) <= len(original_es)
            preflight_checks.append({"check": "video_es_capacity", "passed": passed,
                "detail": f"输入视频ES={len(source_es):,} bytes；原始视频ES={len(original_es):,} bytes"})
        preflight_pass = bool(preflight_checks) and all(x["passed"] for x in preflight_checks)
    else:
        print("输入格式为MP4：本批次素材将全部重新压制为MPEG-2 CBR。")

    preflight_direct_fit = None
    preflight_direct_fit_notes = []
    if input_kind in {"MPG", "M2V"} and preflight_pass and source_es is not None:
        with tempfile.TemporaryDirectory(prefix="pss_direct_preflight_") as fit_td:
            fit_m2v_path = Path(fit_td) / "preflight_input.m2v"
            fit_m2v_path.write_bytes(source_es)
            for packet_size in [4078, 4080, 4082, 4084, 4086, 4088, 4090, 4092, 4094, 4096]:
                try:
                    candidate_fit, candidate_notes = find_best_slot_fit(
                        ffmpeg, video_core, packs, fit_m2v_path, source_es,
                        video_slot_candidates, orig_ts, target_fps, args.timestamp_shift,
                        mux_packet_size_override=packet_size
                    )
                    preflight_direct_fit = candidate_fit
                    preflight_direct_fit_notes.append({
                        "mux_packet_size": packet_size, "fit": True,
                        "selected": candidate_notes,
                    })
                    break
                except Exception as exc:
                    preflight_direct_fit_notes.append({
                        "mux_packet_size": packet_size, "fit": False, "error": str(exc),
                    })
        if preflight_direct_fit is None:
            preflight_checks.append({
                "check": "pss_slot_layout", "passed": False,
                "detail": "视频ES和编码参数虽然通过，但无法在原始PSS的E0槽位中完成PES/Pack分配",
                "attempts": preflight_direct_fit_notes,
            })
            preflight_pass = False
        else:
            preflight_checks.append({
                "check": "pss_slot_layout", "passed": True,
                "detail": f"可用中转packetsize={preflight_direct_fit['mux_packet_size']}，"
                          f"新PES={preflight_direct_fit['source_packets']}，"
                          f"使用原始E0槽位={preflight_direct_fit['used_slots']}",
                "attempts": preflight_direct_fit_notes,
            })

    preflight_report = {
        "input_kind": input_kind,
        "input_video": str(video_path),
        "original_pss": str(original_path),
        "passed": preflight_pass if input_kind in {"MPG", "M2V"} else None,
        "direct_use": preflight_pass if input_kind in {"MPG", "M2V"} else False,
        "action": "FORCED_CBR_REENCODE" if input_kind == "MP4" else ("DIRECT_USE" if preflight_pass else "REENCODE_IF_CONTINUED"),
        "checks": preflight_checks,
        "input_stream": source_stream,
        "input_sequence": source_sequence,
        "input_video_es_bytes": len(source_es) if source_es is not None else None,
        "input_frame_count": source_frames,
        "requested_scan_mode": args.scan_mode,
        "target_scan_mode": target_scan_mode,
        "original_frame_count": original_frames,
        "original_video_es_bytes": len(original_es),
        "original_sequence_info": original_sequence,
        "original_stream_bit_rate": original_stream.get("bit_rate"),
        "original_stream_side_data": original_stream.get("side_data_list"),
        "original_bitrate_candidates": bitrate_candidates,
        "original_bitrate_source": bitrate_source,
        "original_cbr_target_kbps": selected_rate,
        "direct_mux_fit_attempts": preflight_direct_fit_notes,
        "direct_mux_packet_size": preflight_direct_fit.get("mux_packet_size") if preflight_direct_fit else None,
    }

    direct_use = input_kind in {"MPG", "M2V"} and preflight_pass
    if args.preflight_only:
        preflight_path = output.with_suffix(output.suffix + ".preflight.json")
        preflight_path.parent.mkdir(parents=True, exist_ok=True)
        preflight_path.write_text(json.dumps(preflight_report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(preflight_report, ensure_ascii=False, indent=2))
        print(f"预检报告：{preflight_path}")
        return
    if input_kind in {"MPG", "M2V"} and not preflight_pass:
        print("\n[预检结果] 输入MPEG-2素材不满足直接回封条件：")
        for check in preflight_checks:
            if not check["passed"]:
                print(f"  - {check['check']}: {check['detail']}")
        if args.preflight_decision == "ask":
            try:
                answer = input("是否继续？继续将按原始PSS码率重新压制；退出则跳过本视频。[y/N] ").strip().lower()
            except EOFError:
                answer = "n"
            continue_reencode = answer in {"y", "yes", "是", "继续"}
        else:
            continue_reencode = args.preflight_decision == "continue"
        if not continue_reencode:
            write_skip_report(output, original_path, video_path, "MPG/M2V预检未通过，用户选择退出", preflight_report)
            return
        print("用户选择继续：该视频将按原始PSS CBR码率重新压制。")

    if input_kind == "MP4":
        do_reencode = True
    else:
        do_reencode = not direct_use

    audio_input = choose_audio(args.audio_mode, video_path, audio_path)
    if args.audio_mode == "external" and not audio_path:
        raise ValueError("audio-mode=external时必须提供--audio")

    print("[3/7] 准备MPEG-2视频ES")
    m2v_path = output.with_suffix(".m2v")
    encode_attempts = []
    selected = None
    with tempfile.TemporaryDirectory(prefix="pss_joint_work_") as td:
        td_path = Path(td)
        if not do_reencode:
            video_es = source_es
            m2v_count = source_frames
            if source_es_path is not None and source_es_path.is_file():
                shutil.copy2(source_es_path, m2v_path)
            else:
                m2v_path.write_bytes(video_es)
            actual_es_bytes = len(video_es)
            direct_duration = source_frames / float(source_rate)
            actual_avg_kbps = actual_es_bytes * 8.0 / direct_duration / 1000.0
            print(f"[直接使用] MPEG-2 ES={actual_es_bytes:,} bytes；原始容量={len(original_es):,} bytes；"
                  f"实际平均={actual_avg_kbps:.1f} kbps；不进行重新编码。")
            fit_best = preflight_direct_fit
            fit_notes = list(preflight_direct_fit_notes)
            if fit_best is not None:
                print(f"    [直接流封装] 预检已找到可行参数 packetsize={fit_best['mux_packet_size']}："
                      f"新PES={fit_best['source_packets']}，使用槽位={fit_best['used_slots']}")
            else:
                direct_packet_sizes = [4078, 4080, 4082, 4084, 4086, 4088, 4090, 4092, 4094, 4096]
                for packet_size in direct_packet_sizes:
                    try:
                        candidate_fit, candidate_notes = find_best_slot_fit(
                            ffmpeg, video_core, packs, m2v_path, video_es,
                            video_slot_candidates, orig_ts, target_fps, args.timestamp_shift,
                            mux_packet_size_override=packet_size
                        )
                        fit_best = candidate_fit
                        fit_notes.append({"mux_packet_size": packet_size, "fit": True,
                                          "selected": candidate_notes})
                        print(f"    [直接流封装] packetsize={packet_size} 通过："
                              f"新PES={candidate_fit['source_packets']}，使用槽位={candidate_fit['used_slots']}")
                        break
                    except Exception as exc:
                        fit_notes.append({"mux_packet_size": packet_size, "fit": False, "error": str(exc)})
                        print(f"    [直接流封装] packetsize={packet_size} 未通过：{exc}")
            if fit_best is not None:
                input_declared_rate = source_sequence.get("declared_bitrate_kbps") if source_sequence else None
                if not input_declared_rate:
                    try:
                        input_declared_rate = float(source_stream.get("bit_rate")) / 1000.0
                    except (TypeError, ValueError):
                        input_declared_rate = actual_avg_kbps
                selected = {
                    **fit_best, "video_es": video_es, "m2v_count": m2v_count,
                    "bitrate_text": "DIRECT_MPEG2_ES", "bitrate_kbps": input_declared_rate,
                    "actual_es_bytes": actual_es_bytes, "sha256": sha256(video_es),
                    "attempt": 0, "processing_mode": "DIRECT_MPEG2_ES",
                    "actual_average_es_kbps": actual_avg_kbps,
                    "notes": fit_notes,
                }
            else:
                raise ValueError("MPEG-2素材通过预检，但所有PES封装参数均无法在原始Pack槽位中分配；未进行转码")
            input_extract_temp.cleanup()
        else:
            if not source_rate:
                raise ValueError("无法读取输入视频帧率，不能安全计算目标帧数")
            expected_frames = round(source_frames * original_fps / source_rate)
            if expected_frames <= 0:
                raise ValueError("无法计算重新编码后的目标帧数")
            current_bitrate_kbps = selected_rate
            original_es_capacity = len(original_es)
            print(f"[CBR重新编码] 初始码率={format_bitrate(current_bitrate_kbps)}；"
                  f"视频ES容量上限={original_es_capacity:,} bytes（不含音轨及PSS封装开销）")
            for encode_index in range(1, args.max_encode_attempts + 1):
                bitrate_text = format_bitrate(current_bitrate_kbps)
                attempt_m2v = td_path / f"attempt_{encode_index:02d}.m2v"
                print(f"  [编码 {encode_index}/{args.max_encode_attempts}] CBR={bitrate_text}")
                video_es, m2v_count = encode_m2v(
                    ffmpeg, ffprobe, video_path, attempt_m2v, bitrate_text,
                    target_fps, expected_frames, target_width, target_height,
                    target_scan_mode
                )
                actual_es_bytes = len(video_es)
                encoded_duration = m2v_count / float(original_fps)
                actual_avg_kbps = actual_es_bytes * 8.0 / encoded_duration / 1000.0
                size_pass = actual_es_bytes <= original_es_capacity
                print(f"    视频ES={actual_es_bytes:,} bytes / {original_es_capacity:,} bytes；"
                      f"实际平均={actual_avg_kbps:.1f} kbps；容量{'通过' if size_pass else '超出'}")
                fit_best = None
                fit_notes = []
                if size_pass:
                    try:
                        fit_best, fit_notes = find_best_slot_fit(
                            ffmpeg, video_core, packs, attempt_m2v, video_es,
                            video_slot_candidates, orig_ts, target_fps, args.timestamp_shift
                        )
                    except Exception as exc:
                        fit_notes = [{"fit": False, "error": str(exc)}]
                else:
                    fit_notes = [{
                        "fit": False,
                        "skipped": True,
                        "reason": "视频ES容量已超过原始视频轨容量，跳过PES封装尝试",
                    }]
                fit_pass = fit_best is not None
                record = {
                    "attempt": encode_index,
                    "nominal_bitrate": bitrate_text,
                    "nominal_bitrate_kbps": round(current_bitrate_kbps, 3),
                    "m2v_es_bytes": actual_es_bytes,
                    "original_video_es_bytes": original_es_capacity,
                    "video_es_capacity_pass": size_pass,
                    "actual_average_es_kbps": round(actual_avg_kbps, 3),
                    "m2v_sha256": sha256(video_es),
                    "slot_fit_success": fit_pass,
                    "mux_trials": fit_notes,
                }
                encode_attempts.append(record)
                if size_pass and fit_pass:
                    selected = {
                        **fit_best, "video_es": video_es, "m2v_count": m2v_count,
                        "bitrate_text": bitrate_text, "bitrate_kbps": current_bitrate_kbps,
                        "actual_es_bytes": actual_es_bytes, "sha256": sha256(video_es),
                        "attempt": encode_index, "processing_mode": "CBR_REENCODE",
                        "actual_average_es_kbps": actual_avg_kbps,
                    }
                    shutil.copy2(attempt_m2v, m2v_path)
                    print(f"    [通过] 容量和PSS槽位分配均通过；采用{bitrate_text}。")
                    break
                if args.fixed_bitrate:
                    break
                if actual_es_bytes > original_es_capacity:
                    scale = (original_es_capacity / actual_es_bytes) * 0.97
                else:
                    scale = 0.94
                scale = min(0.94, max(0.60, scale))
                next_bitrate = current_bitrate_kbps * scale
                if next_bitrate < args.min_bitrate_kbps or next_bitrate >= current_bitrate_kbps - 0.5:
                    break
                print(f"    [未通过] 自适应降低：{bitrate_text} -> {format_bitrate(next_bitrate)}（{scale:.4f}）")
                current_bitrate_kbps = next_bitrate

    if selected is None:
        failed_report = {
            "status": "NO_FEASIBLE_VIDEO_SLOT_LAYOUT",
            "original_pss": str(original_path), "input_video": str(video_path),
            "input_kind": input_kind, "original_video_es_bytes": len(original_es),
            "original_bitrate_source": bitrate_source, "original_cbr_target_kbps": selected_rate,
            "preflight": preflight_report, "encode_attempts": encode_attempts,
            "note": "未生成最终PSS；视频ES容量或PES/Pack槽位分配未通过。",
        }
        failed_report_path = output.with_suffix(output.suffix + ".failed.report.json")
        failed_report_path.write_text(json.dumps(failed_report, ensure_ascii=False, indent=2), encoding="utf-8")
        raise ValueError(f"未找到可行的PSS视频回封方案；失败报告：{failed_report_path}")

    video_es = selected["video_es"]
    new_video_packets = selected["fitted"]
    skip = selected["skipped"]
    shift = selected["shift"]
    shift_detail = selected["shift_detail"]
    mux_ts = selected["mux_ts"]
    used_mux_packet_size = selected["mux_packet_size"]
    m2v_count = selected["m2v_count"]
    if selected["processing_mode"] == "CBR_REENCODE":
        args.bitrate = selected["bitrate_text"]
    print(f"最终视频：模式={selected['processing_mode']}；ES={selected['actual_es_bytes']:,} bytes；"
          f"原始ES={len(original_es):,} bytes；PES={len(new_video_packets)}；时间戳偏移={shift}")

    print("[4/7] 按原始E0槽位回封视频")
    video_core.choose_skip_slots = lambda p, old, new: skip
    if len(new_video_packets) > len(video_slot_candidates):
        raise ValueError("新视频PES超过原始E0槽位")
    video_base_path = output.with_name(output.stem + "_视频底板.PSS")
    base_data, counts, skipped = video_core.repack_pss(
        original_data, packs, original_audio_packets,
        new_video_packets, video_base_path
    )
    video_verify = video_core.verify_output(original_data, base_data, original_audio_packets, video_es)

    print("[5/7] 音频处理")
    if audio_input is not None:
        audio_report = audio_core.build_replacement(
            original_data, base_data, audio_input, output, str(ffmpeg)
        )
    else:
        output.write_bytes(base_data)
        audio_report = {"status": "ORIGINAL_AUDIO_PRESERVED", "audio_replaced": False}

    print("[6/7] 最终文件独立校验")
    final_data = output.read_bytes()
    if len(final_data) != len(original_data):
        raise ValueError("最终PSS长度与原始PSS不一致")
    final_packs, final_audio, final_slots = video_core.parse_original_pss(final_data)
    if audio_input is None and final_audio != original_audio_packets:
        raise ValueError("保留原音频模式下BD音频PES发生变化")
    final_verify = (
        video_core.verify_output(
            original_data, final_data,
            original_audio_packets if audio_input is None else video_core.parse_original_pss(base_data)[1],
            video_es
        ) if audio_input is None else None
    )

    print("[7/7] 写入报告")
    report = {
        "status": "OFFLINE_VALIDATED_AWAITING_PCSX2",
        "original_pss": str(original_path), "input_video": str(video_path),
        "input_kind": input_kind, "processing_mode": selected["processing_mode"],
        "audio_mode": args.audio_mode, "audio_input": str(audio_input) if audio_input else None,
        "output_pss": str(output), "video_base_pss": str(video_base_path), "m2v": str(m2v_path),
        "original_pss_size": len(original_data), "output_pss_size": len(final_data),
        "original_video_es_bytes": len(original_es), "new_video_es_bytes": selected["actual_es_bytes"],
        "video_es_capacity_pass": selected["actual_es_bytes"] <= len(original_es),
        "original_video_es_sha256": sha256(original_es), "new_video_es_sha256": sha256(video_es),
        "original_sequence_info": original_sequence, "original_stream_info": original_stream,
        "original_bitrate_source": bitrate_source, "original_bitrate_candidates": bitrate_candidates,
        "selected_cbr_target_kbps": selected_rate,
        "preflight": preflight_report,
        "input_sequence_info": source_sequence,
        "input_stream_info": source_stream,
        "original_padding_slots_available": 0, "padding_slots_reused_as_video": 0,
        "video_mux_method": f"FFMPEG_MPEG_PS_PACKETSIZE_{used_mux_packet_size}", "video_pes_resplit": False,
        "total_video_slot_candidates": len(video_slot_candidates),
        "original_sha256": sha256(original_data), "output_sha256": sha256(final_data),
        "pack_size": PACK_SIZE, "pack_count": len(packs),
        "original_video_pes": len(old_video_slots), "new_video_pes": len(new_video_packets),
        "video_slots_to_padding": len(skipped),
        "timestamp_original_first_pts_dts": orig_ts, "timestamp_mux_first_pts_dts": mux_ts,
        "timestamp_shift_90khz": shift, "timestamp_shift_checks": shift_detail,
        "video_width": target_width, "video_height": target_height, "target_fps": target_fps,
        "requested_scan_mode": args.scan_mode, "target_scan_mode": target_scan_mode,
        "video_bitrate": selected["bitrate_text"],
        "video_bitrate_kbps": round(selected["bitrate_kbps"], 3),
        "video_encoding_rate_mode": "CBR" if selected["processing_mode"] == "CBR_REENCODE" else "NOT_REENCODED",
        "actual_average_video_es_kbps": round(selected["actual_average_es_kbps"], 3),
        "m2v_es_bytes": selected["actual_es_bytes"], "m2v_sha256": selected["sha256"],
        "adaptive_encode_attempts": encode_attempts,
        "selected_encode_attempt": selected["attempt"], "selected_mux_packet_size": used_mux_packet_size,
        "mux_packet_size_attempts": selected["notes"],
        "source_frames": source_frames, "original_frames": original_frames,
        "actual_output_frames": m2v_count, "video_verify": video_verify,
        "final_verify": final_verify, "audio_report": audio_report,
        "final_video_pes_count": len(final_slots),
        "note": "离线结构验证完成；必须在PCSX2中播放验证后才能认定游戏兼容。",
    }
    report_path = output.with_suffix(output.suffix + ".report.json")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n回封完成：", output)
    print("视频底板：", video_base_path)
    print("报告：", report_path)
    print("请先用PCSX2测试，不要直接批量写回DATA1/DATA3。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("\n[失败]", exc)
        traceback.print_exc()
        input("\n按回车退出...")
        sys.exit(1)
    input("\n处理完成，按回车退出...")