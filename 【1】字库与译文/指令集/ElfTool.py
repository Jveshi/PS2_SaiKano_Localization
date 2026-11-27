"""ELF 剧情文本(V2)：提取成表格 / 把译文写回（原位替换，文件大小不变）
  python ElfTool.py extract [ELF路径] [输出.tsv]      提取对白区全部日文文本（含无W/B包裹、以I/H等字母结尾的对白）
  python ElfTool.py find    <译文.tsv> <日文关键字>              在表格里找包含关键字的行，显示 id 和偏移
  python ElfTool.py set     <译文.tsv> <id或0x偏移> "<译文>"      直接把译文写进表格的最后一列（不用手工编辑）
  python ElfTool.py apply   <ELF路径> <译文.tsv> <映射.tsv> <输出ELF>
表格列: id  offset  cap  wrap  jp  tl
  offset = 这条文本在ELF里的起点；cap = 可用字节数(含前后字母和结尾的0)；
  wrap   = "前缀字母:后缀字母"，如 W:W / B:B / :I / :H / :（无字母）。这些字母是引擎用的标记，写回时原样保留，不要改。
  行内的 {M} {G} 是引擎的标记(M…M / G…G 包住物品名)，译文里要原样写 {M} {G}，不要改成全角。
  tl     = 译文填这一列，留空的行不改。\\n 表示文本框内换行。
映射.tsv：汉字<TAB>借用的格子（同 FontFinal 输出的 映射_最终.tsv）。
"""
import re, os, sys
sys.stdout.reconfigure(errors='replace')
DEF_ELF = r'S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo\SLPM_652.75'
REGION = (0x1a5a00, 0x204b80)          # 对白区（文件偏移）；0x204b80 起是符号表，不是游戏数据

def esc(s): return s.replace('\\', '\\\\').replace('\n', '\\n').replace('\t', '\\t')
def unesc(s):
    out, i = [], 0
    while i < len(s):
        if s[i] == '\\' and i + 1 < len(s):
            out.append({'n': '\n', 't': '\t', '\\': '\\'}.get(s[i + 1], s[i + 1])); i += 2
        else: out.append(s[i]); i += 1
    return ''.join(out)

def tokenize(s):
    """把一段 Shift-JIS 字节切成字符；非法返回 None。返回 [(字节, 是否双字节)]"""
    out = []; i = 0
    while i < len(s):
        b = s[i]
        if b == 0x0A or 0x20 <= b <= 0x7E or 0xA1 <= b <= 0xDF: out.append((s[i:i + 1], False)); i += 1
        elif 0x81 <= b <= 0x9F or 0xE0 <= b <= 0xEF:
            if i + 1 >= len(s): return None
            pair = s[i:i + 2]
            try: pair.decode('cp932')
            except UnicodeDecodeError: return None
            out.append((pair, True)); i += 2
        else: return None
    return out

def parse_record(s, aligned=False):
    """返回 (前缀字母, 正文字节, 后缀字母) ；不是日文文本返回 None
    aligned=True 表示这条记录的起点是 4 字节对齐的：此时允许"整条恰好 1 个双字节字"的记录（！ ？ 声 駅 等）通过"""
    t = tokenize(s)
    if not t: return None
    ndbl = sum(1 for c, d in t if d)
    if ndbl == 0: return None
    up = lambda c: len(c) == 1 and 0x41 <= c[0] <= 0x5A
    pre = suf = b''
    lo, hi = 0, len(t)
    if len(t) >= 3 and up(t[0][0]) and t[1][1]:             # 前缀字母（W/B/R/M…），后面必须紧跟双字节字符
        pre = t[0][0]; lo = 1
        if hi - lo >= 2 and t[-1][0] == pre: suf = pre; hi -= 1  # 后缀字母只认"与前缀相同"的（W…W、B…B）；
    body = b''.join(c for c, d in t[lo:hi])                  # 注意：末字节是 I/H/G 的并不是字母，而是 ！(8149) ？(8148) ；(8147) 的第二字节
    nd = sum(1 for c, d in t[lo:hi] if d)
    if nd == 0: return None
    if nd < 2 and not pre and not (aligned and len(t) == 1): return None   # 无前缀的记录至少要有 2 个双字节字符，挡掉二进制数据里的误判；
                                                                           # 唯一例外：整条恰好 1 个字(！？声駅)且起点 4 字节对齐（extract 和 apply 必须用同一规则）
    return pre.decode(), body, suf.decode()

