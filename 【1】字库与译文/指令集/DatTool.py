"""DATA0.DAT 索引分析与按条目补丁
  python DatTool.py analyze [DATA0.DAT路径]          分析 32 字节索引记录，并和 manifest 逐条核对
  python DatTool.py patch <DATA0.DAT> <补丁目录> <输出.DAT>   补丁目录里放改过的文件（路径和解包目录一致）
"""
import csv, os, shutil, struct, sys, collections
sys.stdout.reconfigure(errors='replace')
ROOT = r'S:\SaiKano\拆包工作\DATA0_extracted'
DEFAULT_DAT = r'S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo\DATA0.DAT'
SECTOR = 2048
def find_manifest(name='extraction_manifest.csv'):
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.getcwd(), os.path.dirname(here), here):      # 当前文件夹 -> 脚本所在文件夹的上一级 -> 脚本所在文件夹
        p = os.path.join(d, name)
        if os.path.isfile(p): return p
    raise SystemExit('找不到 %s（应放在 指令集 的上一级文件夹，或当前文件夹）' % name)

def u32(b, o): return struct.unpack_from('<I', b, o)[0]
def manifest(): return list(csv.DictReader(open(find_manifest(), encoding='utf-8-sig')))

def layout(f, rows):
    """在记录里找出 offset_units 和 size 两个 u32 的位置，要求前 40 条记录全部吻合"""
    f.seek(0); hdr = f.read(len(rows) * 32)
    cand_o = set(range(0, 29)); cand_s = set(range(0, 29))
    for i, r in enumerate(rows[:40]):
        rec = hdr[i * 32:i * 32 + 32]
        cand_o &= {p for p in range(29) if u32(rec, p) == int(r['offset_units'])}
        cand_s &= {p for p in range(29) if u32(rec, p) == int(r['size'])}
    return hdr, sorted(cand_o), sorted(cand_s)

def analyze(dat):
    rows = manifest(); n = len(rows)
    size = os.path.getsize(dat); f = open(dat, 'rb')
    print('DAT 大小 %d 字节，manifest 记录 %d 条，索引区 %d 字节' % (size, n, n * 32))
    hdr, co, cs = layout(f, rows)
    print('前 3 条原始记录:')
    for i in range(3): print('  ', hdr[i * 32:i * 32 + 32].hex(' '))
    print('offset_units 字段位置候选:', co, ' size 字段位置候选:', cs)
    if len(co) != 1 or len(cs) != 1:
        print('无法唯一确定字段位置，请把上面三条记录发给我'); return None
    po, ps = co[0], cs[0]
    cov = set(range(po, po + 4)) | set(range(ps, ps + 4))
    runs, cur = [], []
    for p in range(32):
        if p in cov:
            if cur: runs.append(cur); cur = []
        else: cur.append(p)
    if cur: runs.append(cur)
    nrun = max(runs, key=len); name_lo, name_hi = nrun[0], nrun[-1] + 1
    bad = 0; extra = collections.Counter(); cap_min = None
    for i, r in enumerate(rows):
        rec = hdr[i * 32:i * 32 + 32]
        nm = rec[name_lo:name_hi].split(b'\0')[0].decode('cp932', 'replace')
        ok = (u32(rec, po) == int(r['offset_units']) and u32(rec, ps) == int(r['size'])
              and nm.replace('/', '\\').upper() == r['name'].upper())
        if not ok:
            bad += 1
            if bad <= 5: print('  不一致 #%d: DAT=(%s,%d,%d) manifest=(%s,%s,%s)' % (i, nm, u32(rec, po), u32(rec, ps), r['name'], r['offset_units'], r['size']))
        for p in range(32):
            if p not in cov and not (name_lo <= p < name_hi) and rec[p]: extra[p] += 1
    print('记录核对: 一致 %d / %d' % (n - bad, n))
    print('offset_units 在 +%d，size 在 +%d，name 字段占 +%d~+%d' % (po, ps, name_lo, name_hi - 1))
    print('记录里其余非零字节位置:', dict(extra) if extra else '无（没有隐藏字段）')
    # 数据区抽查：每个条目的前 4096 字节和末 64 字节
    bad2 = 0
    for r in rows:
        p = os.path.join(ROOT, r['output_path']); off = int(r['offset_units']) * SECTOR; sz = int(r['size'])
        with open(p, 'rb') as g: a = g.read(4096); g.seek(max(0, sz - 64)); b = g.read(64)
        f.seek(off); x = f.read(min(4096, sz)); f.seek(off + max(0, sz - 64)); y = f.read(64)
        if a != x or b != y:
            bad2 += 1
            if bad2 <= 5: print('  数据不符:', r['name'])
    print('数据区抽查: 一致 %d / %d' % (len(rows) - bad2, len(rows)))
    offs = sorted(set(int(r['offset_units']) * SECTOR for r in rows)); offs.append(((size + SECTOR - 1) // SECTOR) * SECTOR)
    slack = [offs[i + 1] - offs[i] for i in range(len(offs) - 1)]
    print('槽位（到下一条目起点的距离）: 最小 %d，最大 %d' % (min(slack), max(slack)))
    return po, ps

def patch(dat, pdir, out):
    rows = manifest(); f = open(dat, 'rb'); lay = layout(f, rows); f.close()
    if len(lay[1]) != 1 or len(lay[2]) != 1: raise SystemExit('索引布局未确认，请先运行 analyze')
    po, ps = lay[1][0], lay[2][0]
    size = os.path.getsize(dat)
    offs = sorted(set(int(r['offset_units']) * SECTOR for r in rows)); offs.append(((size + SECTOR - 1) // SECTOR) * SECTOR)
    nxt = {offs[i]: offs[i + 1] for i in range(len(offs) - 1)}
    todo = []
    for i, r in enumerate(rows):
        p = os.path.join(pdir, r['output_path'])
        if not os.path.isfile(p): continue
        new = open(p, 'rb').read(); old = open(os.path.join(ROOT, r['output_path']), 'rb').read()
        if new == old: continue
        off = int(r['offset_units']) * SECTOR; cap = nxt[off] - off
        if len(new) > cap: raise SystemExit('%s 超出槽位：新 %d 字节 > 槽位 %d 字节' % (r['name'], len(new), cap))
        todo.append((i, r, off, new, len(old)))
    print('需要写入 %d 个条目' % len(todo))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    shutil.copyfile(dat, out)
    with open(out, 'r+b') as g:
        for i, r, off, new, oldsz in todo:
            g.seek(off); g.write(new)
            if len(new) < oldsz: g.write(b'\0' * (oldsz - len(new)))
            if len(new) != oldsz: g.seek(i * 32 + ps); g.write(struct.pack('<I', len(new)))
            print('  已写入 %-28s %d -> %d 字节' % (r['name'], oldsz, len(new)))
    print('已输出', out)

if __name__ == '__main__':
    a = sys.argv[1:]
    if a and a[0] == 'analyze': analyze(a[1] if len(a) > 1 else DEFAULT_DAT)
    elif a and a[0] == 'patch' and len(a) == 4: patch(a[1], a[2], a[3])
    else: print(__doc__)
