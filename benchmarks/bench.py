#!/usr/bin/env python3
"""Measure complete batches on a dedicated Linux setup-demo worker."""
import argparse
import concurrent.futures as futures
import contextlib
import json
import os
import platform
import random
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from client import Client

WORK = "awk 'BEGIN{for(i=0;i<80000;i++) n+=i%31; print n}' >src/bench.out; test -s src/bench.out"

def cmd(*args, **kw):
    result = subprocess.run(list(map(str,args)),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,**kw)
    if result.returncode: raise RuntimeError(f"{args}: {result.stderr}")
    return result.stdout.strip()

def checkpoint(project, cg, pid):
    os.sync()
    groups = cmd("btrfs","filesystem","df","--raw",project)
    items = re.findall(r"^(Data|Metadata|System|Data\+Metadata), (single|DUP):.*?used=(\d+)",groups,re.M)
    if not items or len(items)!=len([s for s in groups.splitlines() if not s.startswith("GlobalReserve")]):
        raise RuntimeError("disk accounting requires a single-device single/DUP fixture: "+groups)
    mem = Path("/proc/meminfo").read_text()
    pss = Path(f"/proc/{pid}/smaps_rollup").read_text()
    return {"allocated_used_bytes":sum(int(n)*(2 if profile=="DUP" else 1) for _,profile,n in items),
            "mem_available_bytes":int(re.search(r"MemAvailable:\s+(\d+)",mem)[1])*1024,
            "worker_pss_bytes":int(re.search(r"\bPss:\s+(\d+)",pss)[1])*1024,
            "worker_cgroup_bytes":int((cg/"memory.current").read_text())}

def delta(a,b):
    return {k:b[k]-a[k] for k in a}

def timed(fn):
    start=time.perf_counter_ns()
    result=fn()
    return (time.perf_counter_ns()-start)/1e6,result

def parallel(fn,n):
    with futures.ThreadPoolExecutor(n) as pool:
        return list(pool.map(fn,range(n)))

