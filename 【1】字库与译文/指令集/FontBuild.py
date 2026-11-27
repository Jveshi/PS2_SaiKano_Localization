"""字库造字：把汉字画进"被借用"的日文汉字格子（只改格子内容，文件大小不变）
用法:
  python FontBuild.py sample <映射.tsv路径> [engine|engine2]   生成测试映射文件；engine=引擎测试1（一级/二级/三处★），engine2=引擎测试2（其余★区段+末尾空白格）
  python FontBuild.py <原字库.BIN> <字体文件> <映射.tsv> <输出.BIN> [--size 20] [--dx 0] [--dy 0] [--index 0] [--gamma 1.0] [--align baseline|bbox]
映射.tsv 每行: 汉字<TAB>借用的格子   （# 开头为注释）
  借用的格子可以写日文汉字(如 唖)，也可以直接写 Shift-JIS 码(如 0x8540，用来借 ★ 占位格)
  例: 这<TAB>唖     表示把"这"画进"唖"的格子；译文里用到"这"时，ELF 里写的是"唖"的 Shift-JIS 码
--gamma: 小于 1 笔画变粗变深(如 0.8)，大于 1 变细；用来贴近原字库的笔画粗细
字体文件: 如 C:\\Windows\\Fonts\\msyh.ttc（微软雅黑）、simsun.ttc（宋体）、simhei.ttf（黑体）；.ttc 可用 --index 选字体
"""
import os, re, struct, sys
from PIL import Image, ImageDraw, ImageFont
sys.stdout.reconfigure(errors='replace')
CELL = 22

def slot_bytes(slot):
    """格子的写法: 单个日文字符(如 唖)，或直接写 Shift-JIS 码 0x8540（用于 JIS 里没有定义的 ★ 格）"""
    if re.fullmatch(r'0[xX][0-9A-Fa-f]{4}', slot): return bytes.fromhex(slot[2:])
    b = slot.encode('cp932')
    if len(b) != 2: raise ValueError('不是双字节字符: ' + slot)
    return b

def code_index(b):
    b1, b2 = b
    if b1 >= 0xE0: raise ValueError('0x%02X%02X：引擎不支持 0xE0 开头的码（实机测试显示为白块），只能用 0x81~0x9F 开头的码' % (b1, b2))
    if not (0x81 <= b1 <= 0x9F and 0x40 <= b2 <= 0xFC and b2 != 0x7F):
        raise ValueError('不是合法的 Shift-JIS 双字节码: %02X%02X' % (b1, b2))
    if b1 >= 0xE0: b1 -= 0x40
    row = (b1 - 0x81) * 2 + 1
    if b2 >= 0x9F: row += 1; col = b2 - 0x9F + 1
    else: col = b2 - 0x40 + 1 - (1 if b2 >= 0x80 else 0)
    return (row - 1) * 94 + (col - 1)

def load_map(path):
    m = []
    for ln in open(path, encoding='utf-8-sig'):
        ln = ln.rstrip('\r\n')
        if not ln.strip() or ln.startswith('#'): continue
        p = ln.split('\t') if '\t' in ln else ln.split()
        if len(p) < 2 or len(p[0]) != 1 or not (len(p[1]) == 1 or re.fullmatch(r'0[xX][0-9A-Fa-f]{4}', p[1].strip())): raise SystemExit('映射行格式不对（需要：汉字<TAB>日文汉字）: ' + ln)
        m.append((p[0], p[1].strip()))
    return m

SAMPLE = '# 汉字<TAB>借用的日文汉字\n这\t唖\n测\t娃\n试\t阿\n'
SAMPLE_ENGINE = '# 引擎测试: 一级区空格(唖) / 二级区(弌) / ★格: 9区(0x8540)、2区空隙(0x81AD)、47区尾部(0x9873)\n这\t唖\n测\t弌\n试\t0x8540\n验\t0x81AD\n库\t0x9873\n'

SAMPLE_ENGINE2 = '# 引擎测试2: 其余 ★ 区段（0x82/0x83/0x84/0x86/0x87/0x88 开头；实测全部可用。0xE0 开头的码实测不可用，已移除）\n们\t0x8240\n说\t0x8397\n为\t0x8461\n过\t0x8640\n时\t0x8740\n对\t0x8840\n'

def need_file(path, what):
    if os.path.isfile(path): return
    d = os.path.dirname(os.path.abspath(path)); print('找不到%s: %s' % (what, path))
    if os.path.isdir(d):
        print('该文件夹里现有的文件（注意 Windows 可能隐藏扩展名，例如实际叫 映射.tsv.txt）:')
        for f in sorted(os.listdir(d))[:30]: print('   ', f)
    else: print('文件夹不存在:', d)
    raise SystemExit(1)

