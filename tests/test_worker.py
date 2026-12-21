"""Linux integration suite. Requires the dedicated setup-demo fixture."""
import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from client import Client

def other_run(session, branch, script, **kw):
    with Client() as c:
        return c.call("run",session=session,branch=branch,argv=["/bin/sh","-ec",script],**kw)

class Worker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg=json.loads((Path.home()/".config/bunshin/worker.json").read_text())
        cls.original=Path(cls.cfg["project"]);cls.state=Path(cls.cfg["state"])
        if not (cls.original.parent/"bunshin-demo").is_file():
            raise RuntimeError("requires disposable setup-demo fixture")

    def setUp(self):
        self.c=Client()
        self.s=self.c.call("snapshot",branches=["a","b"])["session"]
        self.closed=False
    def tearDown(self):
        try:
            if not self.closed: self.c.call("discard",session=self.s)
        finally: self.c.__exit__(None,None,None)
    def run_a(self,script,**kw):
        return self.c.call("run",session=self.s,branch="a",argv=["/bin/sh","-ec",script],**kw)

    def test_shared_baseline_and_scoped_publication(self):
        target=self.original/"src/integration-added"
        self.assertFalse(target.exists())
        try:
            self.assertEqual(self.run_a("test ! -e hidden; test ! -e /srv; test ! -e /home; "
                "test \"$(cat deps/seed)\" = 'uncommitted seed'; echo a >src/integration-added; echo cached >deps/seed")["exit_code"],0)
            self.assertEqual(other_run(self.s,"b","test ! -e src/integration-added; cat deps/seed")["stdout"],"uncommitted seed\n")
            self.assertFalse(target.exists())
            r=self.c.call("report",session=self.s,branch="a")
            self.assertEqual(r["changes"]["total_changes"],1)
            self.assertGreater(r["runs"][0]["peak_memory_bytes"],0)
            self.c.call("select",session=self.s,branch="a");self.closed=True
            self.assertEqual(target.read_text(),"a\n")
            self.assertEqual((self.original/"deps/seed").read_text(),"uncommitted seed\n")
            self.assertFalse((self.state/self.s).exists())
        finally: target.unlink(missing_ok=True)

    def test_conflict_preserves_original(self):
        target=self.original/"src/conflict-test"
        self.assertFalse(target.exists())
        try:
            self.assertEqual(self.run_a("echo trial >src/conflict-test")["exit_code"],0)
            target.write_text("concurrent edit")
            with self.assertRaisesRegex(RuntimeError,"conflict"):
                self.c.call("select",session=self.s,branch="a")
            self.assertEqual(target.read_text(),"concurrent edit")
        finally: target.unlink(missing_ok=True)

    def test_timeout_log_budget_and_failure(self):
        r=self.run_a("sleep 10",timeout_s=1)
        self.assertEqual(r["status"],"timeout")
        r=self.run_a("yes x | head -c 180000; echo diagnostic >&2; exit 7")
        self.assertTrue(r["output_truncated"]);self.assertEqual(len(r["stdout"]),32768)
        self.assertEqual(r["stderr"],"diagnostic\n");self.assertEqual(r["exit_code"],7)

    def test_concurrent_cancel_and_busy_branch(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            future=pool.submit(other_run,self.s,"a","sleep 25")
            for _ in range(120):
                status=self.c.call("status",session=self.s)
                if any(b["active"] for b in status["branches"]):break
                time.sleep(.05)
            else:self.fail("job did not start")
            with self.assertRaisesRegex(RuntimeError,"busy"):
                self.run_a("true")
            with self.assertRaisesRegex(RuntimeError,"busy"):
                self.c.call("select",session=self.s,branch="a")
            self.assertEqual(other_run(self.s,"b","echo independent")["exit_code"],0)
            self.c.call("cancel",session=self.s,branch="a")
            self.assertEqual(future.result()["status"],"cancelled")

    def test_expiry_and_malformed_parameters(self):
        with self.assertRaisesRegex(RuntimeError,"invalid tool arguments"):
            self.c.call("run",session=self.s,branch="a",argv=["true"],directory="/")
        with self.assertRaisesRegex(RuntimeError,"unknown branch"):
            self.c.call("report",session=self.s,branch="../baseline")
        self.assertEqual(len(self.c.request("tools/list",{})["tools"]),8)
        os.utime(self.state/self.s/"lease",(1,1))
        r=self.c.call("gc")
        self.assertFalse(r["errors"])
        self.assertFalse((self.state/self.s).exists());self.closed=True

    def test_frozen_toolchain_and_environment(self):
        marker=Path(self.cfg["rootfs"])/"post-snapshot-marker"
        self.assertFalse(marker.exists())
        try:
            marker.write_text("new host state")
            r=self.run_a('test ! -e /post-snapshot-marker; test -z "${SSH_AUTH_SOCK:-}"; grep ^CapEff: /proc/self/status')
            self.assertEqual(r["exit_code"],0)
            self.assertEqual(int(r["stdout"].split()[1],16),0)
        finally: marker.unlink(missing_ok=True)

    def test_journal_replay_after_one_file_landed(self):
        import fcntl
        first=self.original/"src/replay-a";second=self.original/"src/replay-b"
        self.assertFalse(first.exists() or second.exists())
        try:
            self.assertEqual(self.run_a("echo first >src/replay-a; echo second >src/replay-b")["exit_code"],0)
            changes=self.c.call("report",session=self.s,branch="a")["changes"]["paths"]
            # Materialize the persisted state at the exact process-death boundary.
            with (self.state/self.s/"lock").open("r") as lease:
                fcntl.flock(lease,fcntl.LOCK_EX)
                (self.state/self.s/"journal").write_text(json.dumps({"branch":"a","edits":changes}))
                first.write_text("first\n")
                first.chmod(next(x["new"]["mode"] for x in changes if x["path"]=="src/replay-a"))
            outcome=self.c.call("gc")
            self.assertFalse(outcome["errors"])
            self.assertFalse((self.state/self.s).exists());self.closed=True
            self.assertEqual(second.read_text(),"second\n")
        finally:
            first.unlink(missing_ok=True);second.unlink(missing_ok=True)

    @unittest.skipUnless(os.getenv("BUNSHIN_RESTART_TESTS")=="1","opt in on a disposable worker")
    def test_worker_death_reaps_commands(self):
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            future=pool.submit(other_run,self.s,"a","sleep 45")
            for _ in range(120):
                if (self.state/self.s/"records/a/active").exists(): break
                time.sleep(.1)
            else: self.fail("job did not start")
            subprocess.run(["systemctl","--user","kill","--kill-who=main","--signal=SIGKILL","bunshin"],check=True)
            with self.assertRaises((RuntimeError,BrokenPipeError)):
                future.result(timeout=20)
        self.c.__exit__(None,None,None)
        for _ in range(100):
            if subprocess.run(["systemctl","--user","is-active","--quiet","bunshin"]).returncode==0:
                try:
                    self.c=Client();break
                except RuntimeError: pass
            time.sleep(.15)
        else: self.fail("worker did not restart")
        r=self.c.call("report",session=self.s,branch="a")
        self.assertEqual(r["runs"][-1]["status"],"interrupted")
        self.assertEqual(self.run_a("true")["exit_code"],0)

if __name__=="__main__":unittest.main(verbosity=2)
