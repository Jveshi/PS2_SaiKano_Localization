"""最終兵器彼女 汉化工具：BIN/PNG、.A 容器、字库 的互转与自检
用法见文件末尾 main。所有"回写"命令都以原文件作为模板，头部原样保留。"""
import csv, io, os, shutil, struct, sys, tempfile
from PIL import Image
sys.stdout.reconfigure(errors='replace')
ROOT = r'S:\SaiKano\拆包工作\DATA0_extracted'
MAGIC = 0xF743C92A

def find_manifest(name='extraction_manifest.csv'):
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.getcwd(), os.path.dirname(here), here):      # 当前文件夹 -> 脚本所在文件夹的上一级 -> 脚本所在文件夹
        p = os.path.join(d, name)
        if os.path.isfile(p): return p
    raise SystemExit('找不到 %s（应放在 指令集 的上一级文件夹，或当前文件夹）' % name)

# ---------- 通用 ----------
def ensure_dir(path):
    d = os.path.dirname(os.path.abspath(path)); os.makedirs(d, exist_ok=True)
def u32(b, o): return struct.unpack_from('<I', b, o)[0]
def parse_bin(d):
    if len(d) < 0x800 or u32(d, 0) != MAGIC: raise ValueError('不是 BIN 文件（魔数不符）')
    d3, d4, flag = u32(d, 0x0C), u32(d, 0x10), u32(d, 0x14)
    psm, w, h = u32(d, 0x80), u32(d, 0x88), u32(d, 0x8C)
    return dict(d3=d3, d4=d4, comp=flag, psm=psm, w=w, h=h)