def scan(data, region=REGION):
    """以 0x00 为界切成记录；返回 [(偏移, 可用字节cap, 前缀, 正文字节, 后缀)]"""
    res = []; o = region[0]; end = region[1]
    while o < end:
        if data[o] == 0: o += 1; continue
        e = data.index(b'\0', o)
        pr = parse_record(data[o:e], o % 4 == 0) if e <= end else None
        if pr:
            z = e + 1
            while z < len(data) and data[z] == 0: z += 1
            slot = min(z, (e + 1 + 15) // 16 * 16)         # 不超过：下一条数据的起点 / 对齐到16字节的边界
            res.append((o, slot - o) + pr)
        o = e + 1
    return res

def body_text(body):
    """正文字节 -> 表格里的文字；行内的半角标记(如 M…M、G…G 包住物品名)显示成 {M} {G}，译文里照写 {M} {G}，写回时还原成原始字节"""
    return ''.join('{%s}' % c if '!' <= c <= '~' else c for c in body.decode('cp932', 'replace'))

def enc_tl(tl, cmap):
    out = bytearray(); bad = []
    for k, piece in enumerate(re.split(r'(\{[\x21-\x7e]\})', tl)):
        if re.fullmatch(r'\{[\x21-\x7e]\}', piece): out += piece[1].encode(); continue
        b, bd = encode(piece, cmap); out += b; bad += bd
    return bytes(out), bad

def extract(elf, out):
    data = open(elf, 'rb').read(); rows = scan(data)
    for off, cap, pre, body, suf in rows:                     # 自检：字段能原样还原成ELF里的字节
        raw = pre.encode() + body + suf.encode()
        assert data[off:off + len(raw)] == raw and data[off + len(raw)] == 0, hex(off)
    with open(out, 'w', encoding='utf-8-sig', newline='') as f:
        f.write('id\toffset\tcap\twrap\tjp\ttl\n')
        for i, (off, cap, pre, body, suf) in enumerate(rows):
            f.write('%d\t0x%x\t%d\t%s:%s\t%s\t\n' % (i, off, cap, pre, suf, esc(body_text(body))))
    print('已提取 %d 条到 %s' % (len(rows), out))

def load_map(path):
    m = {}
    for ln in open(path, encoding='utf-8-sig'):
        ln = ln.rstrip('\r\n')
        if not ln.strip() or ln.startswith('#'): continue
        p = ln.split('\t') if '\t' in ln else ln.split(); m[p[0]] = p[1]
    return m

NORM = {'\u2014': '\u2015', '\u00b7': '\u30fb', '\u2027': '\u30fb', '\u2022': '\u30fb', '\u00a5': '\uffe5'}   # 中文常用标点里 Shift-JIS 没有的：— → ―，· → ・，¥ → ￥

def slot_bytes(slot):
    slot = slot.strip()
    return bytes.fromhex(slot[2:]) if re.fullmatch(r'0[xX][0-9A-Fa-f]{4}', slot) else slot.encode('cp932')

ATLAS_CELLS = 5865      # 字库图总格数（85 列 × 69 行）
BLANK_FROM = 5828       # 序号 5828 起（码 0xE040~0xE064）的 37 格在原字库里是空白

def code_index(b):
    b1, b2 = b
    if b1 >= 0xE0: b1 -= 0x40
    row = (b1 - 0x81) * 2 + 1
    if b2 >= 0x9F: row += 1; col = b2 - 0x9F + 1
    else: col = b2 - 0x40 + 1 - (1 if b2 >= 0x80 else 0)
    return (row - 1) * 94 + (col - 1)

KEPT_NEC = {bytes([0x87, c]) for c in list(range(0x40, 0x49)) + list(range(0x54, 0x5E))}     # 保留的 ①-⑨ 和 Ⅰ-Ⅹ（原字库有字形）

def has_glyph(b):
    """未借用的字符要能正常显示：单字节只允许空格；双字节必须是 JIS X 0208 里有定义、且在字库图范围内、且不是末尾空白格。
    Python 的 cp932 还会接受 NEC 13 区(①㈱№ 等，字库里是 ★)和 IBM 扩展区(超出字库图)，这些都会显示错误，所以要挡掉。"""
    if len(b) == 1: return b[0] in (0x20, 0x0A)        # 实机测试：半角字母数字在对白里显示为白块，只有空格可用
    if b in KEPT_NEC: return True
    try: b.decode('shift_jis')
    except UnicodeDecodeError: return False
    return code_index(b) < BLANK_FROM

CONV = [0]      # 统计自动转成全角的半角字符个数
KEEP_ASCII = set('"\'')   # 直引号有歧义，不自动转换，交给检查报错（中文请用 “ ” ‘ ’）

def to_fullwidth(ch):
    if '!' <= ch <= '~' and ch not in KEEP_ASCII: return chr(ord(ch) + 0xFEE0)
    return ch

def encode(tl, cmap):
    try: borrowed = {slot_bytes(v) for k, v in cmap.items() if k != v}
    except (ValueError, UnicodeEncodeError) as e: raise SystemExit('映射文件里有无法编码的格子: %s（日文汉字必须是 JIS X 0208 里有的字；其他请写 0x码）' % e)
    out = bytearray(); bad = []
    for ch in tl:
        ch = NORM.get(ch, ch)
        fw = to_fullwidth(ch)
        if fw != ch and ch not in cmap: CONV[0] += 1; ch = fw
        if ch == '\n': out.append(0x0A); continue
        if ch in cmap:
            try: sb = slot_bytes(cmap[ch])
            except (ValueError, UnicodeEncodeError): bad.append(ch + '(映射的格子无法编码)'); continue
            if len(sb) != 2 or not (0x81 <= sb[0] <= 0x9F): bad.append(ch + '(映射的码 %s 不可用：引擎只支持 0x81~0x9F 开头)' % sb.hex().upper()); continue
            out += sb; continue
        try: b = ch.encode('cp932')
        except UnicodeEncodeError: bad.append(ch); continue
        if b in borrowed: bad.append(ch + '(格子已被借用)'); continue
        if not has_glyph(b): bad.append(ch + '(字库里没有这个字形)'); continue
        out += b
    return bytes(out), bad

def apply(elf, tsv, mp, out):
    for pth, what in ((elf, 'ELF'), (tsv, '译文表格'), (mp, '映射文件')):
        if not os.path.isfile(pth): raise SystemExit('找不到%s: %s（Windows 可能隐藏了扩展名，注意是不是 .tsv.txt）' % (what, pth))
    data = bytearray(open(elf, 'rb').read()); cmap = load_map(mp); n = 0; errs = []
    total = filled = short = 0; first = None
    for ln in open(tsv, encoding='utf-8-sig').read().split('\n')[1:]:
        ln = ln.rstrip('\r')
        if not ln.strip(): continue
        total += 1; p = ln.split('\t')
        if first is None: first = ln
        if len(p) < 6:
            short += 1
            if len(p) == 5: errs.append('#%s 译文似乎被写进了日文列（只有 5 列）。请把译文放到最后一列 tl，日文列保持原样' % p[0])
            continue
        if not p[5].strip(): continue
        filled += 1
        rid, off, cap, w, jp, tl = int(p[0]), int(p[1], 16), int(p[2]), p[3], p[4], unesc(p[5])
        pre, _, suf = w.partition(':')
        e = data.find(b'\0', off); pr = parse_record(bytes(data[off:e]), off % 4 == 0) if e > 0 else None
        if not pr or pr[0] != pre or pr[2] != suf or esc(body_text(pr[1])) != jp:
            errs.append('#%d 原文与 ELF 不符（ELF 版本不对或表格被改动）' % rid); continue
        body, bad = enc_tl(tl, cmap)
        if bad: errs.append('#%d 无法编码的字符: %s' % (rid, ' '.join(sorted(set(bad))))); continue
        new = pre.encode() + body + suf.encode() + b'\0'
        if len(new) > cap: errs.append('#%d 太长：需要 %d 字节，可用 %d 字节（原文 %d）' % (rid, len(new), cap, len(pre) + len(pr[1]) + len(suf) + 1)); continue
        data[off:off + cap] = new + b'\0' * (cap - len(new)); n += 1
    print('表格共 %d 行；译文列(最后一列)非空 %d 行；列数不足 6 的 %d 行' % (total, filled, short))
    if filled == 0:
        print('!! 没有读到任何译文，所以没有写入。常见原因：')
        print('   1) 编辑的不是这个文件（%s）——用编辑器另存到别处了' % os.path.abspath(tsv))
        print('   2) 译文没有写在最后一列，或编辑器把制表符变成了空格（列数不足就是这个迹象）')
        print('   3) 修改后没有保存')
        if first: print('   表格第一行数据的样子:', repr(first[:120]))
    if CONV[0]: print('已自动把译文里的 %d 个半角字母/数字/符号转成全角（半角字符在游戏里会显示成白块）' % CONV[0])
    for e in errs[:40]: print('  ' + e)
    if errs: print('共 %d 条有问题，未写入这些行' % len(errs))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    open(out, 'wb').write(bytes(data)); print('已写入 %d 条，输出 %s（大小 %d，未变）' % (n, out, len(data)))

def find(tsv, key):
    n = 0
    for ln in open(tsv, encoding='utf-8-sig').read().split('\n')[1:]:
        p = ln.rstrip('\r').split('\t')
        if len(p) >= 5 and key in p[4]:
            n += 1; print('id=%s  偏移=%s  可用=%s字节  %s' % (p[0], p[1], p[2], p[4][:40]))
            if n >= 20: print('...(只显示前 20 条)'); break
    if n == 0: print('没有找到包含 "%s" 的行' % key)

def set_tl(tsv, target, text):
    if '\t' in text or '\n' in text: raise SystemExit('译文里不能直接含制表符/换行；换行请写成 \\n')
    raw = open(tsv, encoding='utf-8-sig').read(); lines = raw.split('\n'); hit = None
    for i in range(1, len(lines)):
        p = lines[i].rstrip('\r').split('\t')
        if len(p) < 5: continue
        if (target.lower().startswith('0x') and int(p[1], 16) == int(target, 16)) or (not target.lower().startswith('0x') and p[0] == target):
            hit = i; break
    if hit is None: raise SystemExit('表格里找不到 ' + target)
    cr = '\r' if lines[hit].endswith('\r') else ''
    p = lines[hit].rstrip('\r').split('\t')[:5]
    lines[hit] = '\t'.join(p + [text]) + cr
    open(tsv, 'w', encoding='utf-8-sig', newline='').write('\n'.join(lines))
    print('已写入: id=%s 偏移=%s 日文=%s ...\n        译文=%s' % (p[0], p[1], p[4][:20], text))

DEF_TSV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'elf_text_v2.tsv')   # 指令集 的上一级

if __name__ == '__main__':
    a = sys.argv[1:]
    if a and a[0] == 'extract': extract(a[1] if len(a) > 1 else DEF_ELF, a[2] if len(a) > 2 else DEF_TSV)
    elif a and a[0] == 'find' and len(a) == 3: find(a[1], a[2])
    elif a and a[0] == 'set' and len(a) == 4: set_tl(a[1], a[2], a[3])
    elif a and a[0] == 'apply' and len(a) == 5: apply(*a[1:])
    else: print(__doc__)
