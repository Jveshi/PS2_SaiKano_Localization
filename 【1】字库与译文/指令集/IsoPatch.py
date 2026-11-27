"""在 ISO 里原位替换同样大小的文件（不重排光盘，LBA 不变）
  python IsoPatch.py list  <iso>
  python IsoPatch.py check <iso> <光盘内文件名> <本地文件>            核对光盘里的内容与本地文件是否一致
  python IsoPatch.py patch <iso> <光盘内文件名> <新文件> <输出.iso>   新文件大小必须与原文件完全相同
  python IsoPatch.py patch-multi <iso> <输出.iso> <文件名1> <新文件1> [<文件名2> <新文件2> ...]   一次替换多个文件
"""
import os, shutil, struct, sys
sys.stdout.reconfigure(errors='replace')
SEC = 2048
def u32(b, o): return struct.unpack_from('<I', b, o)[0]
def read_dir(f, lba, size):
    f.seek(lba * SEC); data = f.read(size); i = 0; out = []
    while i < len(data):
        ln = data[i]
        if ln == 0: i = (i // SEC + 1) * SEC; continue
        ext, dlen, flags, nl = u32(data, i + 2), u32(data, i + 10), data[i + 25], data[i + 32]
        name = data[i + 33:i + 33 + nl]
        if name not in (b'\x00', b'\x01'): out.append((name.decode('ascii', 'replace').split(';')[0], ext, dlen, flags))
        i += ln
    return out
def find(f, path):
    f.seek(16 * SEC); pvd = f.read(SEC)
    if pvd[1:6] != b'CD001': raise SystemExit('不是 2048 字节扇区的 ISO9660（未找到 CD001 标识）')
    lba, size = u32(pvd, 156 + 2), u32(pvd, 156 + 10)
    parts = [p for p in path.replace('\\', '/').split('/') if p]
    for k, part in enumerate(parts):
        hit = [e for e in read_dir(f, lba, size) if e[0].upper() == part.upper()]
        if not hit: raise SystemExit('光盘里找不到 ' + part)
        _, lba, size, flags = hit[0]
    return lba, size
def main(a):
    if a[0] == 'list':
        with open(a[1], 'rb') as f:
            f.seek(16 * SEC); pvd = f.read(SEC)
            for n, ext, ln, fl in read_dir(f, u32(pvd, 158), u32(pvd, 166)): print('%-20s LBA=%-8d 大小=%-12d %s' % (n, ext, ln, '目录' if fl & 2 else ''))
    elif a[0] == 'check' and len(a) == 4:
        with open(a[1], 'rb') as f:
            lba, size = find(f, a[2]); loc = open(a[3], 'rb').read()
            f.seek(lba * SEC); iso = f.read(size)
        print('光盘内 %d 字节，本地 %d 字节，内容%s' % (size, len(loc), '一致' if iso == loc else '不一致'))
    elif a[0] == 'patch' and len(a) == 5:
        with open(a[1], 'rb') as f: lba, size = find(f, a[2])
        new = open(a[3], 'rb').read()
        if len(new) != size: raise SystemExit('大小不同：光盘内 %d，新文件 %d。原位替换要求大小相同' % (size, len(new)))
        os.makedirs(os.path.dirname(os.path.abspath(a[4])), exist_ok=True)
        shutil.copyfile(a[1], a[4])
        with open(a[4], 'r+b') as g: g.seek(lba * SEC); g.write(new)
        print('已输出', a[4], '（LBA %d，%d 字节）' % (lba, size))
    elif a[0] == 'patch-multi' and len(a) >= 5 and (len(a) - 3) % 2 == 0:
        jobs = []
        with open(a[1], 'rb') as f:
            for k in range(3, len(a), 2):
                lba, size = find(f, a[k]); new = open(a[k + 1], 'rb').read()
                if len(new) != size: raise SystemExit('%s 大小不同：光盘内 %d，新文件 %d' % (a[k], size, len(new)))
                jobs.append((a[k], lba, new))
        os.makedirs(os.path.dirname(os.path.abspath(a[2])), exist_ok=True)
        shutil.copyfile(a[1], a[2])
        with open(a[2], 'r+b') as g:
            for name, lba, new in jobs: g.seek(lba * SEC); g.write(new); print('  已替换 %s（LBA %d，%d 字节）' % (name, lba, len(new)))
        print('已输出', a[2])
    else: print(__doc__)
if __name__ == '__main__':
    if len(sys.argv) > 1: main(sys.argv[1:])
    else: print(__doc__)