def main(a):
    if len(a) in (2, 3) and a[0] == 'sample':
        os.makedirs(os.path.dirname(os.path.abspath(a[1])), exist_ok=True)
        open(a[1], 'w', encoding='utf-8').write((SAMPLE_ENGINE2 if len(a) == 3 and a[2] == 'engine2' else SAMPLE_ENGINE if len(a) == 3 and a[2] == 'engine' else SAMPLE)); print('已写出测试映射文件:', a[1]); return
    if len(a) < 4: print(__doc__); return
    need_file(a[0], '原字库'); need_file(a[1], '字体文件'); need_file(a[2], '映射文件')
    src, ttf, mp, out = a[:4]
    opt = {'--size': 20, '--dx': 0, '--dy': 0, '--index': 0, '--gamma': 1.0, '--align': 'baseline'}
    i = 4
    while i < len(a):
        if a[i] in opt and i + 1 < len(a): opt[a[i]] = (float if a[i] == '--gamma' else str if a[i] == '--align' else int)(a[i + 1]); i += 2
        else: raise SystemExit('未知参数 ' + a[i])
    d = open(src, 'rb').read()
    psm, W, H = struct.unpack_from('<I', d, 0x80)[0], *struct.unpack_from('<2I', d, 0x88)
    if psm != 0x13: raise SystemExit('这不是字库文件')
    atlas = bytearray(d[0x800:0x800 + W * H]); cols = W // CELL
    font = ImageFont.truetype(ttf, opt['--size'], index=opt['--index'])
    pairs = load_map(mp); seen = set(); tiles = []
    for han, slot in pairs:
        try: code = slot_bytes(slot); n = code_index(code)
        except (ValueError, UnicodeEncodeError) as e: raise SystemExit('格子 %s 有问题: %s（日文汉字必须是 JIS X 0208 里有的字；其他格子请直接写 0x码）' % (slot, e))
        if code in seen: raise SystemExit('同一个格子被借用了两次: ' + slot)
        seen.add(code)
        gx, gy = n % cols, n // cols
        if (gy + 1) * CELL > H: raise SystemExit('格子 %s 超出字库范围（字库只覆盖到前 %d 格）' % (slot, cols * (H // CELL)))
        im = Image.new('L', (CELL, CELL), 0); dr = ImageDraw.Draw(im)
        if opt['--align'] == 'bbox':       # 旧方式：每个字按自己的外框居中（标点和"一"会被挪到格子中央，不推荐）
            bb = dr.textbbox((0, 0), han, font=font)
            x = (CELL - (bb[2] - bb[0])) // 2 - bb[0] + opt['--dx']; y = (CELL - (bb[3] - bb[1])) // 2 - bb[1] + opt['--dy']
            dr.text((x, y), han, font=font, fill=255)
        else:                              # 默认：所有字共用同一条基线，保持字体自身的字面位置（标点在左下、"一"在中间）
            size = opt['--size']; base = int(round((CELL - size) / 2.0 + 0.88 * size)) + opt['--dy']
            x = (CELL - font.getlength(han)) / 2.0 + opt['--dx']
            dr.text((x, base), han, font=font, fill=255, anchor='ls')
        raw = im.tobytes();
        g = opt['--gamma']; idx = bytes(15 - int(round(15 * (v / 255.0) ** g)) for v in raw)   # 背景=15，笔画越深索引越小
        for r in range(CELL):
            o = (gy * CELL + r) * W + gx * CELL
            atlas[o:o + CELL] = idx[r * CELL:(r + 1) * CELL]
        tiles.append(bytes(idx)); print('  %s -> 格子 %s [码 %s] (序号 %d, 位置 列%d 行%d)' % (han, slot, code.hex().upper(), n, gx, gy))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    open(out, 'wb').write(d[:0x800] + bytes(atlas) + d[0x800 + W * H:])
    sheet = Image.new('L', (len(tiles) * (CELL + 2) + 2, CELL + 4), 128)
    for k, t in enumerate(tiles):
        tile = Image.frombytes('L', (CELL, CELL), bytes(v * 17 for v in t)); sheet.paste(tile, (2 + k * (CELL + 2), 2))
    pv = os.path.splitext(out)[0] + '_预览.png'
    sheet.resize((sheet.width * 4, sheet.height * 4), Image.NEAREST).save(pv)
    print('已输出 %s （%d 个字）与预览 %s' % (out, len(tiles), pv))
if __name__ == '__main__': main(sys.argv[1:])