# alpha：PS2 的 alpha 范围 0~0x80，转成 PNG 时拉伸到 0~255，便于在画图软件里看
def alpha_tables(max_a):
    if max_a > 0x80: return bytes(range(256)), bytes(range(256))   # 不是 0~0x80 就原样存
    a2p = bytes(min(255, (a * 255 + 64) // 128) if a <= 0x80 else 255 for a in range(256))
    p2a = bytes((p * 128 + 127) // 255 for p in range(256))
    return a2p, p2a

def rgba_to_image(pay, w, h):
    a2p, _ = alpha_tables(max(pay[3::4]) if pay else 0)
    ba = bytearray(pay); ba[3::4] = pay[3::4].translate(a2p)
    return Image.frombytes('RGBA', (w, h), bytes(ba))

def image_to_rgba(im, template_pay):
    _, p2a = alpha_tables(max(template_pay[3::4]) if template_pay else 0)
    raw = im.convert('RGBA').tobytes()
    ba = bytearray(raw); ba[3::4] = raw[3::4].translate(p2a)
    return bytes(ba)

# ---------- BIN <-> PNG ----------
def bin2png(src, dst):
    d = open(src, 'rb').read(); p = parse_bin(d)
    if p['comp']: raise SystemExit('这是压缩文件(flag=1)，解压器还没做')
    if p['psm'] != 0: raise SystemExit('不是 RGBA32 图（psm=%x），请用 font2png 或其他工具' % p['psm'])
    pay = d[0x800:]
    if len(pay) != p['w'] * p['h'] * 4: raise SystemExit('数据长度与 宽×高×4 不符')
    ensure_dir(dst); rgba_to_image(pay, p['w'], p['h']).save(dst)
    print('已写出', dst, '%dx%d' % (p['w'], p['h']))

def png2bin(tpl, png, dst):
    d = open(tpl, 'rb').read(); p = parse_bin(d)
    if not os.path.isfile(png): raise SystemExit('找不到 PNG: %s（请写完整路径，路径有空格要加引号）' % os.path.abspath(png))
    im = Image.open(png)
    if im.size != (p['w'], p['h']): raise SystemExit('尺寸不符：模板是 %dx%d，PNG 是 %dx%d' % (p['w'], p['h'], im.width, im.height))
    out = d[:0x800] + image_to_rgba(im, d[0x800:])
    ensure_dir(dst); open(dst, 'wb').write(out); print('已写出', dst, len(out), '字节')

# ---------- .A 容器 ----------
def a_entries(d):
    n = u32(d, 0)
    ents = []
    for i in range(n):
        o = 0x40 + 64 * i
        ents.append((u32(d, o), u32(d, o + 4), d[o + 16:o + 64]))      # 偏移, 大小, 原始名字段(48字节)
    return ents
def ent_name(raw, i, seen):
    nm = raw.split(b'\0')[0].decode('ascii', 'replace') or ('entry%d' % i)
    if nm in seen: nm = '%s__%d' % (nm, i)
    seen.add(nm); return nm

def a_unpack(src, outdir):
    d = open(src, 'rb').read(); os.makedirs(outdir, exist_ok=True); seen = set()
    for i, (off, sz, raw) in enumerate(a_entries(d)):
        open(os.path.join(outdir, ent_name(raw, i, seen)), 'wb').write(d[off:off + sz])
    print('已解出 %d 个条目到 %s' % (len(a_entries(d)), outdir))

def a_pack_bytes(tpl_bytes, folder):
    ents = a_entries(tpl_bytes); n = len(ents); seen = set(); body = bytearray(); table = []
    pos = 0x40 + 64 * n
    for i, (toff, tsz, raw) in enumerate(ents):
        blob = open(os.path.join(folder, ent_name(raw, i, seen)), 'rb').read()
        table.append((pos + len(body), len(blob), raw))
        body += blob
        padn = -len(body) % 64
        if len(blob) == tsz:          # 大小没变：沿用模板里原来的填充字节（原包填充并不总是 0）
            body += tpl_bytes[toff + tsz:toff + tsz + padn].ljust(padn, b'\0')
        else:
            body += b'\0' * padn
    total = pos + len(body)
    head = struct.pack('<II', n, total) + b'\0' * 8 + ('%4d %d' % (n, total)).encode().ljust(48, b'\0')
    tab = b''.join(struct.pack('<II', o, s) + b'\0' * 8 + raw for o, s, raw in table)
    return head + tab + bytes(body)

def a_pack(tpl, folder, dst):
    out = a_pack_bytes(open(tpl, 'rb').read(), folder); ensure_dir(dst); open(dst, 'wb').write(out)
    print('已写出', dst, len(out), '字节')

# ---------- 字库（8bpp 索引图，调色板在 0x400）----------
def font_image(d):
    p = parse_bin(d)
    if p['psm'] != 0x13: raise SystemExit('不是 8bpp 字库')
    im = Image.frombytes('P', (p['w'], p['h']), d[0x800:0x800 + p['w'] * p['h']])
    pal = []
    for i in range(256): pal += list(d[0x400 + i * 4:0x403 + i * 4])
    im.putpalette(pal); return im
def font2png(src, dst):
    ensure_dir(dst); font_image(open(src, 'rb').read()).save(dst); print('已写出', dst)
def png2font(tpl, png, dst):
    d = open(tpl, 'rb').read(); p = parse_bin(d); im = Image.open(png)
    if im.mode != 'P': raise SystemExit('PNG 必须是索引色(P)模式，请在图像软件里用"索引色/16 灰阶"保存')
    if im.size != (p['w'], p['h']): raise SystemExit('尺寸不符')
    out = d[:0x800] + im.tobytes() + d[0x800 + p['w'] * p['h']:]
    ensure_dir(dst); open(dst, 'wb').write(out); print('已写出', dst)

# ---------- 自检：不改任何内容，转过去再转回来，必须逐字节一致 ----------
def selftest(manifest=None):
    rows = list(csv.DictReader(open(manifest or find_manifest(), encoding='utf-8-sig')))
    ok = bad = skip = 0; fails = []
    print('--- BIN(RGBA32) 往返 ---')
    for x in rows:
        if not x['name'].upper().endswith('.BIN'): continue
        d = open(os.path.join(ROOT, x['output_path']), 'rb').read(); p = parse_bin(d)
        if p['comp'] or p['psm'] != 0: skip += 1; continue
        pay = d[0x800:]
        try:
            assert len(pay) == p['w'] * p['h'] * 4, '长度不符'
            buf = io.BytesIO(); rgba_to_image(pay, p['w'], p['h']).save(buf, 'PNG'); buf.seek(0)
            back = d[:0x800] + image_to_rgba(Image.open(buf), pay)
            assert back == d, '内容不一致'
            ok += 1
        except AssertionError as e:
            bad += 1; fails.append((x['name'], str(e)))
    print('通过 %d  失败 %d  跳过(压缩/字库) %d' % (ok, bad, skip))
    for f in fails[:15]: print('  失败:', f)
    print('--- .A 往返 ---')
    ok = bad = 0
    for x in rows:
        if not x['name'].upper().endswith('.A'): continue
        d = open(os.path.join(ROOT, x['output_path']), 'rb').read()
        tmp = tempfile.mkdtemp(); seen = set()
        for i, (off, sz, raw) in enumerate(a_entries(d)):
            open(os.path.join(tmp, ent_name(raw, i, seen)), 'wb').write(d[off:off + sz])
        back = a_pack_bytes(d, tmp); shutil.rmtree(tmp)
        if back == d: ok += 1
        else:
            bad += 1
            ents = a_entries(d); inpad = 0; other = 0; shown = 0
            ends = sorted([(o, o + sz) for o, sz, _ in ents])
            mask = bytearray(len(d))
            for o, e in ends: mask[o:e] = b'\x01' * (e - o)          # 1 = 条目数据
            hdr = 0x40 + 64 * len(ents); mask[:hdr] = b'\x02' * hdr   # 2 = 头和条目表
            idx = [i for i in range(min(len(d), len(back))) if d[i] != back[i]]
            for i in idx:
                if mask[i] == 0: inpad += 1
                else: other += 1
            print('  失败: %s 差异字节 %d 个（填充区 %d，数据/头 %d），首个偏移=0x%x，原=%s 现=%s'
                  % (x['name'], len(idx), inpad, other, idx[0] if idx else -1,
                     d[idx[0]:idx[0] + 8].hex() if idx else '', back[idx[0]:idx[0] + 8].hex() if idx else ''))
    print('通过 %d  失败 %d' % (ok, bad))
    print('--- 字库往返 ---')
    for x in rows:
        if x['name'] == 'SAI_FONT8.BIN':
            d = open(os.path.join(ROOT, x['output_path']), 'rb').read()
            buf = io.BytesIO(); font_image(d).save(buf, 'PNG'); buf.seek(0)
            im = Image.open(buf); p = parse_bin(d)
            back = d[:0x800] + im.tobytes() + d[0x800 + p['w'] * p['h']:]
            print('通过' if back == d else '失败')

if __name__ == '__main__':
    a = sys.argv[1:]
    cmds = {'bin2png': (bin2png, 2), 'png2bin': (png2bin, 3), 'a-unpack': (a_unpack, 2), 'a-pack': (a_pack, 3),
            'font2png': (font2png, 2), 'png2font': (png2font, 3)}
    if a and a[0] == 'selftest': selftest()
    elif a and a[0] in cmds and len(a) == cmds[a[0]][1] + 1: cmds[a[0]][0](*a[1:])
    else:
        print(__doc__); print('命令:\n  bin2png 原.bin 输出.png\n  png2bin 模板.bin 编辑后.png 输出.bin\n  a-unpack 原.A 输出目录\n'
              '  a-pack 模板.A 目录 输出.A\n  font2png 字库.bin 输出.png\n  png2font 模板.bin 编辑后.png 输出.bin\n  selftest')
