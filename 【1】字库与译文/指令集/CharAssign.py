"""字库分配 V4：给每个中文字分配字库格子（自身格/变体格/借用格），只做分配，不画图。
用法: python CharAssign.py [清单文件夹=lists] [输出文件夹=out]
清单(纯文本,#开头为注释,空白/顿号忽略): 字集_一级.txt 字集_二级.txt 字集_额外必须.txt 字集_日文保留.txt
输出: 允许字表_V4.tsv(给FontFinal.py) 分配报告.txt
规则:
 1) 中文字(一级+二级+额外)必须全部放入；日文保留清单放不下就从末尾删。
 2) 原字库有同字 -> 自身格。
 3) 没有 -> 有一对一变体格(旧字体/繁体优先,合并字如"弁"排除,日文保留字的格子不动) -> 变体格。
 4) 没有变体 -> 预留格(★格、希腊/西里尔/框线、稀有数学符号、NEC13区除①-⑨Ⅰ-Ⅹ)。
 5) 预留格不够 -> 借日文JIS二级区(48-84区)汉字格；无"学年/报纸词频"标记的先借，越靠区尾越先借。一级区(16-47区)永不借。
 6) 预留格有富余：先放日文保留里原字库没有的字，再把有变体格的中文字(二级优先,其次一级)改放预留格，让日文字形保留。
"""
import csv, os, re, sqlite3, sys
sys.stdout.reconfigure(errors='replace')
USABLE = 5828
def code_from_index(n):
    row, col = n // 94 + 1, n % 94 + 1
    j1, j2 = 0x20 + row, 0x20 + col
    s1 = ((j1 - 0x21) >> 1) + (0x81 if j1 <= 0x5E else 0xC1)
    s2 = (j2 + 0x1F + (1 if j2 >= 0x60 else 0)) if j1 % 2 == 1 else j2 + 0x7E
    return bytes([s1, s2])
def jis_char(n):
    b = code_from_index(n)
    for enc in ('shift_jis', 'cp932'):
        try: return b.decode(enc)
        except Exception: pass
    return None
def is_cjk(c): return len(c) == 1 and (0x4E00 <= ord(c) <= 0x9FFF or 0x3400 <= ord(c) <= 0x4DBF)
def read_list(p):
    t = open(p, encoding='utf-8-sig').read()
    t = '\n'.join(l for l in t.splitlines() if not l.lstrip().startswith('#'))
    out = []
    for c in t:
        if not c.isspace() and c != '、' and c not in out: out.append(c)
    return out
KEEP13 = set('①②③④⑤⑥⑦⑧⑨ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ')
MATH2 = set('\u212b\u00c5∈∋⊆⊇⊂⊃∪∩∧∨¬⇒⇔∀∃∠⊥⌒∂∇≡≒≪≫∽∝∫∬Å‰♯♭†‡¶◯')
def reserved_cells():
    R = []
    for n in range(USABLE):
        c = jis_char(n); row = n // 94 + 1
        if c is None: R.append(n)
        elif row in (6, 7, 8): R.append(n)
        elif row == 2 and c in MATH2: R.append(n)
        elif row == 13 and c not in KEEP13: R.append(n)
    return R
def load_dict(p):
    d = {}
    for l in open(p, encoding='utf-8'):
        a = l.rstrip('\n').split('\t')
        if len(a) >= 2: d[a[0]] = a[1].split(' ')
    return d
