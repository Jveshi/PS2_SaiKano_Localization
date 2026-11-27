#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Conservative inventory scanner for extracted DATA0/DATA1/DATA2/DATA3 trees.
Never modifies inputs. It inventories files, common signatures, known SaiKano BIN
headers and media signatures; unknown data is preserved and reported, not decoded.
"""
import argparse, csv, hashlib, json, struct
from pathlib import Path

MAGIC = 0xF743C92A
def sha256(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for b in iter(lambda:f.read(1024*1024), b''): h.update(b)
    return h.hexdigest()
def classify(p, head, size):
    ext=p.suffix.lower()
    tags=[]
    if len(head)>=4 and struct.unpack_from('<I',head)[0]==MAGIC:
        tags.append('SaiKano_BIN_magic')
        if len(head)>=0x90:
            comp=struct.unpack_from('<I',head,0x14)[0]
            psm=struct.unpack_from('<I',head,0x80)[0]
            w=struct.unpack_from('<I',head,0x88)[0]
            h=struct.unpack_from('<I',head,0x8c)[0]
            tags.append(f'header_comp={comp};psm=0x{psm:X};wh={w}x{h}')
            if comp==0 and psm==0 and w>0 and h>0 and size==0x800+w*h*4: tags.append('confirmed_RGBA32_candidate')
            elif comp==1 and psm==0 and w>0 and h>0: tags.append('RLE_candidate_requires_decode_validation')
            else: tags.append('BIN_header_needs_handler')
    if head.startswith(b'\x00\x00\x01\xBA'): tags.append('MPEG_program_stream_pack_start')
    if b'\x00\x00\x01\xb3' in head[:65536]: tags.append('MPEG_video_sequence_header_candidate')
    if head.startswith(b'\x00\x00\x01\xb9'): tags.append('MPEG_program_end_code')
    if head.startswith(b'RIFF'): tags.append('RIFF_container')
    if head.startswith(b'OggS'): tags.append('Ogg_container')
    if head.startswith(b'\x1aE\xdf\xa3'): tags.append('Matroska_EBML')
    if head.startswith(b'PK\x03\x04'): tags.append('ZIP_container')
    if ext in ('.pss','.m2v','.mpg','.mpeg','.str'): tags.append('media_extension_candidate')
    if ext=='.a': tags.append('A_container_candidate')
    if not tags: tags.append('unknown_preserve_raw')
    return '|'.join(tags)
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--roots', nargs='+', required=True, help='例如 DATA0_extracted DATA1_extracted DATA2_extracted DATA3_extracted')
    ap.add_argument('--out', required=True, help='输出 CSV 路径')
    args=ap.parse_args()
    rows=[]
    for root_s in args.roots:
        root=Path(root_s)
        if not root.is_dir():
            print(f'警告：目录不存在，跳过：{root}')
            continue
        for p in sorted(x for x in root.rglob('*') if x.is_file()):
            try:
                size=p.stat().st_size
                with p.open('rb') as f: head=f.read(min(65536,size))
                rows.append({'package_root':str(root),'relative_path':p.relative_to(root).as_posix(),
                    'extension':p.suffix.lower(),'size_bytes':size,'sha256':sha256(p),
                    'signature_classification':classify(p,head,size),'status':'INVENTORIED'})
            except Exception as e:
                rows.append({'package_root':str(root),'relative_path':str(p),'extension':p.suffix.lower(),
                    'size_bytes':'','sha256':'','signature_classification':'unreadable','status':f'ERROR: {e}'})
    out=Path(args.out); out.parent.mkdir(parents=True,exist_ok=True)
    fields=['package_root','relative_path','extension','size_bytes','sha256','signature_classification','status']
    with out.open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(rows)
    summary={'roots':args.roots,'files':len(rows),'classified':sum(r['status']=='INVENTORIED' for r in rows),
             'unknown_or_unhandled':sum('unknown_preserve_raw' in r['signature_classification'] or 'needs_handler' in r['signature_classification'] or 'requires_decode_validation' in r['signature_classification'] for r in rows),
             'warning':'仅做签名/头部清点；不等于完成格式解码，不修改任何输入。'}
    out.with_suffix('.summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(summary,ensure_ascii=False,indent=2))
if __name__=='__main__': main()
