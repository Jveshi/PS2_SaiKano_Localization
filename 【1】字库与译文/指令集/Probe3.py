import csv, os, re, struct, collections, sys
sys.stdout.reconfigure(errors='replace')
ROOT = sys.argv[1] if len(sys.argv) > 1 else r'S:\SaiKano\拆包工作\DATA0_extracted'
ELF = sys.argv[2] if len(sys.argv) > 2 else r'S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo\SLPM_652.75'
def find_manifest(name='extraction_manifest.csv'):
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.getcwd(), os.path.dirname(here), here):      # 当前文件夹 -> 脚本所在文件夹的上一级 -> 脚本所在文件夹
        p = os.path.join(d, name)
        if os.path.isfile(p): return p
    raise SystemExit('找不到 %s（应放在 指令集 的上一级文件夹，或当前文件夹）' % name)

rows = list(csv.DictReader(open(find_manifest(), encoding='utf-8-sig')))
def P(x): return os.path.join(ROOT, x['output_path'])
def find(name):
    for x in rows:
        if x['name'] == name: return x
def hexdump(b, base=0, w=32):
    for i in range(0, len(b), w):
        print('  %06x: %s' % (base + i, ' '.join('%02x' % c for c in b[i:i + w])))

# ===== A. 用 0x80/0x84/0x88/0x8c 验证"位深/宽/高"假设 =====
print('=== A. BIN 头部：0x80=PSM  0x84=位深  0x88=宽  0x8c=高 ===')
bins = [x for x in rows if x['name'].upper().endswith('.BIN')]
st = collections.Counter(); dims = collections.Counter(); bad = []; comp = []
for x in bins:
    with open(P(x), 'rb') as f: h = f.read(0x800)
    magic, ver, d2, d3, d4, d5 = struct.unpack_from('<6I', h, 0)
    psm, bpp, w, hh = struct.unpack_from('<4I', h, 0x80)
    size = int(x['size']); raw = w * hh * bpp // 8
    st[(psm, bpp, d5)] += 1; dims[(w, hh, bpp)] += 1
    if d5 == 0:
        if raw != size - 2048: bad.append((x['name'], size, w, hh, bpp, raw))
    else:
        comp.append((x['name'], size, w, hh, bpp, d3, d4, raw))
print('(PSM, 位深, 压缩标志) 分布:')
for k, v in sorted(st.items(), key=lambda kv: -kv[1]): print('  psm=%x bpp=%d comp=%d : %d 个' % (k[0], k[1], k[2], v))
print('最常见的 (宽,高,位深):')
for k, v in dims.most_common(12): print('  %s : %d 个' % (k, v))
print('\n未压缩文件中 宽×高×位深/8 != 文件大小-2048 的: %d 个' % len(bad))
for b in bad[:25]: print('  %-28s size=%d w=%d h=%d bpp=%d 理论=%d' % b)
print('\n压缩文件（flag=1）共 %d 个:' % len(comp))
for n, s, w, hh, bpp, d3, d4, raw in comp:
    print('  %-26s size=%-8d %dx%d bpp=%d d3=%d d4=%d  (size-2048)/d3=%.2f  宽高位深字节=%d' % (n, s, w, hh, bpp, d3, d4, (s - 2048) / max(d3, 1), raw))
for key in ['SYSTEM\\CURSOR2.BIN', 'SYSTEM\\MOV_WAKU.BIN', 'BREAK\\MI_NO.BIN']:
    x = find(key)
    if x:
        with open(P(x), 'rb') as f: f.seek(0x800); b = f.read(160)
        print('\n%s 数据区前 160 字节:' % key); hexdump(b, 0x800)

# ===== B. 字库当作一张整图输出 =====
try:
    from PIL import Image
    x = find('SAI_FONT8.BIN')
    d = open(P(x), 'rb').read()
    psm, bpp, w, hh = struct.unpack_from('<4I', d, 0x80)
    pal = []
    for i in range(256):
        r, g, b, a = d[0x400 + i * 4:0x404 + i * 4]; pal += [r, g, b]
    img = Image.frombytes('P', (w, hh), d[0x800:0x800 + w * hh]); img.putpalette(pal)
    img = img.convert('RGB'); os.makedirs('preview', exist_ok=True)
    img.save('preview/font_atlas_full.png')
    for tag, box in [('A', (0, 0, 780, 520)), ('B', (w - 780, 0, w, 520)),
                     ('C', (0, hh - 520, 780, hh)), ('D', (w - 780, hh - 520, w, hh))]:
        img.crop(box).save('preview/font_atlas_%s.png' % tag)
    print('\n字库整图 %dx%d 已输出到 preview\\font_atlas_*.png' % (w, hh))
except Exception as e:
    print('字库预览失败:', e)

# ===== C. ELF 结构 =====
print('\n=== C. ELF ===')
elf = open(ELF, 'rb').read()
e_entry, e_phoff, e_shoff = struct.unpack_from('<III', elf, 0x18)
print('入口=0x%x  phoff=0x%x  shoff=0x%x  文件大小=0x%x' % (e_entry, e_phoff, e_shoff, len(elf)))
print('ELF 内部出现 \\x7fELF 的位置:', [hex(m.start()) for m in re.finditer(b'\x7fELF', elf)][:10])
for off, ln, tip in [(0x204b80, 0x60, '第一段结束处（ELF 尾部数据的开头）'),
                     (0x244dc0, 0xa0, '指针表（0x10 间隔那一带）'),
                     (0x1a5a90, 0x80, '事件标题区'),
                     (0x1bfa90, 0x100, '开场白对白区')]:
    print('\n[%s] 0x%x:' % (tip, off)); hexdump(elf[off:off + ln], off)
