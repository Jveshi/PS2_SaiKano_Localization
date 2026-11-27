import csv, os, collections
root = r'S:\SaiKano\拆包工作\DATA0_extracted'          # 改成你的路径
rows = list(csv.DictReader(open('extraction_manifest.csv', encoding='utf-8-sig')))
g = collections.defaultdict(list)
for x in rows:
    with open(os.path.join(root, x['output_path']), 'rb') as f:
        g[f.read(4)].append(x['name'])
for k, v in sorted(g.items(), key=lambda kv: -len(kv[1])):
    print(k.hex(), k, len(v), v[:3])