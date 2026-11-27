"""用最终字表一次性重做整张字库（统一字体风格）
用法:
  python FontFinal.py <原字库.BIN> <字体文件> <允许字表_最终.tsv> <输出文件夹> [--size 20] [--gamma 1.0] [--dx 0] [--dy 0] [--index 0] [--keep-orig "字符串"]
做法:
  1) 字表里每个字，按"码"列画进对应的格子（自身格 / 复用日文变体字的格子 / 借用的 ★ 或符号格）；
  1.5) --keep-orig 里列出的字符(半角/全角字母都算)不重画，保持原图；
  2) 其余所有 JIS 里有定义的格子（假名、标点、符号、其余汉字），用同一款字体重画成自己，保持整张字库风格统一；
     字体里没有的字形，保留原图不动；原本就是 ★ 占位、又没分配的格子也不动。
输出(都在输出文件夹里):
  SAI_FONT8.BIN        新字库（大小、头、调色板与原版一致，只改格子内容）
  字库图.png            整张字库图
  字库图_着色.png       同上，但按类型给格子底色（蓝=复用变体格，橙=借用★格，黄=借用符号格，粉=仍是★，灰=不可用）
  字库对照表.tsv        每个格子：序号/列/行/码/原日文字符/现字符/类型
  映射_最终.tsv         给 ElfTool 用的映射（汉字<TAB>日文字符 或 0x码）
"""
import csv, os, struct, sys
from PIL import Image, ImageDraw, ImageFont
sys.stdout.reconfigure(errors='replace')
CELL, COLS, NCELL, USABLE = 22, 85, 5865, 5828          # 5828 起（0xE040~）是引擎不支持的末尾空白格

def code_from_index(n):
    row, col = n // 94 + 1, n % 94 + 1
    j1, j2 = 0x20 + row, 0x20 + col
    s1 = ((j1 - 0x21) >> 1) + (0x81 if j1 <= 0x5E else 0xC1)
    s2 = (j2 + 0x1F + (1 if j2 >= 0x60 else 0)) if j1 % 2 == 1 else j2 + 0x7E
    return bytes([s1, s2])
def index_from_code(b):
    b1, b2 = b
    if b1 >= 0xE0: b1 -= 0x40
    row = (b1 - 0x81) * 2 + 1
    if b2 >= 0x9F: row += 1; col = b2 - 0x9F + 1
    else: col = b2 - 0x40 + 1 - (1 if b2 >= 0x80 else 0)
    return (row - 1) * 94 + (col - 1)
def jis_char(n):
    b = code_from_index(n)
    for enc in ('shift_jis', 'cp932'):            # NEC 13 区(①Ⅰ㈱ 等)不属于 JIS X 0208，但原字库里画有字形，用 cp932 识别
        try: return b.decode(enc)
        except Exception: pass
    return None
def is_nec(n):
    try: code_from_index(n).decode('shift_jis'); return False
    except Exception: pass
    try: code_from_index(n).decode('cp932'); return True
    except Exception: return False

class Font:
    def __init__(self, path, size, index, gamma, dx, dy):
        self.f = ImageFont.truetype(path, size, index=index); self.size, self.gamma, self.dx, self.dy = size, gamma, dx, dy
        self.cmap = None
        try:
            from fontTools.ttLib import TTFont
            tt = TTFont(path, fontNumber=index) if path.lower().endswith(('.ttc', '.otc')) else TTFont(path)
            self.cmap = tt.getBestCmap()
        except Exception: pass
        self.notdef = self.render('\U0010FFFD') if self.cmap is None else None
    def has(self, ch):
        if self.cmap is not None: return ord(ch) in self.cmap
        return self.render(ch) != self.notdef
    def render(self, ch):
        im = Image.new('L', (CELL, CELL), 0); dr = ImageDraw.Draw(im)
        base = int(round((CELL - self.size) / 2.0 + 0.88 * self.size)) + self.dy
        dr.text(((CELL - self.f.getlength(ch)) / 2.0 + self.dx, base), ch, font=self.f, fill=255, anchor='ls')
        return bytes(15 - int(round(15 * (v / 255.0) ** self.gamma)) for v in im.tobytes())

