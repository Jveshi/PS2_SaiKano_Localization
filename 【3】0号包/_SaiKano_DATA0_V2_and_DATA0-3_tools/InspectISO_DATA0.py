#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only ISO9660 diagnostic for the SaiKano DATA0.DAT rebuild plan.
Does not modify the ISO or any DATA0 file.
"""
import argparse, json, struct
from pathlib import Path

SEC = 2048

def u32le(b, o): return struct.unpack_from("<I", b, o)[0]
def u32be(b, o): return struct.unpack_from(">I", b, o)[0]

def both32(b, o):
    return {"little": u32le(b, o), "big": u32be(b, o+4)}

def read_record(buf, i):
    ln = buf[i]
    if ln == 0: return None
    if ln < 34 or i + ln > len(buf): return {"bad": True, "length": ln}
    r = buf[i:i+ln]
    nlen = r[32]
    if 33+nlen > ln: return {"bad": True, "length": ln}
    raw = r[33:33+nlen]
    if raw == b"\x00": name = "."
    elif raw == b"\x01": name = ".."
    else:
        name = raw.decode("ascii", "replace").split(";")[0]
    return {"length":ln, "name":name, "extent":both32(r,2),
            "size":both32(r,10), "flags":r[25], "record_offset_in_buffer":i}

def main():
    ap=argparse.ArgumentParser(description="Read-only ISO9660 DATA0.DAT structure report")
    ap.add_argument("iso", nargs="?", default=r"S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo.iso")
    ap.add_argument("--iso-path", default="DATA0.DAT")
    ap.add_argument("--out", default=None)
    args=ap.parse_args()
    path=Path(args.iso)
    if not path.is_file(): raise SystemExit("ISO not found: "+str(path))
    size=path.stat().st_size
    report={"iso":str(path),"file_size":size,"file_size_sectors_ceil":(size+SEC-1)//SEC,
            "file_size_sector_remainder":size%SEC,"descriptors":[],"target_path":args.iso_path,
            "directory_walk":[],"errors":[]}
    with path.open("rb") as f:
        pvd_root=None
        for lba in range(16,80):
            f.seek(lba*SEC); b=f.read(SEC)
            if len(b)<SEC or b[1:6]!=b"CD001": break
            typ=b[0]
            d={"lba":lba,"type":typ,"version":b[6]}
            if typ in (1,2):
                d["volume_space_size"]={"little":u32le(b,80),"big":u32be(b,84)}
                d["volume_set_size"]={"little":struct.unpack_from("<H",b,120)[0],"big":struct.unpack_from(">H",b,122)[0]}
                d["logical_block_size"]={"little":struct.unpack_from("<H",b,128)[0],"big":struct.unpack_from(">H",b,130)[0]}
                d["root_record"]=read_record(b,156)
                if typ==1 and pvd_root is None:
                    rr=d["root_record"]
                    pvd_root=(rr["extent"]["little"],rr["size"]["little"])
            report["descriptors"].append(d)
            if typ==255: break
        parts=[x for x in args.iso_path.replace("\\","/").split("/") if x]
        if not pvd_root: report["errors"].append("Primary Volume Descriptor/root directory not found")
        else:
            cur_lba,cur_size=pvd_root
            for depth,part in enumerate(parts):
                f.seek(cur_lba*SEC); directory=f.read(cur_size)
                matches=[]; i=0
                while i<len(directory):
                    if directory[i]==0:
                        i=((i//SEC)+1)*SEC
                        continue
                    rec=read_record(directory,i)
                    if not rec or rec.get("bad"):
                        report["errors"].append(f"Bad directory record at LBA {cur_lba}, offset {i}")
                        break
                    if rec["name"].casefold()==part.casefold():
                        rec["absolute_record_offset"]=cur_lba*SEC+i
                        matches.append(rec)
                    i+=rec["length"]
                report["directory_walk"].append({"directory_lba":cur_lba,"directory_size":cur_size,"component":part,"matches":matches})
                if len(matches)!=1:
                    report["errors"].append(f"Path component {part!r}: expected 1 match, found {len(matches)}")
                    break
                m=matches[0]
                if depth<len(parts)-1:
                    if not (m["flags"]&2): report["errors"].append(f"{part!r} is not a directory"); break
                    cur_lba=m["extent"]["little"]; cur_size=m["size"]["little"]
                else:
                    report["target_record"]=m
                    report["target_lba"]=m["extent"]["little"]
                    report["target_size"]=m["size"]["little"]
                    report["target_end_byte"]=m["extent"]["little"]*SEC+m["size"]["little"]
                    report["target_end_sector_ceil"]=(report["target_end_byte"]+SEC-1)//SEC
        # Report whether current DATA0 overlaps any content after it and whether append is possible.
        report["iso_end_sector_ceil"]=(size+SEC-1)//SEC
        report["append_alignment_bytes"]=(SEC-(size%SEC))%SEC
    out=Path(args.out) if args.out else path.with_name("InspectISO_DATA0_report.json")
    out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print("ISO:",path)
    print("Size:",size,"bytes; sectors ceil:",report["file_size_sectors_ceil"])
    print("Descriptors:",[(d["lba"],d["type"],d.get("volume_space_size")) for d in report["descriptors"]])
    print("DATA0 target:",report.get("target_lba"),"LBA,",report.get("target_size"),"bytes")
    print("DATA0 directory record byte offset:",report.get("target_record",{}).get("absolute_record_offset"))
    print("Report:",out)
    if report["errors"]:
        print("WARNINGS:")
        for e in report["errors"]: print(" -",e)

if __name__=="__main__": main()
