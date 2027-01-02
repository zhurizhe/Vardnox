import sqlite3, sys, unittest
from pathlib import Path
from types import SimpleNamespace
ROOT = Path.cwd()
sys.path.insert(0,str(ROOT))
from vardnox.dot import store
from vardnox.core import outbox
assert Path(store.__file__).resolve()==ROOT/"vardnox/dot/store.py"
BIND=("A-test","T-test","U-test","B-test")
class ReplyCases(unittest.TestCase):
 def setUp(self):
  self.db=sqlite3.connect(":memory:")
  self.db.row_factory=sqlite3.Row
  self.addCleanup(self.db.close)
  store.migrate(self.db)
  self.db.executescript("""
  CREATE TABLE deliveries (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER,event_id TEXT,
  app_id TEXT NOT NULL,team_id TEXT NOT NULL,user_id TEXT NOT NULL,bot_id TEXT NOT NULL,
  channel TEXT NOT NULL,thread_ts TEXT,category TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,
  state TEXT NOT NULL DEFAULT 'pending',not_before REAL NOT NULL DEFAULT 0,remote_ts TEXT,reason TEXT,
  display_kind TEXT,body_version TEXT,payload TEXT,created REAL NOT NULL,updated REAL NOT NULL);
  CREATE UNIQUE INDEX delivery_key ON deliveries(app_id,team_id,user_id,bot_id,COALESCE(event_id,''),COALESCE(task_id,0),category,version);
  """)
  self.db.execute("CREATE TABLE IF NOT EXISTS dot_delivery_owners(delivery_id INTEGER PRIMARY KEY,owner TEXT NOT NULL,scope TEXT NOT NULL)")
  self.state=SimpleNamespace(db=self.db)
  self.owner=store.owner_key(BIND,"D-test")
 def row(self,i,event,owner=None,scope="main"):
  owner=owner or self.owner
  _,channel=store.binding_for(owner)
  self.db.execute("INSERT INTO dot_inbox(id,owner,scope,event_id,branch,text,channel,thread_ts,created) values(?,?,?,?,1,?,?,?,200)",(i,owner,scope,event,"test",channel,"",))
  return self.db.execute("select * from dot_inbox where id=?",(i,)).fetchone()
 def get(self,i):
  return self.db.execute("select * from deliveries where id=?",(i,)).fetchone()
 def old(self):
  old=outbox.create_delivery(self.db,task_id=None,event_id="dot:46",binding=BIND,channel="D-test",thread_ts="",category="dot",payload="OLD_REPLY",now=100)
  outbox.mark_sent(self.db,old,"100.01",101)
  return old
 def test_reproduce(self):
  old=self.old(); row=self.row(46,"Ev-new")
  new=store.reply(self.state,row,"NEW_REPLY",now=201)
  self.assertNotEqual(new,old,"LEGACY_RECEIPT_COLLISION")
  self.assertEqual((self.get(old)["payload"],self.get(old)["state"]),("OLD_REPLY","sent"))
  self.assertEqual((self.get(new)["payload"],self.get(new)["state"]),("NEW_REPLY","pending"))
  self.assertEqual(self.db.execute("select response from dot_inbox where id=46").fetchone()[0],"NEW_REPLY")
  print("REPLY_COLLISION_FIXED")
 def test_adjacent(self):
  row=self.row(1,"Ev-same");a=store.reply(self.state,row,"ONE",now=201)
  b=store.reply(self.state,row,"ONE",now=202)
  self.assertEqual(a,b)
  row2=self.row(2,"Ev-different");z=store.reply(self.state,row2,"TWO",now=203)
  self.assertNotEqual(a,z)
  self.assertEqual(self.get(z)["payload"],"TWO")
  print("REPLY_IDEMPOTENT_PASS")
 def test_renumbered_event(self):
  row=self.row(10,"Ev-stable");a=store.reply(self.state,row,"ONE",now=201)
  self.db.execute("UPDATE dot_inbox SET id=11 WHERE id=10")
  row=self.db.execute("select * from dot_inbox where id=11").fetchone()
  b=store.reply(self.state,row,"ONE",now=203)
  self.assertEqual(a,b,"EVENT_IDENTITY_CHANGED_AFTER_RENUMBER")
  print("RENUMBERED_EVENT_PASS")
if __name__=="__main__":unittest.main(verbosity=2)
