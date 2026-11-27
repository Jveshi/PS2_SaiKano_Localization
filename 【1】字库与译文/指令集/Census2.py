import csv, os, re, struct, sys, collections

if len(sys.argv) < 2:
    print('用法: python Census2.py <解包目录> [SLPM_652.75 的路径]')
    sys.exit(1)
ROOT = sys.argv[1]
ELF = sys.argv[2] if len(sys.argv) > 2 else None
rows = list(csv.DictReader(open('extraction_manifest.csv', encoding='utf-8-sig')))

def P(x): return os.path.join(ROOT, x['output_path'])
def head(x, n):
    with open(P(x), 'rb') as f: return f.read(n)
def hexs(b): return ' '.join('%02x' % c for c in b)

# ---------- 第一部分：.BIN 头部 ----------
bins = [x for x in rows if x['name'].upper().endswith('.BIN')]
print('=== 第一部分：%d 个 .BIN 的头部前 16 个 dword 统计 ===' % len(bins))
cols = [collections.Counter() for _ in range(16)]
eq_size = collections.Counter(); eq_size2k = collections.Counter()
for x in bins:
    h = head(x, 64)
    if len(h) < 64: continue
    d = struct.unpack('<16I', h)
    sz = int(x['size'])
    for i, v in enumerate(d):
        cols[i][v] += 1
        if v == sz: eq_size[i] += 1
        if v == sz - 2048: eq_size2k[i] += 1
for i, c in enumerate(cols):
    top = ', '.join('%08x×%d' % kv for kv in c.most_common(4))
    print('dword[%2d] 不同值%4d种 | %s | =size:%d =size-2048:%d' % (i, len(c), top, eq_size[i], eq_size2k[i]))

print('\n--- 代表文件的头部 64 字节 + 偏移2048处 32 字节 ---')
for key in ['SAI_FONT8.BIN', 'BG\\BG1_1.BIN', 'NAME\\NAME_01.BIN',
            'SYSTEM\\SYSMESS1.BIN', 'STATUS\\CR_NAME1.BIN', 'TITLE\\TIT_MN01.BIN']:
    for x in rows:
        if x['name'] == key:
            with open(P(x), 'rb') as f:
                a = f.read(64); f.seek(2048); b = f.read(32)
            print(key, x['size'])
            print('  head :', hexs(a))
            print('  @2048:', hexs(b))
            break

# ---------- 第二部分：.A 容器 ----------
print('\n=== 第二部分：.A 容器头部 ===')
for x in rows:
    if not x['name'].upper().endswith('.A'): continue
    sz = int(x['size'])
    n = struct.unpack('<I', head(x, 4))[0]
    if n == 0 or n > 20000:
        print(x['name'], 'count异常', n); continue
    h = head(x, 4 * (1 + 2 * n))
    m = len(h) // 4
    d = struct.unpack('<%dI' % m, h[:m * 4])
    off1 = d[1:1 + n]
    pairs = list(zip(d[1::2][:n], d[2::2][:n]))
    asc = lambda L: all(a <= b for a, b in zip(L, L[1:]))
    H1 = len(off1) == n and asc(off1) and max(off1) < sz
    H2 = len(pairs) == n and asc([p[0] for p in pairs]) and all(o + s <= sz for o, s in pairs)
    H3 = len(off1) == n and asc(off1) and max(off1) * 2048 < sz
    print('%-24s n=%-4d size=%-9d H1(字节偏移表)=%s H2(偏移,大小对)=%s H3(扇区偏移表)=%s'
          % (x['name'], n, sz, H1, H2, H3))
    print('    前10个dword:', ' '.join('%x' % v for v in d[:10]))

# ---------- 第三部分：搜索日文文本（Shift-JIS） ----------
print('\n=== 第三部分：Shift-JIS 日文文本扫描（仅列出有命中的）===')
pat = re.compile(rb'(?:\x82[\x9f-\xf1]|\x83[\x40-\x96]|[\x88-\x9f\xe0-\xea][\x40-\x7e\x80-\xfc]){8,}')
def scan(path, label):
    data = open(path, 'rb').read()
    hits = []
    for m in pat.finditer(data):
        s = m.group().decode('cp932', errors='ignore')
        if sum(1 for ch in s if '\u3040' <= ch <= '\u30ff') >= 2:
            hits.append((m.start(), s))
    if hits:
        print('%-24s 命中 %d 处' % (label, len(hits)))
        for off, s in hits[:3]:
            print('    @%d %s' % (off, s[:30]))
for x in rows:
    if x['name'].upper().endswith('.A'):
        scan(P(x), x['name'])
if ELF:
    scan(ELF, 'ELF')