def batch(method,n,ctx,clients,pcmd,tag,scratch):
    root,cg,pid=ctx
    count=max(2,n)
    names=[f"option{i}" for i in range(count)]
    created=[]
    session=None
    def create():
        nonlocal session
        if method=="bunshin":
            session=clients[0].call("snapshot",branches=names)["session"]
        elif method=="copy":
            for i in range(count):
                dest=scratch/f"copy{i}"
                dest.mkdir();created.append(dest)
                cmd("cp","-a","--reflink=never",root/"src",root/"deps",dest)
        else:
            for _ in range(count):
                created.append(cmd(*pcmd,"create","--pull=never","--network=none","--cap-drop=ALL",
                                   "--security-opt=no-new-privileges","--memory=96m","--pids-limit=48",
                                   "--cpus=1","--workdir=/work",tag,"/bin/sh","-ec",WORK))
    def run(i):
        if method=="bunshin":
            r=clients[i].call("run",session=session,branch=names[i],argv=["/bin/sh","-ec",WORK])
            if r["exit_code"]!=0: raise RuntimeError(str(r))
            return r["peak_memory_bytes"]
        if method=="copy": cmd("busybox","sh","-ec",WORK,cwd=created[i])
        else: cmd(*pcmd,"start","--attach",created[i])
    def clean():
        nonlocal session
        if session:
            clients[0].call("discard",session=session);session=None
        while created:
            item=created[-1]
            if method=="copy": shutil.rmtree(item)
            else: cmd(*pcmd,"rm","-f",item)
            created.pop()
    before=checkpoint(*ctx)
    try:
        create_ms,_=timed(create)
        idle=checkpoint(*ctx)
        run_ms,peaks=timed(lambda:parallel(run,n))
        after=checkpoint(*ctx)
        clean_ms,_=timed(clean)
        # Measure a subsequent host sync separately from logical destruction.
        drain_ms,_=timed(os.sync)
        return {"method":method,"parallel":n,"environments":count,"create_ms":create_ms,
                "execute_batch_ms":run_ms,"jobs_per_s":n*1000/run_ms,"cleanup_ms":clean_ms,
                "post_cleanup_sync_ms":drain_ms,"idle_delta":delta(before,idle),
                "after_jobs_delta":delta(before,after),"job_memory_peaks_bytes":peaks}
    finally:
        clean()

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--config",type=Path,default=Path.home()/".config/bunshin/worker.json")
    p.add_argument("--rounds",type=int,default=5);p.add_argument("--widths",type=int,nargs="+",default=[1,2,4])
    p.add_argument("--mib",type=int,default=32);p.add_argument("--methods",nargs="+",choices=["copy","podman","bunshin"],default=["bunshin","copy","podman"])
    args=p.parse_args();cfg=json.loads(args.config.read_text());root=Path(cfg["project"]);base=root.parent
    assert (base/"bunshin-demo").is_file() and 1<=args.rounds<=100 and 1<=args.mib<=1024
    assert all(1<=n<=min(16,cfg["slots"]) for n in args.widths)
    pid=int(cmd("systemctl","--user","show","-p","MainPID","--value","bunshin.service"))
    ctx=(root,Path(cfg["cgroup"]),pid)
    with tempfile.TemporaryDirectory(dir=base) as tmp, tempfile.TemporaryDirectory(dir=root/"deps") as fixture, contextlib.ExitStack() as stack:
        scratch=Path(tmp);rng=random.Random(124)
        for i in range(args.mib*4):
            (Path(fixture)/str(i)).write_bytes(rng.randbytes(262144))
        clients=[stack.enter_context(Client()) for _ in range(max(args.widths))]
        # A private Podman store on the same measured Btrfs volume.
        rt=Path(stack.enter_context(tempfile.TemporaryDirectory(dir=os.environ["XDG_RUNTIME_DIR"])))
        store=scratch/"store"
        pcmd=["podman","--root",str(store),"--runroot",str(rt/"run"),"--tmpdir",str(rt/"tmp"),"--storage-driver","vfs"]
        tag="localhost/bunshin-fixture:v1"
        if "podman" in args.methods:
            tar=scratch/"image.tar"
            def image_entry(item):
                item.uid=item.gid=0
                item.uname=item.gname="root"
                if item.isdir(): item.mode=0o755
                elif item.isfile(): item.mode=0o755 if item.mode & 0o111 else 0o644
                return item
            with tarfile.open(tar,"w") as f:
                f.add(cfg["rootfs"],arcname=".",filter=image_entry)
                for name in ["src","deps"]: f.add(root/name,arcname="work/"+name,filter=image_entry)
            cmd(*pcmd,"import",tar,tag)
            stack.callback(cmd,*pcmd,"system","reset","--force")
        metadata={"kernel":platform.release(),"architecture":platform.machine(),"logical_cpus":os.cpu_count(),
                  "payload_mib":args.mib,"rounds":args.rounds,"btrfs":cmd("btrfs","version"),
                  "bubblewrap":cmd("bwrap","--version"),"podman":cmd("podman","--version") if "podman" in args.methods else None,
                  "scope":"local persistent MCP clients; cold image import excluded"}
        rows=[]
        for r in range(args.rounds):
            plan=[(m,n) for n in args.widths for m in args.methods];random.Random(124+r).shuffle(plan)
            for m,n in plan:
                row=batch(m,n,ctx,clients,pcmd,tag,scratch);row["round"]=r+1;rows.append(row)
                print(f"{m} width {n} round {r+1} complete",file=sys.stderr,flush=True)
        summary=[]
        for m in args.methods:
            for n in args.widths:
                group=[x for x in rows if x["method"]==m and x["parallel"]==n]
                summary.append(dict(method=m,parallel=n,**{k:statistics.median(r[k] for r in group)
                                    for k in ["create_ms","execute_batch_ms","jobs_per_s","cleanup_ms"]}))
        print(json.dumps({"metadata":metadata,"median":summary,"samples":rows},indent=2))
if __name__=="__main__": main()