def main(a):
    ldir = a[0] if a else 'lists'; odir = a[1] if len(a) > 1 else 'out'
    os.makedirs(odir, exist_ok=True)
    T1 = read_list(os.path.join(ldir, '字集_一级.txt')); T2 = read_list(os.path.join(ldir, '字集_二级.txt'))
    X = read_list(os.path.join(ldir, '字集_额外必须.txt')); J = read_list(os.path.join(ldir, '字集_日文保留.txt'))
    src = {}
    for c in T2: src[c] = '二级'
    for c in X: src.setdefault(c, '额外')
    for c in T1: src.setdefault(c, '一级')
    order = [c for c in T2] + [c for c in X if c not in T2] + [c for c in T1 if c not in src or src[c] == '一级']
    order = list(dict.fromkeys(order)); M = set(order)
    orig = {n: jis_char(n) for n in range(USABLE)}
    kcell = {c: n for n, c in orig.items() if c and is_cjk(c)}
    R = reserved_cells(); Rset = set(R)
    import opencc, jamdict_data
    dd = os.path.join(os.path.dirname(opencc.__file__), 'dictionary')
    st = load_dict(os.path.join(dd, 'STCharacters.txt')); jp = load_dict(os.path.join(dd, 'JPVariants.txt'))
    rev = {}
    for t, js in jp.items():
        for j in js: rev.setdefault(j, set()).add(t)
    for s, ts in st.items():
        for t in ts: pass
    merged = {j for j, ts in rev.items() if len(ts) > 1}
    con = sqlite3.connect(os.path.join(os.path.dirname(jamdict_data.__file__), 'jamdict.db'))
    gf = {r[0]: (r[1], r[2]) for r in con.execute("select literal,grade,freq from character where grade is not null or freq is not null")}
    common = set(gf)
    def score(ch):                                   # 越大越不能借
        g, f = gf.get(ch, (None, None))
        if g is None and f is None: return 0
        if f is None and str(g) == '10': return 1
        if f is None and str(g) == '9': return 2
        return 3
    # 日文保留清单
    Jorder = [c for c in J if c not in M]; Jdup = [c for c in J if c in M]
    Jexist = [c for c in Jorder if c in kcell]; Jnew = [c for c in Jorder if c not in kcell]
    BADPAIR = {('舍', '捨'), ('罐', '缶')}
    BAD = set()                                   # 与中文字无关的日文常用字，不可当变体
    def cands(c):
        out = []
        def add(x):
            if (c, x) in BADPAIR: return
            if x != c and len(x) == 1 and x in kcell and x not in merged and x not in M and x not in BAD and x not in out: out.append(x)
        ts = st.get(c, [])
        for t in ts: add(t)
        for t in ts:
            for j in jp.get(t, []): add(j)
        for j in jp.get(c, []): add(j)
        return out
    used = {}          # 格 -> (字, 档位, 说明)
    for c in order:
        if c in kcell: used[kcell[c]] = (c, '自身格', '')
    P = {kcell[c] for c in Jexist}           # 受保护的日文格
    def run(Pset, Jnew_list, drop_note=None):
        U = dict(used); alloc = {}
        need = [c for c in order if c not in kcell]
        var = {}; losers = []; nocand = []
        for c in need:
            cs = [x for x in cands(c) if kcell[x] not in Pset and kcell[x] not in U]
            if cs: var[c] = cs[0]; U[kcell[cs[0]]] = (c, '变体格', '复用 ' + cs[0])
            else: nocand.append(c)
        newneed = nocand
        return U, var, newneed
    U, var, newneed = run(P, Jnew)
    # 日文保留里原字库没有的字：简体字(钏泷鲹)先试变体格，其余要预留格
    tmpU = dict(U); jvar = {}; Jres = []
    for c in Jnew:
        cs = [x for x in cands(c) if kcell[x] not in P and kcell[x] not in tmpU] if c in st else []
        if cs: jvar[c] = cs[0]; tmpU[kcell[cs[0]]] = (c, '变体格', '复用 ' + cs[0])
        else: Jres.append(c)
    nres = len(R); nneed = len(newneed)
    deleted_exist = []; jnew_out = []
    def pool(Pset, taken):
        pl = [n for c, n in kcell.items() if 48 <= n // 94 + 1 <= 84 and n not in taken and n not in Pset]
        pl.sort(key=lambda n: (score(orig[n]), -n)); return pl
    Jres_keep = list(Jres); Pl = list(Jexist)
    while True:
        demand = nneed + len(Jres_keep); want = max(0, demand - nres)
        pl = pool(P, tmpU)
        if len(pl) >= want: break
        if Jres_keep: jnew_out.append(Jres_keep.pop())            # 先删日文新字(从末尾)
        elif Pl: c = Pl.pop(); P.discard(kcell[c]); deleted_exist.append(c)
        else: break
    borrow = pl[:want]
    final = dict(tmpU); res_free = list(R); bq = list(borrow)
    jnew_in = [(c, '变体格 ' + v) for c, v in jvar.items()]
    for c in newneed:                                 # 中文字先拿预留格，拿完再借
        if res_free: n = res_free.pop(0); final[n] = (c, '借用格', '预留格')
        else: n = bq.pop(0); final[n] = (c, '借用格', '借日文 ' + orig[n])
    for c in Jres_keep:                               # 日文新字紧随其后
        if res_free: n = res_free.pop(0); final[n] = (c, '借用格', '预留格(日文保留)')
        else: n = bq.pop(0); final[n] = (c, '借用格', '借日文 ' + orig[n] + '(日文保留)')
        jnew_in.append((c, '预留格'))
    back = []
    for c in [x for x in order if x in var]:         # 步骤8：预留格有富余，把有变体的中文字改放预留格
        if not res_free: break
        n_old = kcell[var[c]]
        if final.get(n_old, (None,))[0] != c: continue
        n = res_free.pop(0); del final[n_old]; final[n] = (c, '借用格', '预留格'); back.append((c, var[c]))
    # 输出
    rows = sorted(final.items())
    with open(os.path.join(odir, '允许字表_V4.tsv'), 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f, delimiter='\t'); w.writerow(['字', '来源', '档位', '码', '说明'])
        for n, (c, tier, note) in rows:
            s = src.get(c, '日文保留'); w.writerow([c, s, tier, code_from_index(n).hex().upper(), note])
    cnt = {}
    for n, (c, tier, note) in final.items():
        if c in M: cnt[tier] = cnt.get(tier, 0) + 1
    missing = [c for c in order if c not in {v[0] for v in final.values()}]
    bor = [(orig[n]) for n, v in final.items() if v[2].startswith('借日文')]
    selft = [c for c in order if c in st.get(c, []) and c in {v[0] for v in final.values() if v[1] == '变体格'}]
    L = []
    L.append('预留格 %d；借日文汉字格 %d' % (nres, len(borrow)))
    L.append('中文字总数 %d (二级%d 额外%d 一级净增%d)  已放入 %d  缺 %d' % (len(order), len(T2), len([c for c in X if src[c]=='额外']), len([c for c in T1 if src[c]=='一级']), sum(cnt.values()), len(missing)))
    L.append('  自身格 %d / 变体格 %d / 借用格 %d' % (cnt.get('自身格', 0), cnt.get('变体格', 0), cnt.get('借用格', 0)))
    L.append('预留格总数 %d；中文需新格 %d；其中预留格 %d，借日文汉字格 %d' % (nres, nneed, min(nneed, nres), max(0, nneed - nres)))
    L.append('步骤8：预留格有富余，%d 个有变体的中文字改放预留格，日文字形得以保留' % len(back))
    L.append('  日文保留借格所增：%d 个日文字借了表外格' % len([1 for v in final.values() if v[2].endswith('(日文保留)') and v[2].startswith('借日文')]))
    L.append('日文保留清单 %d 字（与中文重复 %d：%s）' % (len(Jorder) + len(Jdup), len(Jdup), ''.join(Jdup)))
    L.append('  原字库已有、原位保留 %d 字；已释放(删除) %d：%s' % (len(Jexist) - len(deleted_exist), len(deleted_exist), ''.join(deleted_exist)))
    L.append('  原字库没有、新放入 %d：%s' % (len(jnew_in), ' '.join('%s(%s)' % x for x in jnew_in)))
    L.append('  放不下被删 %d：%s' % (len(jnew_out), ''.join(jnew_out)))
    L.append('缺格的中文字：' + ''.join(missing))
    L.append('借走的日文汉字格 %d 个，其中带人名用/常用/词频标记(score>=2)的 %d 个：%s' % (len(bor), sum(1 for x in bor if score(x) >= 2), ''.join(x for x in bor if score(x) >= 2)))
    L.append('借走的日文汉字(全部)：' + ''.join(bor))
    L.append('用变体格的中文字(%d)：' % sum(1 for v in final.values() if v[1] == '变体格' and v[0] in M) + ' '.join('%s←%s' % (v[0], v[2][3:]) for n, v in rows if v[1] == '变体格' and v[0] in M))
    L.append('步骤8 改放预留格的字(前40)：' + ' '.join('%s(留%s)' % x for x in back[:40]))
    open(os.path.join(odir, '分配报告.txt'), 'w', encoding='utf-8').write('\n'.join(L) + '\n')
    print('\n'.join(L)[:6000])
if __name__ == '__main__': main(sys.argv[1:])
