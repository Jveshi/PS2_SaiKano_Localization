"""字体试排：按游戏字库的方式（22×22 格、16 级灰度）渲染一句话，几款字体排在一起对比
用法:
  python FontPreview.py <字体1> <字体2> ... [--text "要试排的句子"] [--size 20] [--gamma 1.0] [--align baseline|bbox] [--dx 0] [--dy 0] [--ref 原字库.BIN] [--out 预览.png]
字体写法: 路径 或 路径#索引（.ttc 里的第几个字体，默认 0），例如  "C:\\Windows\\Fonts\\simsun.ttc#0"
--ref 给出原字库时，第一行会用原游戏字库画一行日文，方便对比笔画粗细和风格
"""
import os, struct, sys
from PIL import Image, ImageDraw, ImageFont
sys.stdout.reconfigure(errors='replace')
CELL = 22
DEF_TEXT = '我和她上的高中，就在这条长长的坡道尽头。登上去，就能俯瞰日本海。试验库一鬱驚魔懂'
REF_TEXT = 'ぼくと彼女の通う高校は、この長い坂の終わりにある'

def kuten_index(ch):
    b1, b2 = ch.encode('cp932')[:2]
    if b1 >= 0xE0: b1 -= 0x40
    row = (b1 - 0x81) * 2 + 1
    if b2 >= 0x9F: row += 1; col = b2 - 0x9F + 1
    else: col = b2 - 0x40 + 1 - (1 if b2 >= 0x80 else 0)
    return (row - 1) * 94 + (col - 1)

def render_cell(ch, font, gamma, size=20, align='baseline', dx=0, dy=0):
    im = Image.new('L', (CELL, CELL), 0); dr = ImageDraw.Draw(im)
    if align == 'bbox':
        bb = dr.textbbox((0, 0), ch, font=font)
        dr.text(((CELL - (bb[2] - bb[0])) // 2 - bb[0] + dx, (CELL - (bb[3] - bb[1])) // 2 - bb[1] + dy), ch, font=font, fill=255)
    else:
        base = int(round((CELL - size) / 2.0 + 0.88 * size)) + dy
        dr.text(((CELL - font.getlength(ch)) / 2.0 + dx, base), ch, font=font, fill=255, anchor='ls')
    return bytes(15 - int(round(15 * (v / 255.0) ** gamma)) for v in im.tobytes())     # 与 FontBuild 相同的 16 级量化

def line_image(cells):
    img = Image.new('L', (len(cells) * CELL, CELL), 255)
    for k, idx in enumerate(cells): img.paste(Image.frombytes('L', (CELL, CELL), bytes(v * 17 for v in idx)), (k * CELL, 0))
    return img

def main(a):
    fonts, text, size, gamma, ref, out, align, dx, dy = [], DEF_TEXT, 20, 1.0, None, '字体试排.png', 'baseline', 0, 0
    i = 0
    while i < len(a):
        if a[i] == '--text': text = a[i + 1]; i += 2
        elif a[i] == '--size': size = int(a[i + 1]); i += 2
        elif a[i] == '--gamma': gamma = float(a[i + 1]); i += 2
        elif a[i] == '--ref': ref = a[i + 1]; i += 2
        elif a[i] == '--align': align = a[i + 1]; i += 2
        elif a[i] == '--dx': dx = int(a[i + 1]); i += 2
        elif a[i] == '--dy': dy = int(a[i + 1]); i += 2
        elif a[i] == '--out': out = a[i + 1]; i += 2
        else: fonts.append(a[i]); i += 1
    if not fonts and not ref: print(__doc__); return
    rows = []
    if ref:
        d = open(ref, 'rb').read(); W, H = struct.unpack_from('<2I', d, 0x88); atlas = d[0x800:0x800 + W * H]; cols = W // CELL
        cells = []
        for ch in REF_TEXT:
            n = kuten_index(ch); gx, gy = n % cols, n // cols
            cells.append(b''.join(atlas[(gy * CELL + r) * W + gx * CELL:(gy * CELL + r) * W + gx * CELL + CELL] for r in range(CELL)))
        rows.append(('REF', line_image(cells))); print('REF = 原游戏字库画的日文（第一行）')
    for n, spec in enumerate(fonts, 1):
        path, _, idx = spec.partition('#')
        if not os.path.isfile(path): print('找不到字体文件:', path); continue
        f = ImageFont.truetype(path, size, index=int(idx or 0))
        rows.append((str(n), line_image([render_cell(c, f, gamma, size, align, dx, dy) for c in text]))); print('%d = %s (索引 %s)' % (n, path, idx or 0))
    ZOOM = 2; label_w = 60
    width = max(r[1].width for r in rows) * ZOOM + label_w
    sheet = Image.new('L', (width, len(rows) * (CELL * ZOOM + 8) + 8), 235); dr = ImageDraw.Draw(sheet)
    for k, (lab, im) in enumerate(rows):
        y = 8 + k * (CELL * ZOOM + 8)
        dr.text((6, y + 14), lab, fill=0)
        sheet.paste(im.resize((im.width * ZOOM, im.height * ZOOM), Image.NEAREST), (label_w, y))
    sheet.save(out); print('已输出', out)
if __name__ == '__main__': main(sys.argv[1:])
