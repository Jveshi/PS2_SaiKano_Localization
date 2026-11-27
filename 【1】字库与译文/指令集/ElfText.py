import re, struct, sys, array, collections
sys.stdout.reconfigure(errors="replace")
ELF = sys.argv[1] if len(sys.argv) > 1 else r'S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo\SLPM_652.75'
OUT = 'elf_sjis_hits.txt'
data = open(ELF, 'rb').read()

# ---- ELF 程序头（文件偏移 <-> 内存地址）----
e_phoff, = struct.unpack_from('<I', data, 0x1C)
e_phentsize, e_phnum = struct.unpack_from('<HH', data, 0x2A)
segs = []
print('ELF 大小 %d 字节，程序头 %d 个' % (len(data), e_phnum))
for i in range(e_phnum):
    t, off, va_, pa, fsz, msz, fl, al = struct.unpack_from('<8I', data, e_phoff + i * e_phentsize)
    print('  seg%d type=%d offset=0x%x vaddr=0x%x filesz=0x%x memsz=0x%x' % (i, t, off, va_, fsz, msz))
    if t == 1: segs.append((off, va_, fsz))
def va(off):
    for o, v, s in segs:
        if o <= off < o + s: return v + off - o
    return None

# ---- 日文文本扫描（含标点、全角字母数字、长音符）----
CH = (rb'(?:\x81[\x40-\xac]|\x82[\x4f-\x58\x60-\x79\x81-\x9a\x9f-\xf1]'
      rb'|\x83[\x40-\x96]|[\x88-\x9f\xe0-\xea][\x40-\x7e\x80-\xfc])')
pat = re.compile(CH + b'{6,}')
hits = []
for m in pat.finditer(data):
    s = m.group().decode('cp932', errors='ignore')
    if sum(1 for c in s if '\u3040' <= c <= '\u30ff') >= 2:
        hits.append((m.start(), m.end(), s))
print('命中 %d 处' % len(hits))

blocks = collections.Counter(h[0] // 0x40000 for h in hits)
print('\n按 256KB 分块统计（文件偏移范围: 命中数）')
for b in sorted(blocks): print('  0x%06x-0x%06x: %d' % (b * 0x40000, (b + 1) * 0x40000, blocks[b]))

# ---- 有多少字符串被 4 字节指针直接引用 ----
arr = array.array('I'); arr.frombytes(data[:len(data) // 4 * 4])
va2idx = {}
for i, (s0, e0, s) in enumerate(hits):
    v = va(s0)
    if v is not None: va2idx[v] = i
refs = collections.defaultdict(list)
for k, v in enumerate(arr):
    if v in va2idx: refs[v].append(k * 4)
print('\n被 4 字节对齐指针直接引用的字符串: %d / %d' % (len(refs), len(hits)))
for v in list(refs)[:12]:
    i = va2idx[v]
    print('  %s  vaddr=0x%x  被引用于文件偏移 %s' % (hits[i][2][:16], v, ['0x%x' % r for r in refs[v][:3]]))

with open(OUT, 'w', encoding='utf-8-sig') as f:
    f.write('序号\t文件偏移\t虚拟地址\t字节长度\t前4字节\t后2字节\t文本\n')
    for i, (s0, e0, s) in enumerate(hits):
        v = va(s0)
        f.write('%d\t0x%x\t%s\t%d\t%s\t%s\t%s\n' % (
            i, s0, '0x%x' % v if v is not None else '-', e0 - s0,
            data[max(0, s0 - 4):s0].hex(), data[e0:e0 + 2].hex(), s))
print('\n已写出 %s' % OUT)