def main(a):
    if len(a) < 4: print(__doc__); return
    src, ttf, table, outdir = a[:4]
    opt = {'--size': 20, '--gamma': 1.0, '--dx': 0, '--dy': 0, '--index': 0, '--keep-orig': ''}
    i = 4
    while i < len(a):
        if a[i] in opt and i + 1 < len(a): opt[a[i]] = (float if a[i] == '--gamma' else str if a[i] == '--keep-orig' else int)(a[i + 1]); i += 2
        else: raise SystemExit('未知参数 ' + a[i])
    for p, what in ((src, '原字库'), (ttf, '字体文件'), (table, '字表')):
        if not os.path.isfile(p): raise SystemExit('找不到%s: %s' % (what, p))
    d = open(src, 'rb').read()
    psm = struct.unpack_from('<I', d, 0x80)[0]; W, H = struct.unpack_from('<2I', d, 0x88)
    if psm != 0x13 or (W, H) != (COLS * CELL + 2, NCELL // COLS * CELL):
        if psm != 0x13: raise SystemExit('这不是字库文件')
    atlas = bytearray(d[0x800:0x800 + W * H]); orig_atlas = bytes(atlas)
    font = Font(ttf, opt['--size'], opt['--index'], opt['--gamma'], opt['--dx'], opt['--dy'])
    # ---- 读字表 ----
    assign = {}; kind = {}; mapping = []
    for r in csv.DictReader(open(table, encoding='utf-8-sig'), delimiter='\t'):
        ch, code, tier, note = r['字'], bytes.fromhex(r['码']), r['档位'], r.get('说明') or r.get('复用的日文字/说明', '')
        n = index_from_code(code)
        if not (0 <= n < USABLE): raise SystemExit('字 %s 的码 %s 超出可用范围' % (ch, r['码']))
        if n in assign: raise SystemExit('格子 %s 被分配了两次: %s 和 %s' % (r['码'], assign[n], ch))
        assign[n] = ch
        if tier == '自身格': kind[n] = '自身格(中文字形重绘)'
        elif tier == '变体格': kind[n] = '复用日文变体字格'; mapping.append((ch, note.replace('复用 ', '').strip()))
        else:
            oc = jis_char(n)
            kind[n] = '借用★格' if oc is None else ('借用日文汉字格' if n // 94 + 1 >= 16 else '借用符号格')
            mapping.append((ch, '0x' + r['码'].upper()))
    keep = set(opt['--keep-orig'])
    def is_kept(ch): return ch in keep or (0xFF01 <= ord(ch) <= 0xFF5E and chr(ord(ch) - 0xFEE0) in keep)   # 全角字母也算
    cache = {}
    def draw(n, ch):
        if ch not in cache: cache[ch] = font.render(ch)
        t = cache[ch]; gx, gy = n % COLS, n // COLS
        for rr in range(CELL):
            o = (gy * CELL + rr) * W + gx * CELL; atlas[o:o + CELL] = t[rr * CELL:(rr + 1) * CELL]
    # ---- 先重画全表，再叠加字表 ----
    skipped = []; redrawn = 0
    for n in range(USABLE):
        if n in assign: continue
        ch = jis_char(n)
        if ch is None: continue                               # ★ 占位格，保持原样
        if is_kept(ch): kind[n] = '保留符号(原图保留)'; continue            # --keep-orig 指定的字符：不重画，保持原图
        if not font.has(ch): skipped.append(ch); kind[n] = '保留原图(字体无此字形)'; continue
        draw(n, ch); redrawn += 1; kind[n] = '保留符号(重绘)' if is_nec(n) else '重绘(同字)'
    for n, ch in assign.items(): draw(n, ch)
    os.makedirs(outdir, exist_ok=True)
    out = d[:0x800] + bytes(atlas) + d[0x800 + W * H:]
    open(os.path.join(outdir, 'SAI_FONT8.BIN'), 'wb').write(out)
    # ---- 图 ----
    pal = Image.frombytes('L', (W, H), bytes(v * 17 for v in atlas))
    pal.convert('RGB').save(os.path.join(outdir, '字库图.png'))
    tint = {'自身格': (255, 255, 255), '复用日文变体字格': (190, 215, 255), '借用★格': (255, 215, 170), '借用符号格': (255, 245, 150),
            '★': (255, 190, 200), '不可用': (190, 190, 190), '重绘': (255, 255, 255), '保留符号': (200, 255, 200), '借用日文汉字格': (220, 190, 255), '保留': (225, 225, 225)}
    def tint_of(n):
        if n >= USABLE: return tint['不可用']
        k = kind.get(n)
        if k is None: return tint['★']
        for key in tint:
            if k.startswith(key): return tint[key]
        return (255, 255, 255)
    rgb = Image.new('RGB', (W, H), (255, 255, 255)); px = rgb.load(); g = pal.load()
    for n in range(NCELL):
        t = tint_of(n); gx, gy = n % COLS, n // COLS
        for yy in range(gy * CELL, gy * CELL + CELL):
            for xx in range(gx * CELL, gx * CELL + CELL):
                v = g[xx, yy]; px[xx, yy] = (t[0] * v // 255, t[1] * v // 255, t[2] * v // 255)
    rgb.save(os.path.join(outdir, '字库图_着色.png'))
    # ---- 对照表 / 映射 ----
    with open(os.path.join(outdir, '字库对照表.tsv'), 'w', encoding='utf-8-sig', newline='') as f:
        f.write('序号\t列\t行\t码\t原日文字符\t现字符\t类型\n')
        for n in range(NCELL):
            oc = jis_char(n) or ('★' if n < USABLE else '(空白)')
            now = assign.get(n) or (jis_char(n) if kind.get(n, '').startswith(('重绘', '保留符号')) else '')
            if n >= USABLE: typ = '不可用(0xE0开头，引擎不支持)'
            else: typ = kind.get(n, '未改动(★占位)')
            f.write('%d\t%d\t%d\t%s\t%s\t%s\t%s\n' % (n, n % COLS, n // COLS, code_from_index(n).hex().upper(), oc, now or '', typ))
    with open(os.path.join(outdir, '映射_最终.tsv'), 'w', encoding='utf-8-sig', newline='') as f:
        f.write('# 汉字<TAB>日文字符 或 0x码（自身格的字不用列）\n')
        for ch, slot in mapping: f.write('%s\t%s\n' % (ch, slot))
    cnt = {}
    for n in range(USABLE):
        k = kind.get(n, '未改动(★占位)'); cnt[k] = cnt.get(k, 0) + 1
    print('字表 %d 字已画入；全表重绘 %d 格；跳过(字体没有) %d 格 %s' % (len(assign), redrawn, len(skipped), ''.join(skipped[:30])))
    for k, v in sorted(cnt.items(), key=lambda kv: -kv[1]): print('  %-24s %d' % (k, v))
    print('已输出到', outdir)
if __name__ == '__main__': main(sys.argv[1:])
