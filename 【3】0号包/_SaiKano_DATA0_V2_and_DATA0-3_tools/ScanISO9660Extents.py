#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only ISO9660 directory/extents scanner. Does not modify the ISO."""
import argparse, json, struct
from pathlib import Path
SEC=2048

def le32(b,o): return struct.unpack_from("<I",b,o)[0]
def be32(b,o): return struct.unpack_from(">I",b,o)[0]
def both32(b,o): return {"le":le32(b,o),"be":be32(b,o+4)}
def parse_rec(buf,i):
    n=buf[i]
    if n==0:return None
    if n<34 or i+n>len(buf): return {"bad":True,"length":n}
    r=buf[i:i+n]; nl=r[32]
    if 33+nl>n:return {"bad":True,"length":n}
    raw=r[33:33+nl]
    if raw==b"\x00": name="."
    elif raw==b"\x01": name=".."
    else:name=raw.decode("ascii","replace")
    return {"length":n,"name":name,"extent":both32(r,2),"size":both32(r,10),
            "flags":r[25],"unit_size":r[26],"gap_size":r[27]}
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("iso",nargs="?",default=r"S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo.iso")
    ap.add_argument("--out",default=None)
    args=ap.parse_args(); iso=Path(args.iso)
    if not iso.is_file(): raise SystemExit("ISO not found: "+str(iso))
    total=iso.stat().st_size
    report={"iso":str(iso),"iso_bytes":total,"iso_sectors":(total+SEC-1)//SEC,
            "descriptors":[],"files":[],"directories":[],"warnings":[]}
    with iso.open("rb") as f:
        root=None
        for lba in range(16,80):
            f.seek(lba*SEC); b=f.read(SEC)
            if len(b)!=SEC or b[1:6]!=b"CD001":break
            typ=b[0]; d={"lba":lba,"type":typ,"version":b[6]}
            if typ in (1,2):
                d["volume_space_le"]=le32(b,80)
                d["logical_block_size_le"]=struct.unpack_from("<H",b,128)[0]
                rr=parse_rec(b,156); d["root"]=rr
                if typ==1 and rr:root=(rr["extent"]["le"],rr["size"]["le"])
            report["descriptors"].append(d)
            if typ==255:break
        if not root:raise SystemExit("PVD/root directory not found")
        seen=set(); queue=[("",root[0],root[1])]
        while queue:
            path,lba,size=queue.pop(0)
            key=(lba,size)
            if key in seen:
                report["warnings"].append(f"Repeated directory extent: {path} LBA={lba} size={size}")
                continue
            seen.add(key)
            report["directories"].append({"path":path or "/", "lba":lba,"size":size})
            f.seek(lba*SEC); data=f.read(size)
            if len(data)!=size:
                report["warnings"].append(f"Short directory read: {path}");continue
            i=0
            while i<len(data):
                if data[i]==0:
                    i=((i//SEC)+1)*SEC; continue
                rec=parse_rec(data,i)
                if not rec or rec.get("bad"):
                    report["warnings"].append(f"Bad record in {path or '/'} at byte {i}");break
                i+=rec["length"]
                if rec["name"] in (".",".."):continue
                nm=rec["name"]
                isdir=bool(rec["flags"]&2)
                # strip ISO ;1 version suffix for readable paths, preserve raw name too
                display=nm.split(";")[0]
                full=(path.rstrip("/")+"/"+display).lstrip("/")
                item={"path":full,"raw_name":nm,"directory":isdir,
                      "extent_lba":rec["extent"]["le"],"size":rec["size"]["le"],
                      "start_byte":rec["extent"]["le"]*SEC,
                      "end_byte":rec["extent"]["le"]*SEC+rec["size"]["le"],
                      "start_sector":rec["extent"]["le"],
                      "end_sector_ceil":(rec["extent"]["le"]*SEC+rec["size"]["le"]+SEC-1)//SEC,
                      "flags":rec["flags"],"unit_size":rec["unit_size"],"gap_size":rec["gap_size"]}
                (report["directories"] if isdir else report["files"]).append(item)
                if isdir:queue.append((full,rec["extent"]["le"],rec["size"]["le"]))
        # identify all non-directory data extents, merge overlapping/adjacent ranges
        ranges=[]
        for x in report["files"]:
            if x.get("size",0)>0:
                ranges.append((x["start_sector"],x["end_sector_ceil"],x["path"]))
        ranges.sort()
        merged=[]
        for a,b,n in ranges:
            if not merged or a>merged[-1]["end"]:
                merged.append({"start":a,"end":b,"paths":[n]})
            else:
                merged[-1]["end"]=max(merged[-1]["end"],b);merged[-1]["paths"].append(n)
        report["merged_file_sector_ranges"]=merged
        # DATA0 end and file entries around the interval immediately after DATA0
        target=next((x for x in report["files"] if x["path"].upper()=="DATA0.DAT"),None)
        report["data0"]=target
        if target:
            end=target["end_sector_ceil"]
            later=[x for x in report["files"] if x["start_sector"]>=end]
            overlapping=[x for x in report["files"] if x["start_sector"]<end<x["end_sector_ceil"]]
            report["files_starting_after_data0"] = sorted(later,key=lambda x:x["start_sector"])
            report["files_overlapping_data0_end"] = overlapping
            # nearest following extent and rough gap
            nexts=[x for x in report["files"] if x["start_sector"]>=end and x["size"]>0]
            if nexts:
                nxt=min(nexts,key=lambda x:x["start_sector"])
                report["nearest_following_file"]={"path":nxt["path"],"start_sector":nxt["start_sector"],
                    "gap_sectors":nxt["start_sector"]-end,"gap_bytes":(nxt["start_sector"]-end)*SEC}
            else:report["nearest_following_file"]=None
            report["data0_end_sector"]=end
            report["sectors_after_data0_to_volume_end"]=report["iso_sectors"]-end
    out=Path(args.out) if args.out else iso.with_name("ScanISO9660Extents_report.json")
    out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print("ISO bytes:",total,"sectors:",report["iso_sectors"])
    print("Files:",len(report["files"]),"Directories:",len(report["directories"]))
    print("DATA0:",report.get("data0"))
    print("Nearest file after DATA0:",report.get("nearest_following_file"))
    print("Warnings:",len(report["warnings"]))
    print("Report:",out)
if __name__=="__main__":main()
