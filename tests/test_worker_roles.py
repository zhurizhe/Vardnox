"""Shared task database tests use no external services or model requests."""
import fcntl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from vardnox.core.state import State
from vardnox.core.policy import PolicyConfig
from vardnox.core.scheduler import work
from vardnox.core import quota, service_state
from vardnox.home import initialize


class WorkerRoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(self.temp)
        self.research = root / "research"
        self.chat = root / "chat"
        for home in (self.research, self.chat):
            initialize(home)
        self.database = self.research / "tasks/state.sqlite3"
        old = State(self.research)
        self.old = old.enqueue("research history", time.time()-10)
        old.db.execute("UPDATE tasks SET status=\x27succeeded\x27 WHERE id=?", (self.old,))
        old.db.close()
        for home, role, limit in ((self.research,"research",2),(self.chat,"chat",5)):
            (home/"config.toml").write_text(f"execution_enabled = true\ntimeout_seconds = 10\n[policy]\nfailure_threshold=1\ndaily_call_limit={limit}\n[task_queue]\nrole={role!r}\ndatabase={str(self.database)!r}\n")
        self.rs = State(self.research)
        self.cs = State(self.chat)
        self.addCleanup(self.rs.db.close)
        self.addCleanup(self.cs.db.close)
        self.now = time.time()

    def test_role_claim_recovery_and_policy(self):
        r = self.rs.enqueue("research", self.now-2)
        c = self.cs.enqueue("chat", self.now-1)
        self.assertEqual(self.cs.claim(self.now)["id"],c)
        self.assertEqual(self.rs.claim(self.now)["id"],r)
        self.rs.recover()
        self.assertEqual(self.cs.status(c)["status"],"running")
        self.assertEqual(self.rs.status(r)["status"],"interrupted")
        a = self.rs.enqueue("research failure", self.now)
        self.rs.claim(self.now)
        self.rs.reserve_attempt(a,PolicyConfig(1,2))
        self.rs.finish(a,"failed",error_code="process_exit")
        self.assertIn("consecutive_failures",self.rs.policy.reasons(self.now))
        self.cs.reserve_attempt(c,PolicyConfig(1,5))
        self.cs.finish(c,"succeeded",result="ok")
        self.assertEqual(self.cs.policy.snapshot(self.now)["used"],1)
        self.assertEqual(self.rs.policy.snapshot(self.now)["used"],1)
        self.assertEqual(self.cs.policy.reasons(self.now),[])
        self.assertEqual(self.rs.policy.snapshot(self.now)["daily_call_limit"],2)
        self.assertEqual(self.cs.policy.snapshot(self.now)["daily_call_limit"],5)

    def test_role_schedules(self):
        r=self.rs.add_schedule("research schedule","every","60",self.now-1)
        c=self.cs.add_schedule("chat schedule","every","60",self.now-1)
        self.rs.materialize(self.now)
        self.cs.materialize(self.now)
        self.assertEqual(self.rs.claim(self.now)["task"],"research schedule")
        self.assertEqual(self.cs.claim(self.now)["task"],"chat schedule")

    def test_roles_real_concurrent_workers_and_heartbeat(self):
        r=self.rs.enqueue("slow research",self.now-1)
        c=self.cs.enqueue("fast chat",self.now)
        entered=threading.Event(); release=threading.Event(); errors=[]
        slow=Mock(); fast=Mock(); fast.run.return_value="chat done"
        def wait_call(*args,**kwargs):
            entered.set()
            if not release.wait(8): raise RuntimeError("test release timeout")
            return "research done"
        slow.run.side_effect=wait_call
        def go(home,harness):
            state=State(home)
            try: work(home,state,lambda _:harness,once=True)
            except BaseException as e: errors.append(e)
            finally: state.db.close()
        t=threading.Thread(target=go,args=(self.research,slow)); t.start()
        try:
            self.assertTrue(entered.wait(4),errors)
            self.assertEqual(self.rs.status(r)["status"],"running")
            go(self.chat,fast)
            self.assertEqual(self.cs.status(c)["status"],"succeeded")
            self.assertEqual(self.rs.status(r)["status"],"running")
            self.assertEqual(service_state.worker_snapshot(self.rs.db,time.time(),role="research")["current_task"],r)
            self.assertEqual(service_state.worker_snapshot(self.rs.db,time.time(),role="chat")["status"],"stopped")
            self.assertEqual(errors,[])
        finally:
            release.set(); t.join(10)
        self.assertFalse(t.is_alive()); self.assertEqual(errors,[])
        self.assertEqual(self.rs.status(r)["status"],"succeeded")
        self.assertEqual(slow.run.call_count,1); self.assertEqual(fast.run.call_count,1)

    def test_unscoped_worker_rejected(self):
        config=self.research/"config.toml"
        config.write_text("execution_enabled=true\ntimeout_seconds=5\n")
        with self.assertRaises(ValueError): State(self.research)


    def test_same_role_lock_is_shared_and_cross_role_charge_is_rejected(self):
        c=self.cs.enqueue("private",self.now)
        self.cs.claim(self.now)
        with self.assertRaisesRegex(RuntimeError,"no longer running"):
            self.rs.reserve_attempt(c,PolicyConfig(1,2))
        with self.rs.worker_lock.open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            duplicate=State(self.research)
            try:
                with self.assertRaisesRegex(RuntimeError,"already owns"):
                    work(self.research,duplicate,lambda _:Mock(),once=True)
            finally: duplicate.db.close()
        self.assertEqual(self.cs.status(c)["status"],"running")
        self.rs.finish(c,"failed",error_code="process_exit")
        self.assertEqual(self.cs.status(c)["status"],"running")

    def test_status_queries_are_deterministic_and_do_not_disclose_research_result(self):
        from acceptance_support import Instance
        f=Instance(self)
        f.config.write_text(f.config.read_text()+f"\n[task_queue]\nrole='chat'\ndatabase={str(self.database)!r}\n")
        f.db_path=self.database
        f.restart()
        r=self.rs.enqueue("RESEARCH_PRIVATE_PROMPT_SENTINEL",self.now-1)
        self.rs.db.execute("UPDATE tasks SET status='succeeded',result='RESEARCH_RESULT_SENTINEL' WHERE id=?",(r,))
        f.send("状态")
        f.send(f"状态 #{r}")
        records=f.state.db.execute("SELECT response FROM slack_queries ORDER BY id").fetchall()
        self.assertEqual(len(records),2)
        self.assertIn("聊天",records[0][0]); self.assertIn("研究",records[0][0]); self.assertIn(f"#{r}",records[1][0])
        self.assertNotIn("RESEARCH_PRIVATE_PROMPT_SENTINEL",str([x[0] for x in records]))
        self.assertNotIn("RESEARCH_RESULT_SENTINEL",str([x[0] for x in records]))
        self.assertEqual(f.harness.run.call_count,0)
