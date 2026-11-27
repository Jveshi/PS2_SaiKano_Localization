import csv, os, struct, collections, sys
sys.stdout.reconfigure(errors="replace")
ROOT = sys.argv[1] if len(sys.argv) > 1 else r'S:\SaiKano\拆包工作\DATA0_extracted'
def find_manifest(name='extraction_manifest.csv'):
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.getcwd(), os.path.dirname(here), here):      # 当前文件夹 -> 脚本所在文件夹的上一级 -> 脚本所在文件夹
        p = os.path.join(d, name)
        if os.path.isfile(p): return p
    raise SystemExit('找不到 %s（应放在 指令集 的上一级文件夹，或当前文件夹）' % name)

rows = list(csv.DictReader(open(find_manifest(), encoding='utf-8-sig')))
def P(x): return os.path.join(ROOT, x['output_path'])
def hexs(b): return ' '.join('%02x' % c for c in b)
MAGIC = b'\x2a\xc9\x43\xf7'
bins = [x for x in rows if x['name'].upper().endswith('.BIN')]

# ===== 1. BIN 头部 64~2047 字节有没有非零内容（宽高会不会藏在这里）=====
print('=== 1. BIN 头部 0x40~0x7ff 的非零字节 ===')
nz = collections.Counter(); smp = {}; special = []
for x in bins:
    with open(P(x), 'rb') as f: h = f.read(2048)
    if len(h) < 2048: continue
    if h[64:].strip(b'\0'):
        for i in range(64, 2048):
            if h[i]:
                nz[i] += 1; smp.setdefault(i, (x['name'], h[i]))
    d = struct.unpack('<6I', h[:24])
    if d[2] or d[5] or d[3] != int(x['size']) - 2048 or d[3] != d[4]:
        special.append((x['name'], int(x['size']), d))
if nz:
    for i in sorted(nz)[:40]: print('  偏移 0x%x: %d 个文件非零，例 %s = %02x' % (i, nz[i], smp[i][0], smp[i][1]))
    print('  共 %d 个非零位置' % len(nz))
else:
    print('  所有 BIN 的 0x40~0x7ff 全为 0 -> 宽高不在文件头里')
print('\n--- 头部字段异常的文件（d2≠0 或 d5≠0 或 d3≠size-2048 或 d3≠d4）%d 个 ---' % len(special))
for n, s, d in special[:70]:
    print('  %-28s size=%-8d d2=%x d3=%x d4=%x d5=%x' % (n, s, d[2], d[3], d[4], d[5]))

# ===== 2. .A 容器：BIN 魔数出现位置 vs 条目数 =====
print('\n=== 2. .A 里的 BIN 魔数个数 vs 头部条目数 ===')
for x in rows:
    if not x['name'].upper().endswith('.A'): continue
    data = open(P(x), 'rb').read()
    n = struct.unpack('<I', data[:4])[0]
    offs = []; p = data.find(MAGIC)
    while p >= 0:
        offs.append(p); p = data.find(MAGIC, p + 1)
    print('%-22s 条目数=%-4d 魔数个数=%-4d 前5个偏移=%s' % (x['name'], n, len(offs), offs[:5]))
for key in ['MINI02\\M2_ROU01.A', 'MINI02\\M2_ITEM.A', 'SCOM_MESS.A']:
    for x in rows:
        if x['name'] == key:
            print('\n', key, '前 192 字节:')
            b = open(P(x), 'rb').read(192)
            for i in range(0, 192, 32): print('  %04x: %s' % (i, hexs(b[i:i + 32])))

# ===== 3. 生成预览 PNG（需要 pip install pillow）=====
try:
    from PIL import Image
except ImportError:
    print('\n未安装 Pillow，跳过预览。请先 pip install pillow'); sys.exit()
os.makedirs('preview', exist_ok=True)
def find(name):
    for x in rows:
        if x['name'] == name: return x
def load_rgba(x, w, h):
    raw = open(P(x), 'rb').read()[2048:2048 + w * h * 4]
    img = Image.frombytes('RGBA', (w, h), raw)
    r, g, b, a = img.split()
    a = a.point(lambda v: min(255, v * 2))        # PS2 的 alpha 最大值约为 0x80
    img = Image.merge('RGBA', (r, g, b, a))
    bg = Image.new('RGBA', (w, h), (110, 110, 110, 255)); bg.alpha_composite(img)
    return bg.convert('RGB')
for name, w, h in [('BG\\BG1_1.BIN', 640, 448), ('SYSTEM\\SYSMESS1.BIN', 512, 512)]:
    x = find(name)
    if x: load_rgba(x, w, h).save('preview/' + name.replace('\\', '_') + '.png')
for name in ['NAME\\NAME_01.BIN', 'STATUS\\CR_NAME1.BIN', 'TITLE\\TIT_MN01.BIN', 'SPOT\\SPOT_01.BIN']:
    x = find(name)
    if not x: continue
    npx = (int(x['size']) - 2048) // 4
    cands = [w for w in range(16, 800) if npx % w == 0 and 2 <= w / (npx // w) <= 16][:10]
    print(name, '像素数', npx, '候选宽度', cands)
    for w in cands:
        load_rgba(x, w, npx // w).save('preview/%s_w%d.png' % (name.replace('\\', '_'), w))

# ===== 4. 字库：几种假设各画两张字形表 =====
x = find('SAI_FONT8.BIN')
if x:
    fd = open(P(x), 'rb').read()[2048:]
    base = fd[0]
    def sheet(gw, gh, bpp, order, start, tag):
        gsz = gw * gh * bpp // 8
        cols = rows_ = 16
        img = Image.new('L', (cols * (gw + 1), rows_ * (gh + 1)), 60)
        mx = max(1, max(fd[start * gsz:(start + 256) * gsz]))
        for gi in range(256):
            g = fd[(start + gi) * gsz:(start + gi + 1) * gsz]
            if bpp == 4:
                px = []
                for b in g: px += [b & 15, b >> 4] if order == 'lo' else [b >> 4, b & 15]
                px = [v * 17 for v in px]
            else:
                px = [min(255, v * 255 // mx) for v in g]
            tile = Image.new('L', (gw, gh)); tile.putdata(px[:gw * gh])
            img.paste(tile, ((gi % cols) * (gw + 1), (gi // cols) * (gh + 1)))
        img.resize((img.width * 2, img.height * 2), Image.NEAREST).save('preview/font_%s_%d.png' % (tag, start))
    for gw, gh, bpp, order, tag in [(24, 24, 4, 'lo', '4bpp24x24lo'), (24, 24, 4, 'hi', '4bpp24x24hi'),
                                    (12, 24, 8, '', '8bpp12x24'), (16, 18, 8, '', '8bpp16x18')]:
        gsz = gw * gh * bpp // 8
        first = next((i for i in range(len(fd) // gsz) if any(b != base for b in fd[i * gsz:(i + 1) * gsz])), 0)
        for st in (first, 3000):
            if (st + 256) * gsz <= len(fd): sheet(gw, gh, bpp, order, st, tag)
print('\n预览图已写入 preview 文件夹')
