import csv, os, struct, sys, collections
from PIL import Image
sys.stdout.reconfigure(errors='replace')
ROOT = sys.argv[1] if len(sys.argv) > 1 else r'S:\SaiKano\拆包工作\DATA0_extracted'
def find_manifest(name='extraction_manifest.csv'):
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.getcwd(), os.path.dirname(here), here):      # 当前文件夹 -> 脚本所在文件夹的上一级 -> 脚本所在文件夹
        p = os.path.join(d, name)
        if os.path.isfile(p): return p
    raise SystemExit('找不到 %s（应放在 指令集 的上一级文件夹，或当前文件夹）' % name)

rows = list(csv.DictReader(open(find_manifest(), encoding='utf-8-sig')))
x = [r for r in rows if r['name'] == 'SAI_FONT8.BIN'][0]
d = open(os.path.join(ROOT, x['output_path']), 'rb').read()
W, H = struct.unpack_from('<2I', d, 0x88)
pix = d[0x800:0x800 + W * H]
pal = []
for i in range(256): pal += list(d[0x400 + i * 4:0x403 + i * 4])
atlas = Image.frombytes('P', (W, H), pix); atlas.putpalette(pal)
bg = pix[0]
print('字库图 %dx%d，背景索引=%d' % (W, H, bg))

# ---- 1. 用 ★ 占位格的重复来找格子尺寸 ----
def score(cw, ch):
    cols, rws = W // cw, H // ch
    c = collections.Counter()
    for j in range(rws):
        for i in range(cols):
            t = atlas.crop((i * cw, j * ch, (i + 1) * cw, (j + 1) * ch)).tobytes()
            if t.count(bg) != len(t): c[t] += 1
    return (c.most_common(1)[0][1] if c else 0), cols, rws
res = []
for cw in range(18, 27):
    for ch in range(18, 27):
        s, cols, rws = score(cw, ch)
        res.append((s, cw, ch, cols, rws))
res.sort(reverse=True)
print('\n候选格子尺寸（分数 = 最常见的非空白格重复次数，越高越像）:')
for s, cw, ch, cols, rws in res[:6]: print('  %dx%d  分数=%d  每行%d格 共%d行' % (cw, ch, s, cols, rws))
_, CW, CH, COLS, RWS = res[0]

# ---- 2. 假设“按 JIS 区点顺序平铺”，画测试字验证 ----
def sjis_index(chr_):
    b1, b2 = chr_.encode('cp932')
    if b1 >= 0xE0: b1 -= 0x40
    row = (b1 - 0x81) * 2 + 1
    if b2 >= 0x9F: row += 1; col = b2 - 0x9F + 1
    else: col = b2 - 0x40 + 1 - (1 if b2 >= 0x80 else 0)
    return (row - 1) * 94 + (col - 1), row, col
test = '彼女あいうえお亜愛日本語ぼくちせ最終兵器'
os.makedirs('preview', exist_ok=True)
for (s, cw, ch, cols, rws) in res[:2]:
    sheet = Image.new('RGB', (len(test) * (cw + 4), ch + 4), (200, 60, 60))
    for k, c in enumerate(test):
        idx, row, col = sjis_index(c)
        gx, gy = idx % cols, idx // cols
        tile = atlas.crop((gx * cw, gy * ch, (gx + 1) * cw, (gy + 1) * ch)).convert('RGB')
        sheet.paste(tile, (k * (cw + 4) + 2, 2))
    sheet = sheet.resize((sheet.width * 3, sheet.height * 3), Image.NEAREST)
    sheet.save('preview/font_test_%dx%d.png' % (cw, ch))
    print('已输出 preview\\font_test_%dx%d.png （期望依次显示：%s）' % (cw, ch, test))
