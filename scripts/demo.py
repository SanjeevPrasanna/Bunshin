"""Run on the disposable setup-demo fixture. Compare two stable deduplication algorithms."""
import argparse
import concurrent.futures
import json
from pathlib import Path
from client import Client

IMPLEMENTATIONS = {
    "shell": """sep='
'
seen="$sep"
while IFS= read -r word || [ -n "$word" ]; do
    case "$seen" in *"$sep$word$sep"*) continue;; esac
    printf '%s\\n' "$word"
    seen="$seen$word$sep"
done
""",
    "awk": """awk '!seen[$0]++'
""",
}
def checked(run):
    if run["status"] != "exited" or run["exit_code"] != 0:
        raise RuntimeError(str(run))
    return run

def trial(session, name):
    with Client() as c:
        def run(script):
            return checked(c.call("run",session=session,branch=name,argv=["/bin/sh","-ec",script]))
        run("cat >src/unique.sh <<'IMPL'\n"+IMPLEMENTATIONS[name]+"IMPL\n"
            "test \"$(cat deps/seed)\" = 'uncommitted seed'\ntest ! -e hidden\n"
            "printf 'oak\\npine\\noak\\n' | sh src/unique.sh >/tmp/got\n"
            "printf 'oak\\npine\\n' > /tmp/want\ncmp /tmp/want /tmp/got")
        measured=run("awk 'BEGIN { for(i=0;i<1600;i++) print i%200 }' >/tmp/data\n"
                     "sh src/unique.sh </tmp/data >/tmp/result\n"
                     "seq 0 199 >/tmp/want\ncmp /tmp/result /tmp/want")
        report=c.call("report",session=session,branch=name)
        return {"branch":name,"cpu_us":measured["cpu_us"],"wall_us":measured["wall_us"],
                "peak_memory_bytes":measured["peak_memory_bytes"],"diff":report["changes"]["diff"]}

def demo(config):
    cfg=json.loads(Path(config).read_text())
    root=Path(cfg["project"])
    assert (root.parent/"bunshin-demo").is_file(), "expected disposable demo"
    original=(root/"src/unique.sh").read_bytes()
    with Client() as c:
        s=c.call("snapshot",branches=list(IMPLEMENTATIONS))["session"]
        try:
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                results=list(pool.map(lambda n:trial(s,n), IMPLEMENTATIONS))
            assert (root/"src/unique.sh").read_bytes()==original
            winner=min(results,key=lambda r:(r["cpu_us"],r["branch"]))["branch"]
            selected=c.call("select",session=s,branch=winner)
            assert (root/"src/unique.sh").read_text()==IMPLEMENTATIONS[winner]
            assert not (Path(cfg["state"])/s).exists()
            return {"trials":results,"selected":selected}
        except BaseException:
            try: c.call("discard",session=s)
            except RuntimeError: pass
            raise

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--config",default=str(Path.home()/".config/bunshin/worker.json"))
    print(json.dumps(demo(p.parse_args().config),indent=2))
