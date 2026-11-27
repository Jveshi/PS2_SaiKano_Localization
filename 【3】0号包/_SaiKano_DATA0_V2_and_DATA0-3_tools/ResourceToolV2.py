#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SaiKano DATA0 内部资源递归解包器（初版）

只读取源文件；将资源复制到独立工作目录。对确认格式的 BIN 生成 PNG 预览，
对结构有效的 .A 容器递归解包。原始 BIN/.A 始终保留，不会以 PNG 覆盖。

依赖：Python 3.10+、Pillow、同目录 SaiTool.py
示例：
  python ResourceTool.py unpack --source "S:\\SaiKano\\拆包工作\\DATA0_extracted" --out "S:\\SaiKano\\拆包工作\\DATA0_resource_work"
"""
from __future__ import annotations
import argparse, csv, hashlib, importlib.util, json, os, re, shutil, struct, sys
from pathlib import Path, PurePosixPath

MAGIC = 0xF743C92A
A_HEADER = 0x40
A_ENTRY_SIZE = 64
MAX_A_ENTRIES = 100_000


def load_saitool(path: Path):
    if not path.is_file():
        return None, f"找不到 SaiTool.py：{path}"
    try:
        from PIL import Image  # noqa: F401
        spec = importlib.util.spec_from_file_location("saitool_for_resourcetool", path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod, ""
    except Exception as e:
        return None, f"加载 SaiTool.py/Pillow 失败：{type(e).__name__}: {e}"


def safe_parts(name: str) -> tuple[str, ...]:
    name = name.replace('\\', '/').strip()
    if not name or name.startswith('/') or re.match(r'^[A-Za-z]:', name):
        raise ValueError(f"不安全路径：{name!r}")
    parts = PurePosixPath(name).parts
    if any(p in ('', '.', '..') for p in parts):
        raise ValueError(f"不安全路径：{name!r}")
    return parts


def safe_child_name(name: str, fallback: str) -> str:
    # .A 内部名称是单个文件名；拒绝路径分隔符、控制字符和 Windows 特殊路径。
    name = name.replace('\\', '_').replace('/', '_').strip().strip('.')
    name = ''.join('_' if ord(c) < 32 or c in '<>:"|?*' else c for c in name)
    if name in ('', '.', '..'):
        name = fallback
    return name[:180]


def unique_path(path: Path, used: set[str]) -> Path:
    key = str(path).casefold()
    if key not in used and not path.exists():
        used.add(key); return path
    i = 2
    while True:
        alt = path.with_name(f'{path.stem}__dup{i:02d}{path.suffix}')
        key = str(alt).casefold()
        if key not in used and not alt.exists():
            used.add(key); return alt
        i += 1


def decode_sai_rle(payload: bytes, expected_pixels: int) -> list[int]:
    """Decode confirmed SaiKano flag=1, PSM=0 DWORD-RLE payload."""
    if len(payload) % 4:
        raise ValueError(f'RLE payload 长度不是 DWORD 对齐：{len(payload)}')
    words = list(struct.unpack('<' + 'I' * (len(payload)//4), payload))
    out = []
    i = 0
    previous = 0
    while len(out) < expected_pixels:
        if i >= len(words):
            raise ValueError(f'RLE 流提前结束：{len(out)}/{expected_pixels} pixels')
        value = words[i]; i += 1
        out.append(value)
        if value == previous:
            if i >= len(words):
                raise ValueError('RLE 重复标记缺少 count DWORD')
            count = words[i]; i += 1
            if count > expected_pixels - len(out):
                raise ValueError(f'RLE count 越界：{count}, 剩余 {expected_pixels-len(out)}')
            out.extend([value] * count)
        previous = value
    if len(out) != expected_pixels:
        raise ValueError(f'RLE 输出像素数异常：{len(out)} != {expected_pixels}')
    # Padding words are tolerated only if all are zero; do not silently accept data.
    if any(words[i:]):
        raise ValueError(f'RLE 解码完成后仍有非零尾随 DWORD：{len(words)-i} words')
    return out

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_a(data: bytes):
    if len(data) < A_HEADER:
        raise ValueError(f"文件过短：{len(data)} bytes")
    n = struct.unpack_from('<I', data, 0)[0]
    declared_size = struct.unpack_from('<I', data, 4)[0]
    if n == 0 or n > MAX_A_ENTRIES:
        raise ValueError(f"条目数异常：{n}")
    table_end = A_HEADER + A_ENTRY_SIZE * n
    if table_end > len(data):
        raise ValueError(f"条目表越界：需要到 0x{table_end:X}，文件仅 0x{len(data):X}")
    if declared_size not in (0, len(data)):
        # 部分变体可能将此字段用于别的含义；先作为提示，不直接拒绝。
        declared_note = f"（头部声明大小 {declared_size} 与实际 {len(data)} 不同）"
    else:
        declared_note = ''
    entries = []
    for i in range(n):
        p = A_HEADER + i * A_ENTRY_SIZE
        off, size = struct.unpack_from('<II', data, p)
        raw = data[p + 16:p + 64]
        end = off + size
        if size < 0 or off < table_end or end > len(data) or end < off:
            raise ValueError(f"条目 #{i} 数据范围无效：offset={off}, size={size}, file={len(data)}")
        nm_raw = raw.split(b'\0', 1)[0]
        try:
            nm = nm_raw.decode('ascii', 'strict')
        except UnicodeDecodeError:
            nm = nm_raw.decode('cp932', 'replace')
        nm = safe_child_name(nm, f'entry{i:04d}.bin')
        entries.append({'index': i, 'name': nm, 'raw_name_hex': raw.hex(), 'offset': off, 'size': size})
    return entries, declared_note


def find_manifest(source: Path, explicit: Path | None = None) -> Path:
    """Locate extraction_manifest.csv without assuming it lives at the source root."""
    if explicit is not None:
        if explicit.is_file():
            return explicit
        raise SystemExit(f'指定的 manifest 不存在：{explicit}')
    candidates = [
        source / 'extraction_manifest.csv',
        source / '！脚本结果' / 'claude的工作' / 'extraction_manifest.csv',
        source / '！脚本结果' / 'extraction_manifest.csv',
        source.parent / '！脚本结果' / 'claude的工作' / 'extraction_manifest.csv',
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    try:
        matches = sorted(source.rglob('extraction_manifest.csv'))
    except OSError:
        matches = []
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        paths = '\n  '.join(str(x) for x in matches[:20])
        raise SystemExit('找到多个 extraction_manifest.csv，请通过 --manifest 明确指定：\n  ' + paths)
    expected = source / '！脚本结果' / 'claude的工作' / 'extraction_manifest.csv'
    raise SystemExit(
        '找不到 extraction_manifest.csv。已检查常见位置；请使用 --manifest 指定完整路径。\n'
        f'例如：--manifest "{expected}"'
    )


def run_unpack(source: Path, out: Path, manifest_path: Path, sai_path: Path, max_depth: int):
    if not source.is_dir():
        raise SystemExit(f'源目录不存在：{source}')
    if out.resolve() == source.resolve() or source.resolve() in out.resolve().parents:
        raise SystemExit('输出目录不能与源目录相同，也不能放在源目录内部。')
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f'输出目录非空，为防止覆盖已停止：{out}')
    rows = list(csv.DictReader(manifest_path.open('r', encoding='utf-8-sig', newline='')))
    if not rows or not {'output_path', 'name', 'index'}.issubset(rows[0].keys()):
        raise SystemExit(f'manifest 缺少必要字段（需要 index/name/output_path）：{manifest_path}')
    sai, sai_err = load_saitool(sai_path)
    if sai is None:
        print('警告：PNG 预览功能停用。' + sai_err, file=sys.stderr)
    out.mkdir(parents=True, exist_ok=True)
    previews = out / '_previews'
    used: set[str] = set()
    results = []
    totals = {'top_level': 0, 'a_ok': 0, 'a_failed': 0, 'rgba_png': 0, 'font_png': 0, 'copied_bytes': 0}

    def add_result(**kw):
        base = {'source_relpath':'', 'work_relpath':'', 'parent_container':'', 'depth':0,
                'entry_index':'', 'entry_name':'', 'offset':'', 'size':'', 'sha256':'',
                'detected_type':'unknown', 'preview_relpath':'', 'status':'', 'notes':''}
        base.update(kw); results.append(base)

    def process_file(path: Path, rel: Path, parent: str, depth: int, entry_index='', entry_name='', offset='', size=''):
        nonlocal sai
        rel_posix = rel.as_posix()
        upper = path.suffix.upper()
        try:
            # Hash in chunks so unknown/large resources do not need to fit in RAM.
            digest = sha256_file(path)
            file_size = path.stat().st_size
            if upper in ('.A', '.BIN'):
                data = path.read_bytes()
            elif upper in ('.M2V', '.PSS'):
                with path.open('rb') as rf: data = rf.read(65536)
            else:
                with path.open('rb') as rf: data = rf.read(4)
        except Exception as e:
            add_result(source_relpath=rel_posix, work_relpath=rel_posix, parent_container=parent,
                       depth=depth, entry_index=entry_index, entry_name=entry_name or path.name,
                       offset=offset, size=size, detected_type='unreadable', status='ERROR', notes=str(e))
            return
        kind, status, notes, preview_rel = 'unknown', 'PRESERVED', '', ''
        # Decode only known and validated BIN subtypes. Original file remains untouched.
        if upper == '.BIN' and sai is not None and len(data) >= 0x800:
            try:
                p = sai.parse_bin(data)
                w, h, psm, comp = p['w'], p['h'], p['psm'], p['comp']
                if w <= 0 or h <= 0 or w * h > 100_000_000:
                    raise ValueError(f'异常尺寸 {w}x{h}')
                if comp == 1 and psm == 0:
                    # SaiKano custom DWORD-RLE. Decode only when the stream consumes
                    # exactly the expected pixel count; malformed data stays untouched.
                    payload = data[0x800:]
                    pixels = decode_sai_rle(payload, w*h)
                    rgba = b''.join(struct.pack('<I', v) for v in pixels)
                    im = sai.rgba_to_image(rgba, w, h)
                    prev_rel = Path('_previews') / rel.parent / (rel.name + '.png')
                    prev = out / prev_rel; prev.parent.mkdir(parents=True, exist_ok=True); im.save(prev)
                    kind, status, notes, preview_rel = 'BIN-RLE-RGBA32-image', 'PNG_PREVIEW_CREATED', f'{w}x{h}; flag=1; decoded {len(pixels)}/{w*h} DWORD; original preserved', prev_rel.as_posix()
                    totals['rgba_png'] += 1
                elif comp:
                    kind, notes = 'BIN-compressed/unknown', f'flag={comp}, psm=0x{psm:X}, {w}x{h}; 压缩类型未支持'
                elif psm == 0 and len(data[0x800:]) == w*h*4:
                    im = sai.rgba_to_image(data[0x800:], w, h)
                    prev_rel = Path('_previews') / rel.parent / (rel.name + '.png')
                    prev = out / prev_rel; prev.parent.mkdir(parents=True, exist_ok=True); im.save(prev)
                    kind, status, notes, preview_rel = 'BIN-RGBA32-image', 'PNG_PREVIEW_CREATED', f'{w}x{h}; original preserved', prev_rel.as_posix()
                    totals['rgba_png'] += 1
                elif psm == 0x13 and len(data) >= 0x800 + w*h and len(data) >= 0x800:
                    # Font preview uses indexed palette; this is a view-only export.
                    im = sai.font_image(data)
                    prev_rel = Path('_previews') / rel.parent / (rel.name + '.png')
                    prev = out / prev_rel; prev.parent.mkdir(parents=True, exist_ok=True); im.save(prev)
                    kind, status, notes, preview_rel = 'BIN-8bpp-indexed/font-candidate', 'PNG_PREVIEW_CREATED', f'{w}x{h}; psm=0x13; original preserved', prev_rel.as_posix()
                    totals['font_png'] += 1
                else:
                    kind, notes = 'BIN-recognized-header-unhandled', f'psm=0x{psm:X}, flag={comp}, {w}x{h}, payload={len(data)-0x800}; 未转换'
            except Exception as e:
                kind, notes = 'BIN-unconfirmed', f'识别/预览失败：{type(e).__name__}: {e}'
        elif upper in ('.M2V', '.PSS'):
            kind = 'video-candidate'
            if data.startswith(b'\x00\x00\x01\xBA') or b'\x00\x00\x01\xB3' in data[:65536]:
                notes = '检测到 MPEG program/sequence header 候选；保留原文件，尚未转码'
            else:
                notes = '扩展名提示为视频；保留原文件，尚未验证编码'
        elif upper == '.A':
            kind = 'A-container-candidate'
        elif len(data) >= 4 and struct.unpack_from('<I', data, 0)[0] == MAGIC:
            kind = 'BIN-magic-with-other-extension'
            notes = '检测到已知 BIN 魔数，但扩展名不是 .BIN；保留原文件'

        add_result(source_relpath=rel_posix, work_relpath=rel_posix, parent_container=parent,
                   depth=depth, entry_index=entry_index, entry_name=entry_name or path.name,
                   offset=offset, size=size if size != '' else file_size, sha256=digest,
                   detected_type=kind, preview_relpath=preview_rel, status=status, notes=notes)

        if upper != '.A':
            return
        if depth >= max_depth:
            results[-1]['status'] = 'PRESERVED_MAX_DEPTH'
            results[-1]['notes'] = (notes + '; ' if notes else '') + f'达到最大递归深度 {max_depth}，未继续拆解'
            return
        try:
            entries, declared_note = parse_a(data)
        except Exception as e:
            results[-1]['detected_type'] = 'A-unconfirmed'
            results[-1]['status'] = 'PRESERVED_PARSE_FAILED'
            results[-1]['notes'] = f'.A 结构校验失败，原文件保留：{type(e).__name__}: {e}'
            totals['a_failed'] += 1
            return
        totals['a_ok'] += 1
        results[-1]['detected_type'] = 'A-container-validated'
        results[-1]['status'] = 'UNPACKED'
        if declared_note:
            results[-1]['notes'] = declared_note
        container_dir_rel = rel.parent / (rel.name + '.contents')
        container_dir = out / container_dir_rel
        container_dir.mkdir(parents=True, exist_ok=True)
        seen_names = set()
        for ent in entries:
            nm = ent['name']
            if nm.casefold() in seen_names:
                nm = f'{Path(nm).stem}__{ent["index"]}{Path(nm).suffix}'
            seen_names.add(ent['name'].casefold())
            child_rel = container_dir_rel / nm
            child_out = out / child_rel
            child_out.parent.mkdir(parents=True, exist_ok=True)
            blob = data[ent['offset']:ent['offset']+ent['size']]
            child_out.write_bytes(blob)
            totals['copied_bytes'] += len(blob)
            process_file(child_out, child_rel, rel_posix, depth+1, ent['index'], ent['name'], ent['offset'], ent['size'])

    # Use the source manifest as the authority, preserving duplicate entry IDs.
    for i, row in enumerate(rows, 1):
        rel_raw = row.get('output_path', '').strip()
        if not rel_raw:
            add_result(source_relpath='', work_relpath='', entry_index=row.get('index',''), entry_name=row.get('name',''),
                       detected_type='unextracted', status='SKIPPED', notes='源 manifest 没有 output_path')
            continue
        try:
            parts = safe_parts(rel_raw)
        except ValueError as e:
            add_result(source_relpath=rel_raw, entry_index=row.get('index',''), entry_name=row.get('name',''),
                       detected_type='unsafe-path', status='SKIPPED', notes=str(e))
            continue
        rel = Path(*parts)
        src = source.joinpath(*parts)
        if not src.is_file():
            add_result(source_relpath=rel.as_posix(), entry_index=row.get('index',''), entry_name=row.get('name',''),
                       detected_type='missing-source', status='ERROR', notes='manifest 指向的文件不存在')
            continue
        dst = out / rel
        # Duplicate names in the outer DAT are represented by distinct output_path values in its manifest.
        if dst.exists():
            dst = unique_path(dst, used)
            rel = dst.relative_to(out)
        else:
            used.add(str(dst).casefold())
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        totals['top_level'] += 1
        totals['copied_bytes'] += dst.stat().st_size
        process_file(dst, rel, '', 0, row.get('index',''), row.get('name',''), row.get('data_offset',''), row.get('size',''))
        if i % 100 == 0 or i == len(rows):
            print(f'处理外层条目 {i}/{len(rows)}...')

    out_manifest = out / 'resource_manifest.csv'
    fields = ['source_relpath','work_relpath','parent_container','depth','entry_index','entry_name','offset','size','sha256','detected_type','preview_relpath','status','notes']
    with out_manifest.open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(results)
    summary = {
        'source': str(source.resolve()), 'output': str(out.resolve()), 'source_manifest': str(manifest_path.resolve()),
        'outer_manifest_entries': len(rows), 'top_level_files_copied': totals['top_level'],
        'validated_A_containers': totals['a_ok'], 'failed_A_containers_preserved': totals['a_failed'],
        'RGBA32_png_previews': totals['rgba_png'], 'indexed_font_png_previews': totals['font_png'],
        'manifest_rows_including_nested_entries': len(results),
        'warning': '此初版仅解包/预览；不会回封资源，不会修改 DATA0.DAT 或 ISO。'
    }
    (out / 'resource_report.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\n完成。')
    print(f'外层资源复制：{totals["top_level"]}/{len(rows)}')
    print(f'验证并解包 .A：{totals["a_ok"]}；失败并原样保留：{totals["a_failed"]}')
    print(f'RGBA32 PNG 预览：{totals["rgba_png"]}；字库候选 PNG 预览：{totals["font_png"]}')
    print(f'资源清单：{out_manifest}')
    print(f'报告：{out / "resource_report.json"}')
    print('注意：原始资源文件均保留；PNG 位于 _previews，不会覆盖原始文件。')


def main():
    ap = argparse.ArgumentParser(description='DATA0 V2 内部资源递归解包/图片预览（支持已验证的 flag=1 RLE；不回封）')
    sub = ap.add_subparsers(dest='cmd', required=True)
    u = sub.add_parser('unpack', help='复制外层资源并递归解包 .A、生成已知 BIN PNG 预览')
    u.add_argument('--source', required=True, help='现有 DATA0_extracted 目录')
    u.add_argument('--out', required=True, help='新的独立资源工作目录（必须为空或不存在）')
    u.add_argument('--manifest', help='外层 extraction_manifest.csv；默认 source/extraction_manifest.csv')
    u.add_argument('--sai-tool', help='SaiTool.py 路径；默认与 ResourceTool.py 同目录')
    u.add_argument('--max-depth', type=int, default=8, help='容器递归最大深度，默认 8')
    args = ap.parse_args()
    source = Path(args.source).expanduser()
    out = Path(args.out).expanduser()
    manifest = find_manifest(source, Path(args.manifest).expanduser() if args.manifest else None)
    sai_path = Path(args.sai_tool).expanduser() if args.sai_tool else Path(__file__).resolve().with_name('SaiTool.py')
    if args.max_depth < 0 or args.max_depth > 32:
        raise SystemExit('--max-depth 应在 0 到 32 之间')
    run_unpack(source, out, manifest, sai_path, args.max_depth)

if __name__ == '__main__':
    main()
