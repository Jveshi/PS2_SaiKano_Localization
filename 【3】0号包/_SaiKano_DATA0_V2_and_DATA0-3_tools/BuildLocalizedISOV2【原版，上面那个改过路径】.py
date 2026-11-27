#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SaiKano localized PNG -> BIN/.A -> DATA0.DAT -> test ISO pipeline.

Defaults match the user's current project paths. Never overwrites source files.
Requires Python 3.10+ and Pillow.
"""
from __future__ import annotations
import argparse, csv, hashlib, json, os, shutil, struct, sys, traceback
from pathlib import Path, PurePosixPath
from collections import defaultdict
from PIL import Image

SEC = 2048
BIN_MAGIC = 0xF743C92A
A_HEADER = 0x40
A_ENTRY_SIZE = 64
DEFAULT_WORK = Path(r"S:\SaiKano\拆包工作\DATA0_V2_preview")
DEFAULT_EXTRACT = Path(r"S:\SaiKano\拆包工作\DATA0_extracted")
DEFAULT_DAT = Path(r"S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo\DATA0.DAT")
DEFAULT_ISO = Path(r"S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo.iso")
DEFAULT_OUT = Path(r"S:\SaiKano\拆包工作\测试镜像_V2")


def u32(b, o): return struct.unpack_from('<I', b, o)[0]
def sha256(b): return hashlib.sha256(b).hexdigest()
def images_visually_equal(a: Path, b: Path) -> bool:
    try:
        with Image.open(a) as ia, Image.open(b) as ib:
            ia.load(); ib.load()
            return ia.size == ib.size and ia.convert('RGBA').tobytes() == ib.convert('RGBA').tobytes()
    except Exception:
        return False
def norm_rel(s): return str(s).replace('\\', '/').strip('/')
def safe_join(root: Path, rel: str) -> Path:
    parts = PurePosixPath(norm_rel(rel)).parts
    if not parts or any(p in ('', '.', '..') for p in parts) or PurePosixPath(norm_rel(rel)).is_absolute():
        raise ValueError(f"不安全的相对路径：{rel!r}")
    return root.joinpath(*parts)
def read_csv(path: Path):
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))
def write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
def log(msg): print(msg, flush=True)


def parse_bin(data: bytes):
    if len(data) < 0x800 or u32(data, 0) != BIN_MAGIC:
        raise ValueError('不是已确认的 BIN 文件（长度/魔数不符）')
    return {'comp': u32(data, 0x14), 'psm': u32(data, 0x80), 'w': u32(data, 0x88), 'h': u32(data, 0x8C)}

def alpha_tables(max_a):
    if max_a > 0x80: return bytes(range(256)), bytes(range(256))
    a2p = bytes(min(255, (a * 255 + 64) // 128) if a <= 0x80 else 255 for a in range(256))
    p2a = bytes((p * 128 + 127) // 255 for p in range(256))
    return a2p, p2a

def image_to_rgba(im, template_pay):
    _, p2a = alpha_tables(max(template_pay[3::4]) if template_pay else 0)
    raw = im.convert('RGBA').tobytes()
    ba = bytearray(raw); ba[3::4] = raw[3::4].translate(p2a)
    return bytes(ba)

def encode_sai_rle(payload: bytes, expected_pixels: int) -> bytes:
    if len(payload) != expected_pixels * 4:
        raise ValueError('RLE 编码输入长度与像素数不符')
    words = struct.unpack('<' + 'I' * expected_pixels, payload)
    out = []
    previous = 0
    i = 0
    while i < len(words):
        value = words[i]
        j = i + 1
        while j < len(words) and words[j] == value:
            j += 1
        run = j - i
        if value == previous:
            out.extend((value, run - 1))
        else:
            out.append(value)
            if run >= 2:
                out.extend((value, run - 2))
        previous = value
        i = j
    return struct.pack('<' + 'I' * len(out), *out)

def decode_sai_rle(payload: bytes, expected_pixels: int) -> bytes:
    """Decode the confirmed flag=1 DWORD RLE stream for round-trip validation."""
    if len(payload) % 4:
        raise ValueError('RLE 数据长度不是 DWORD 对齐')
    words = struct.unpack('<' + 'I' * (len(payload) // 4), payload)
    out = bytearray()
    previous = 0
    i = 0
    while len(out) // 4 < expected_pixels:
        if i >= len(words):
            raise ValueError('RLE 数据提前结束')
        value = words[i]; i += 1
        out.extend(struct.pack('<I', value))
        if value == previous:
            if i >= len(words):
                raise ValueError('RLE 重复标记缺少计数 DWORD')
            count = words[i]; i += 1
            if len(out) // 4 + count > expected_pixels:
                raise ValueError('RLE 重复计数超过目标像素数')
            out.extend(struct.pack('<I', value) * count)
        previous = value
    if i != len(words):
        raise ValueError(f'RLE 解码后有未消费 DWORD：{i}/{len(words)}')
    return bytes(out)


def quantize_rgb(im: Image.Image, step: int) -> Image.Image:
    """Lossy RGB-only fallback; preserve dimensions and alpha exactly."""
    if step <= 1:
        return im.copy()
    rgba = im.convert('RGBA')
    lut = [min(255, ((v + step // 2) // step) * step) for v in range(256)]
    rgb_lut = lut * 3
    channels = rgba.split()
    rgb = Image.merge('RGB', channels[:3]).point(rgb_lut)
    alpha = channels[3]
    rgb.putalpha(alpha)
    return rgb


def png_to_bin(template: bytes, png_path: Path, max_size: int | None = None) -> tuple[bytes, dict]:
    p = parse_bin(template)
    if p['psm'] != 0: raise ValueError(f"非 RGBA32：psm=0x{p['psm']:X}")
    if p['w'] <= 0 or p['h'] <= 0 or p['w'] * p['h'] > 100_000_000:
        raise ValueError('BIN 图像尺寸异常')
    if len(template) < 0x800:
        raise ValueError('BIN 短于 0x800 字节头部')
    info = {'preprocessed': False, 'quantize_step': 1, 'original_encoded_size': None,
            'final_encoded_size': None, 'size_limit': max_size}
    with Image.open(png_path) as source:
        source.load()
        if source.size != (p['w'], p['h']):
            raise ValueError(f"尺寸不符：BIN={p['w']}x{p['h']}，PNG={source.width}x{source.height}")
        if p['comp'] == 0:
            raw = image_to_rgba(source, template[0x800:])
            payload = raw
            if len(template) != 0x800 + p['w'] * p['h'] * 4:
                raise ValueError('未压缩 BIN 像素区长度异常')
        elif p['comp'] == 1:
            # Always try the untouched image first. Only quantize if the encoded
            # resource would exceed its safe limit. Never alter alpha or dimensions.
            candidates = [(1, source.convert('RGBA'))]
            if max_size is not None:
                candidates += [(step, quantize_rgb(source, step)) for step in (2, 4, 8, 16, 32, 64, 128)]
            chosen = None
            for step, candidate in candidates:
                raw_try = image_to_rgba(candidate, template[0x800:])
                payload_try = encode_sai_rle(raw_try, p['w'] * p['h'])
                info['original_encoded_size'] = len(payload_try) if step == 1 else info['original_encoded_size']
                if step == 1 and (max_size is None or 0x800 + len(payload_try) <= max_size):
                    chosen = (step, raw_try, payload_try)
                    break
                if step > 1 and 0x800 + len(payload_try) <= max_size:
                    # Validate candidate by decoding it back to exactly the bytes
                    # that will be encoded; this proves stream integrity, not visual fidelity.
                    if decode_sai_rle(payload_try, p['w'] * p['h']) != raw_try:
                        raise ValueError(f'RLE 往返验证失败（量化等级 {step}）')
                    chosen = (step, raw_try, payload_try)
                    break
            if chosen is None:
                raise ValueError(f'RLE 资源超出安全尺寸上限 {max_size} 字节；RGB 量化至 128 仍无法装入')
            step, raw, payload = chosen
            info.update({'preprocessed': step > 1, 'quantize_step': step,
                         'final_encoded_size': 0x800 + len(payload)})
            if step > 1:
                info['max_rgb_channel_delta'] = step // 2
        else:
            raise ValueError(f"尚不支持的压缩 BIN：flag={p['comp']}")
    if p['comp'] == 0:
        info.update({'original_encoded_size': 0x800 + len(payload), 'final_encoded_size': 0x800 + len(payload)})
    # Preserve all header bytes verbatim. Header fields +0x0C/+0x10 remain unchanged.
    return template[:0x800] + payload, info


def parse_a(data: bytes):
    if len(data) < A_HEADER: raise ValueError('.A 文件短于 0x40 字节')
    n = u32(data, 0); declared = u32(data, 4)
    if n <= 0 or n > 100000: raise ValueError(f'.A 条目数异常：{n}')
    table_end = A_HEADER + A_ENTRY_SIZE*n
    if table_end > len(data): raise ValueError('.A 条目表越界')
    ents=[]
    for i in range(n):
        p=A_HEADER+A_ENTRY_SIZE*i; off=u32(data,p); size=u32(data,p+4); raw=data[p+16:p+64]
        if off < table_end or off+size > len(data) or off+size < off:
            raise ValueError(f'.A 条目 #{i} 越界：off={off}, size={size}, total={len(data)}')
        ents.append((off,size,raw))
    return ents, declared

def pack_a(template: bytes, child_blobs: list[bytes]) -> bytes:
    ents, _ = parse_a(template)
    if len(child_blobs) != len(ents): raise ValueError('.A 子条目数不匹配')
    n=len(ents); pos=A_HEADER+A_ENTRY_SIZE*n; body=bytearray(); table=[]
    for (old_off,old_size,raw),blob in zip(ents,child_blobs):
        table.append((pos+len(body),len(blob),raw))
        body.extend(blob)
        padn=(-len(body))%64
        if len(blob)==old_size:
            body.extend(template[old_off+old_size:old_off+old_size+padn].ljust(padn,b'\0'))
        else:
            body.extend(b'\0'*padn)
    total=pos+len(body)
    head=struct.pack('<II',n,total)+b'\0'*8+(('%4d %d'%(n,total)).encode('ascii')).ljust(48,b'\0')
    tab=b''.join(struct.pack('<II',off,size)+b'\0'*8+raw for off,size,raw in table)
    return head+tab+bytes(body)


def locate_extraction_manifest(extract_root: Path, explicit: Path|None):
    if explicit:
        if not explicit.is_file(): raise FileNotFoundError(f'找不到 extraction manifest：{explicit}')
        return explicit
    candidates=[extract_root/'！脚本结果'/'claude的工作'/'extraction_manifest.csv', extract_root/'extraction_manifest.csv']
    for p in candidates:
        if p.is_file(): return p
    raise FileNotFoundError('找不到 extraction_manifest.csv；请用 --extraction-manifest 指定完整路径')


def load_iso_file_location(iso_path: Path, target_path: str):
    """Return (LBA, byte_size) for ISO9660 file path; no ISO modification here."""
    def read_dir(f,lba,size):
        f.seek(lba*SEC); data=f.read(size); i=0; out=[]
        while i < len(data):
            ln=data[i]
            if ln == 0:
                i=(i//SEC+1)*SEC; continue
            if i+ln>len(data) or ln<34: raise ValueError(f'ISO 目录记录异常，LBA={lba} offset={i}')
            ext=u32(data,i+2); dlen=u32(data,i+10); flags=data[i+25]; nl=data[i+32]
            if 33+nl>ln: raise ValueError('ISO 目录文件名长度越界')
            name=data[i+33:i+33+nl]
            if name not in (b'\x00',b'\x01'):
                out.append((name.decode('ascii','replace').split(';')[0],ext,dlen,flags))
            i+=ln
        return out
    with iso_path.open('rb') as f:
        f.seek(16*SEC); pvd=f.read(SEC)
        if len(pvd)!=SEC or pvd[1:6]!=b'CD001': raise ValueError('不是标准 2048 字节扇区 ISO9660（PVD/CD001 未找到）')
        lba=u32(pvd,158); size=u32(pvd,166)
        parts=[x for x in target_path.replace('\\','/').split('/') if x]
        for k,part in enumerate(parts):
            hits=[e for e in read_dir(f,lba,size) if e[0].upper()==part.upper()]
            if not hits: raise FileNotFoundError(f'ISO 内找不到路径段：{part}')
            _,lba,size,flags=hits[0]
            if k<len(parts)-1 and not (flags&2): raise ValueError(f'ISO 路径中间段不是目录：{part}')
        return lba,size


def patch_data0(dat_path: Path, out_path: Path, extraction_rows, stage_root: Path, extract_root: Path, log_lines):
    if not dat_path.is_file(): raise FileNotFoundError(f'找不到原始 DATA0.DAT：{dat_path}')
    dat_size=dat_path.stat().st_size
    if not extraction_rows: raise ValueError('extraction_manifest.csv 为空')
    required={'record_offset','offset_units','size','output_path'}
    if not required.issubset(extraction_rows[0].keys()): raise ValueError(f'extraction_manifest 缺少字段：{required-set(extraction_rows[0].keys())}')
    # Infer offset and size fields in the 32-byte index using the manifest, as DatTool does.
    with dat_path.open('rb') as f: index=f.read(min(len(extraction_rows)*32, dat_size))
    cand_o=set(range(29)); cand_s=set(range(29))
    for i,r in enumerate(extraction_rows[:40]):
        rec=index[i*32:i*32+32]
        if len(rec)<32: raise ValueError('DATA0.DAT 索引区不足 32 字节/条')
        offv=int(r['offset_units']); sizev=int(r['size'])
        cand_o &= {p for p in range(29) if u32(rec,p)==offv}
        cand_s &= {p for p in range(29) if u32(rec,p)==sizev}
    if len(cand_o)!=1 or len(cand_s)!=1: raise ValueError(f'无法唯一识别 DATA0 索引字段：offset={sorted(cand_o)} size={sorted(cand_s)}')
    po=next(iter(cand_o)); ps=next(iter(cand_s))
    # Validate each row's index record and name field against manifest, using the longest remaining byte run.
    cov=set(range(po,po+4))|set(range(ps,ps+4)); runs=[]; cur=[]
    for p in range(32):
        if p in cov:
            if cur:runs.append(cur);cur=[]
        else:cur.append(p)
    if cur:runs.append(cur)
    run=max(runs,key=len); name_lo,name_hi=run[0],run[-1]+1
    with dat_path.open('rb') as f:
        bad=[]
        for i,r in enumerate(extraction_rows):
            f.seek(i*32); rec=f.read(32)
            try: nm=rec[name_lo:name_hi].split(b'\0')[0].decode('cp932','replace')
            except Exception: nm=''
            if u32(rec,po)!=int(r['offset_units']) or u32(rec,ps)!=int(r['size']) or nm.replace('/','\\').upper()!=r['name'].upper():
                bad.append((i,nm,r.get('name','')))
                if len(bad)>=5: break
    if bad: raise ValueError(f'DATA0 索引与 extraction_manifest 不一致，示例：{bad}')
    offsets=sorted(set(int(r['offset_units'])*SEC for r in extraction_rows))
    offsets.append(((dat_size+SEC-1)//SEC)*SEC)
    nxt={offsets[i]:offsets[i+1] for i in range(len(offsets)-1)}
    jobs=[]
    for i,r in enumerate(extraction_rows):
        rel=norm_rel(r['output_path']); staged=safe_join(stage_root,rel)
        if not staged.is_file(): continue
        new=staged.read_bytes()
        orig=safe_join(extract_root,rel)
        if not orig.is_file(): raise FileNotFoundError(f'缺少原始解包文件：{orig}')
        old=orig.read_bytes()
        if new==old: continue
        off=int(r['offset_units'])*SEC; cap=nxt[off]-off
        if len(new)>cap:
            raise ValueError(f'外层资源超出 DATA0 原槽位，已中止（不会生成 ISO）：{r["name"]} 新大小={len(new)}，槽位={cap}，原大小={len(old)}。请查看脚本目录 preview/BuildLocalizedISO_log.txt 与 BuildLocalizedISO_report.json 中的 BIN/.A 尺寸诊断；原始文件未被覆盖。')
        jobs.append((i,r,off,new,len(old)))
    if not jobs: raise ValueError('没有检测到任何资源变化；为避免生成无变化 ISO，流程已停止。')
    out_path.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(dat_path,out_path)
    with out_path.open('r+b') as f:
        for i,r,off,new,oldsz in jobs:
            f.seek(off); f.write(new)
            if len(new)<oldsz: f.write(b'\0'*(oldsz-len(new)))
            if len(new)!=oldsz: f.seek(i*32+ps); f.write(struct.pack('<I',len(new)))
            msg=f'DATA0 已写入 #{i} {r["name"]}: {oldsz} -> {len(new)} bytes (offset 0x{off:X})'
            log(msg); log_lines.append(msg)
    if out_path.stat().st_size!=dat_size: raise ValueError('补丁 DATA0 大小异常变化')
    return jobs, (po,ps,name_lo,name_hi)


def main():
    ap=argparse.ArgumentParser(description='DATA0 V2：支持普通 RGBA32 与已完成编码往返测试、尚待游戏内验证的 flag=1 RLE 图片回写，递归回封 .A 并生成测试 ISO。')
    ap.add_argument('--work',type=Path,default=DEFAULT_WORK,help='DATA0_V2_preview 根目录（其中包含 _localized_png 与 resource_manifest.csv）')
    ap.add_argument('--extract-root',type=Path,default=DEFAULT_EXTRACT,help='DATA0_extracted 原始解包根目录')
    ap.add_argument('--data0',type=Path,default=DEFAULT_DAT,help='原始 DATA0.DAT')
    ap.add_argument('--iso',type=Path,default=DEFAULT_ISO,help='原始 ISO')
    ap.add_argument('--out-dir',type=Path,default=DEFAULT_OUT,help='输出目录（不会覆盖原始 ISO/DAT）')
    ap.add_argument('--extraction-manifest',type=Path,default=None,help='可选：明确指定 extraction_manifest.csv')
    ap.add_argument('--iso-path',default='DATA0.DAT',help='ISO 内 DATA0 路径，默认 DATA0.DAT')
    args=ap.parse_args()
    work=args.work; localized=work/'_localized_png'; resource_manifest=work/'resource_manifest.csv'
    script_dir=Path(__file__).resolve().parent; diag=script_dir/'preview'
    diag.mkdir(parents=True,exist_ok=True)
    report_path=diag/'BuildLocalizedISO_report.json'; log_path=diag/'BuildLocalizedISO_log.txt'
    lines=[]; report={'status':'STARTED','work':str(work),'localized_png':str(localized),'resource_manifest':str(resource_manifest),
        'extract_root':str(args.extract_root),'data0':str(args.data0),'iso':str(args.iso),'out_dir':str(args.out_dir),
        'skip_paths':['_previews','resource_manifest.csv','resource_report.json'],
        'duplicate_groups':{'GAUGE_CUR.BIN':[706,775],'PARA00.BIN':[1660,1661]},'counts':{},'errors':[]}
    def say(s): log(s); lines.append(s)
    try:
        for p in (work,localized,args.extract_root,resource_manifest,args.data0,args.iso):
            if not p.exists(): raise FileNotFoundError(f'路径不存在：{p}')
        if not localized.is_dir(): raise FileNotFoundError(f'汉化 PNG 目录不存在：{localized}')
        rm=read_csv(resource_manifest)
        em_path=locate_extraction_manifest(args.extract_root,args.extraction_manifest); em=read_csv(em_path)
        report['extraction_manifest']=str(em_path)
        if not rm or not {'work_relpath','preview_relpath','detected_type','parent_container','entry_index'}.issubset(rm[0].keys()):
            raise ValueError('resource_manifest.csv 字段不完整')
        if not em or not {'output_path','offset_units','size','record_offset','name'}.issubset(em[0].keys()):
            raise ValueError('extraction_manifest.csv 字段不完整')
        # Determine each outer DATA0 resource's fixed slot from the next greater offset.
        # Direct outer resources use this limit; nested children conservatively use their
        # original BIN size as the fallback limit so their parent cannot unexpectedly grow.
        dat_size = args.data0.stat().st_size
        unique_offsets = sorted(set(int(r['offset_units']) * SEC for r in em))
        unique_offsets.append(((dat_size + SEC - 1) // SEC) * SEC)
        next_offset = {unique_offsets[i]: unique_offsets[i + 1] for i in range(len(unique_offsets) - 1)}
        outer_limits = {norm_rel(r['output_path']).casefold(): next_offset[int(r['offset_units']) * SEC] - int(r['offset_units']) * SEC for r in em}
        # Map exactly the same relative path as _previews, but rooted at _localized_png.
        preview_map={}
        for r in rm:
            pr=norm_rel(r.get('preview_relpath',''))
            if pr.startswith('_previews/'): pr=pr[len('_previews/'):]
            elif pr=='_previews': pr=''
            if pr: preview_map[pr.casefold()]=r
        localized_pngs=sorted(localized.rglob('*.png'))
        if not localized_pngs: raise ValueError(f'_localized_png 内没有 PNG：{localized}')
        stage= args.out_dir/'_localized_stage'
        if stage.exists(): shutil.rmtree(stage)
        stage.mkdir(parents=True,exist_ok=True)
        changed_bin_rels=set(); skipped_font=0; unchanged=0; converted=0; unmapped=[]; errors=[]; bin_size_diagnostics=[]
        say(f'资源清单：{len(rm)} 行；外层 DATA0 清单：{len(em)} 行；汉化目录 PNG：{len(localized_pngs)} 张')
        say('将仅读取 _localized_png；不会扫描/回封 _previews、resource_manifest.csv 或 resource_report.json。')
        for png in localized_pngs:
            rel=png.relative_to(localized).as_posix()
            row=preview_map.get(rel.casefold())
            if row is None:
                unmapped.append(rel); continue
            typ=row.get('detected_type','')
            if typ=='BIN-8bpp-indexed/font-candidate':
                orig_preview=work/'_previews'/Path(*PurePosixPath(rel).parts)
                if not orig_preview.is_file(): errors.append(f'字库预览缺失：{rel}')
                elif not images_visually_equal(png,orig_preview):
                    errors.append(f'检测到字库预览像素已修改，但本工具尚不回写字库：{rel}')
                else: skipped_font+=1
                continue
            if typ not in ('BIN-RGBA32-image','BIN-RLE-RGBA32-image'):
                # Only known RGBA32 preview rows are eligible for PNG -> BIN conversion.
                errors.append(f'预览类型暂不支持回写：{rel} ({typ})'); continue
            work_rel=norm_rel(row['work_relpath'])
            template_path=safe_join(work,work_rel)
            if not template_path.is_file(): errors.append(f'缺少 BIN 模板：{work_rel}'); continue
            try:
                template=template_path.read_bytes()
                # Direct outer resources get their exact slot limit. Nested children
                # are kept within their original size, a conservative no-growth rule.
                limit = outer_limits.get(work_rel.casefold(), len(template))
                new, prep_info = png_to_bin(template, png, max_size=limit)
                converted+=1
                if prep_info.get('preprocessed'):
                    item={'work_relpath':work_rel,'png':rel,'quantize_step':prep_info['quantize_step'],
                          'max_rgb_channel_delta':prep_info.get('max_rgb_channel_delta'),
                          'original_encoded_size':prep_info.get('original_encoded_size'),
                          'final_encoded_size':prep_info.get('final_encoded_size'),'size_limit':limit,
                          'alpha_preserved':True,'dimensions_preserved':True}
                    report.setdefault('rle_preprocessing',[]).append(item)
                    say(f"RLE 自动预处理：{work_rel}；RGB 量化步长={prep_info['quantize_step']}，单通道最大变化≤{prep_info.get('max_rgb_channel_delta')}；编码尺寸 {prep_info.get('original_encoded_size')} -> {prep_info.get('final_encoded_size')}；上限={limit}")
                if new==template:
                    unchanged+=1
                else:
                    bp=parse_bin(template)
                    diag_bin={'work_relpath':work_rel,'png':rel,'old_size':len(template),'new_size':len(new),
                              'delta':len(new)-len(template),'comp':bp['comp'],'psm':bp['psm'],'width':bp['w'],'height':bp['h'],
                              'old_payload_size':max(0,len(template)-0x800),'new_payload_size':max(0,len(new)-0x800)}
                    bin_size_diagnostics.append(diag_bin)
                    dst=safe_join(stage,work_rel); dst.parent.mkdir(parents=True,exist_ok=True); dst.write_bytes(new)
                    changed_bin_rels.add(work_rel)
            except Exception as e: errors.append(f'{rel}: {type(e).__name__}: {e}')
        if unmapped: errors.append(f'{len(unmapped)} 张 PNG 无法在 resource_manifest.csv 的 preview_relpath 中找到映射；示例：{unmapped[:10]}')
        if errors:
            report['status']='FAILED_PREFLIGHT'; report['errors']=errors; report['counts']={'localized_pngs':len(localized_pngs),'converted_rgba32':converted,'unchanged_rgba32':unchanged,'changed_bins':len(changed_bin_rels),'skipped_unchanged_font':skipped_font,'unmapped_pngs':len(unmapped)}
            write_json(report_path,report); log_path.write_text('\n'.join(lines+['ERROR: '+e for e in errors]),encoding='utf-8')
            raise RuntimeError('PNG 预检失败；未生成 DATA0/ISO。请查看报告：'+str(report_path)+'\n'+'\n'.join(errors[:12]))
        report['bin_size_diagnostics']=bin_size_diagnostics
        say(f'PNG 回写预检通过：可处理 RGBA32={converted}，像素未变化={unchanged}，变化 BIN={len(changed_bin_rels)}，未修改字库预览跳过={skipped_font}')
        grew=[d for d in bin_size_diagnostics if d['delta']>0]
        shrank=[d for d in bin_size_diagnostics if d['delta']<0]
        say(f'BIN 尺寸诊断：增长 {len(grew)} 个，缩小 {len(shrank)} 个；净增量 {sum(d['delta'] for d in bin_size_diagnostics):+d} 字节。')
        for d in sorted(grew,key=lambda x:x['delta'],reverse=True)[:30]:
            say(f"  BIN 增长 +{d['delta']}：{d['work_relpath']}；{d['width']}x{d['height']} comp={d['comp']}；payload {d['old_payload_size']} -> {d['new_payload_size']}；PNG={d['png']}")
        if not changed_bin_rels: raise ValueError('没有检测到图像像素变化；请确认已编辑并保存汉化 PNG。')
        # Find all ancestor A containers of changed files, using resource_manifest parent relationships.
        rows_by_work={norm_rel(r.get('work_relpath','')).casefold():r for r in rm if r.get('work_relpath')}
        containers_to_repack=set()
        for rel in list(changed_bin_rels):
            row=rows_by_work.get(rel.casefold())
            seen=set()
            while row and row.get('parent_container','').strip():
                parent=norm_rel(row['parent_container'])
                if parent.casefold() in seen: raise ValueError(f'.A 父容器链循环：{rel} -> {parent}')
                seen.add(parent.casefold()); containers_to_repack.add(parent)
                row=rows_by_work.get(parent.casefold())
        # Build a direct-child lookup by parent_container and entry_index. This preserves duplicate names by entry ID.
        children=defaultdict(dict)
        for r in rm:
            parent=norm_rel(r.get('parent_container',''))
            idx=str(r.get('entry_index','')).strip()
            if parent and idx.isdigit(): children[parent.casefold()][int(idx)]=r
        depth_by_container={}
        for r in rm:
            wr=norm_rel(r.get('work_relpath',''))
            if wr.casefold() in {x.casefold() for x in containers_to_repack}:
                try: depth_by_container[wr.casefold()]=int(r.get('depth') or 0)
                except ValueError: depth_by_container[wr.casefold()]=0
        # Bottom-up: deepest A first, so a rebuilt child A is available to its parent.
        container_paths=[]
        for c in containers_to_repack:
            row=rows_by_work.get(c.casefold())
            depth=int(row.get('depth') or 0) if row else c.count('/')
            container_paths.append((depth,c))
        repacked=0
        a_diagnostics=[]
        for _,arel in sorted(container_paths,key=lambda x:(-x[0],x[1].casefold())):
            tpl_path=safe_join(work,arel)
            if not tpl_path.is_file(): raise FileNotFoundError(f'.A 模板不存在：{arel}')
            tpl=tpl_path.read_bytes(); ents,_=parse_a(tpl)
            child_rows=children.get(arel.casefold(),{})
            blobs=[]; child_deltas=[]
            for i,(off,sz,rawname) in enumerate(ents):
                cr=child_rows.get(i)
                if cr is None: raise ValueError(f'.A 子条目无法与 resource_manifest 对齐：{arel} entry #{i}')
                child_rel=norm_rel(cr['work_relpath'])
                staged_child=safe_join(stage,child_rel)
                original_child=safe_join(work,child_rel)
                if staged_child.is_file(): blob=staged_child.read_bytes()
                elif original_child.is_file(): blob=original_child.read_bytes()
                else: raise FileNotFoundError(f'.A 子文件缺失：{child_rel} (parent={arel}, index={i})')
                blobs.append(blob)
                if len(blob)!=sz:
                    child_deltas.append({'entry_index':i,'path':child_rel,'old_size':sz,'new_size':len(blob),'delta':len(blob)-sz})
            rebuilt=pack_a(tpl,blobs)
            diag={'path':arel,'old_size':len(tpl),'new_size':len(rebuilt),'delta':len(rebuilt)-len(tpl),
                  'entry_count':len(ents),'changed_child_sizes':child_deltas}
            a_diagnostics.append(diag)
            if rebuilt!=tpl:
                dst=safe_join(stage,arel); dst.parent.mkdir(parents=True,exist_ok=True); dst.write_bytes(rebuilt); repacked+=1
        report['a_container_diagnostics']=a_diagnostics
        for d in a_diagnostics:
            if d['delta'] or d['changed_child_sizes']:
                say(f".A 尺寸诊断：{d['path']} {d['old_size']} -> {d['new_size']} bytes ({d['delta']:+d}); 子条目尺寸变化={len(d['changed_child_sizes'])}")
                for ch in d['changed_child_sizes'][:8]:
                    say(f"  entry #{ch['entry_index']} {ch['path']}: {ch['old_size']} -> {ch['new_size']} ({ch['delta']:+d})")
        say(f'.A 递归回封：需要检查 {len(containers_to_repack)} 个祖先容器，实际内容变化并写入 {repacked} 个 .A。')
        # Guard duplicate outer entries explicitly: distinct manifest rows and distinct paths/offsets must remain distinct.
        outer_by_name=defaultdict(list)
        for i,r in enumerate(em): outer_by_name[r['name'].upper()].append((i,norm_rel(r['output_path']),int(r['offset_units']),int(r['size'])))
        for dupname, expected in [('GAUGE_CUR.BIN',2),('PARA00.BIN',2)]:
            hits=outer_by_name.get(dupname,[])
            if len(hits)!=expected or len({x[1].casefold() for x in hits})!=expected or len({x[2] for x in hits})!=expected:
                raise ValueError(f'重复条目安全检查失败：{dupname} 期望 {expected} 个不同路径/偏移，实际 {hits}')
            say(f'重复条目检查通过：{dupname}: '+ '; '.join(f'#{i} {p} offset={off*SEC} size={sz}' for i,p,off,sz in hits))
        patched_dat=args.out_dir/'DATA0_汉化图片测试.DAT'
        jobs,layout=patch_data0(args.data0,patched_dat,em,stage,args.extract_root,lines)
        say(f'DATA0 索引布局确认：offset 字段 +{layout[0]}，size 字段 +{layout[1]}，名称字段 +{layout[2]}~+{layout[3]-1}')
        # Verify ISO location and unchanged-size requirement before copying the ISO.
        lba,iso_file_size=load_iso_file_location(args.iso,args.iso_path)
        if iso_file_size!=args.data0.stat().st_size:
            raise ValueError(f'ISO 内 DATA0 大小 {iso_file_size} 与本地原始 DATA0 大小 {args.data0.stat().st_size} 不一致；停止回封。')
        if patched_dat.stat().st_size!=iso_file_size: raise ValueError('补丁 DATA0 大小与 ISO 内 DATA0 不同，无法原位替换')
        out_iso=args.out_dir/'Saishuu Heiki Kanojo_汉化图片测试.iso'
        out_iso.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(args.iso,out_iso)
        with out_iso.open('r+b') as f, patched_dat.open('rb') as g:
            f.seek(lba*SEC); shutil.copyfileobj(g,f,length=1024*1024)
        # Verify patched DATA0 bytes in final ISO exactly match the generated DATA0.
        with out_iso.open('rb') as f, patched_dat.open('rb') as g:
            f.seek(lba*SEC); h1=hashlib.sha256(); h2=hashlib.sha256(); remaining=iso_file_size
            while remaining:
                n=min(1024*1024,remaining); a=f.read(n); b=g.read(n)
                if len(a)!=n or len(b)!=n or a!=b: raise ValueError('最终 ISO 内 DATA0 校验失败（字节不一致）')
                h1.update(a); h2.update(b); remaining-=n
        if out_iso.stat().st_size!=args.iso.stat().st_size: raise ValueError('最终 ISO 文件大小与原始 ISO 不一致')
        say(f'最终 ISO 已生成并验证：{out_iso}')
        say(f'ISO 内 DATA0 LBA={lba}，大小={iso_file_size}；SHA256={h1.hexdigest()}')
        report.update({'status':'SUCCESS','output_data0':str(patched_dat),'output_iso':str(out_iso),'iso_data0_lba':lba,'iso_data0_size':iso_file_size,
            'iso_data0_sha256':h1.hexdigest(),'original_iso_size':args.iso.stat().st_size,'output_iso_size':out_iso.stat().st_size,
            'counts':{'localized_pngs':len(localized_pngs),'converted_rgba32':converted,'unchanged_rgba32':unchanged,'changed_bins':len(changed_bin_rels),
                'ancestor_A_checked':len(containers_to_repack),'A_repacked':repacked,'outer_DATA0_entries_patched':len(jobs),'skipped_unchanged_font':skipped_font,'unmapped_pngs':len(unmapped),'rle_preprocessed':len(report.get('rle_preprocessing',[]))},
            'duplicate_entries_checked':{'GAUGE_CUR.BIN':outer_by_name['GAUGE_CUR.BIN'],'PARA00.BIN':outer_by_name['PARA00.BIN']},'errors':[]})
        write_json(report_path,report)
        say('报告：'+str(report_path)); say('日志：'+str(log_path))
    except Exception as e:
        if report.get('status') not in ('FAILED_PREFLIGHT',):
            report['status']='FAILED'; report['errors'].append(f'{type(e).__name__}: {e}')
            try: write_json(report_path,report)
            except Exception: pass
        lines.append(f'ERROR: {type(e).__name__}: {e}')
        try: log_path.write_text('\n'.join(lines),encoding='utf-8')
        except Exception: pass
        log(f'\n失败：{type(e).__name__}: {e}')
        log(f'报告：{report_path}')
        sys.exit(2)
    log_path.write_text('\n'.join(lines),encoding='utf-8')
    log('全部完成。请在 PCSX2 中测试输出 ISO；原始 ISO 与 DATA0.DAT 未被覆盖。')

if __name__=='__main__': main()
