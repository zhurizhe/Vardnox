"""Trusted management boundary for Dot work.

All authoritative state changes for research execution go through this module:
claiming with leases, lease-checked progress/checkpoint/result reports, effect
registration, pause/cancel confirmation, recovery and the per-run history.
A research connection opened with ``restricted=True`` refuses direct writes at
the SQLite level, so an executor can only mutate state through these methods.
"""

from contextlib import contextmanager, nullcontext
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

from ..core import service_state
from ..core.governance import read_config
from ..core.policy import Policy, load_policy, utc_day
from ..editions.app_server import NativeError
from . import operations, store

DEFAULT_LEASE = 120
ACTIVE = ('claimed', 'running')
HELD = ('claimed', 'running', 'paused')
TERMINAL = ('succeeded', 'failed', 'cancelled', 'needs_review', 'blocked', 'released')


class LeaseError(ValueError):
    """Stale executor, expired lease or already-terminal run."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def lease_seconds(config):
    spec = config.get('dot', {})
    value = spec.get('lease_seconds', DEFAULT_LEASE)
    if type(value) is not int or not 1 <= value <= 3600:
        raise ValueError('invalid_lease_seconds')
    return value


def shared_used(db, now):
    day = utc_day(now)
    total = Policy(db, 'research').used(day) + Policy(db, 'chat').used(day)
    if db.execute('PRAGMA user_version').fetchone()[0] >= 11:
        total += Policy(db, 'development').used(day)
    return total


def source_for(db, task_id):
    return db.execute("""SELECT i.* FROM dot_task_meta m
        JOIN dot_owners o ON o.kind='task' AND o.record_id=m.task_id
        JOIN dot_inbox i ON i.id=m.origin_inbox AND i.owner=o.owner AND i.scope=o.scope
        WHERE m.task_id=?""", (task_id,)).fetchone()


def permitted(home, config, job, source):
    permission = 'schedules' if job['schedule_id'] is not None else 'tasks'
    if job.get('execution_mode') == 'development' or job.get('queue_role') == 'development':
        if 'development' not in operations.permissions(config):
            return False
    return (source is not None and store.authorised(home, source['owner'])
            and permission in operations.permissions(config))


def run_record(db, run_id):
    row = db.execute('SELECT * FROM dot_runs WHERE id=?', (run_id,)).fetchone()
    return dict(row) if row else None


def current_run(db, task_id):
    row = db.execute("""SELECT * FROM dot_runs WHERE task_id=?
        AND status IN ('claimed','running','paused','blocked') ORDER BY id DESC LIMIT 1""",
                     (task_id,)).fetchone()
    return dict(row) if row else None


class Management:
    def __init__(self, home, state):
        self.home, self.state = home, state
        self.restricted = bool(getattr(state, 'restricted', False))
        self._own = None
        self._lock = threading.RLock()

    def _connection(self):
        if not self.restricted:
            return self.state.db
        if self._own is None:
            conn = sqlite3.connect(self.state.database, timeout=10, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=5000')
            self._own = conn
        return self._own

    def close(self):
        if self._own is not None:
            self._own.close()
            self._own = None

    @contextmanager
    def transaction(self):
        conn = self._connection()
        if not self.restricted:
            with self.state.write_transaction():
                yield conn
            return
        with self._lock:
            if conn.in_transaction:
                yield conn
                return
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            else:
                conn.execute('COMMIT')

    def materialize(self, now):
        """Generate due windows on behalf of research without a direct writer."""
        with self.transaction() as db:
            proxy = SimpleNamespace(db=db, write_transaction=nullcontext,
                                    policy=Policy(db, 'research'))
            return operations.materialize(self.home, proxy, now)

    # ------------------------------------------------------------------ claims
    def claim(self, config, *, now=None, actor='research', materialize=True):
        """Pick one executable item from the research and development queues.

        One global background slot is preserved. Each role is gated by its own
        failure ledger, development stays closed unless explicitly enabled, and
        a blocked role never starves the other queue.
        """
        from . import development
        now = time.time() if now is None else now
        if materialize:
            self.materialize(now)
        with self.transaction() as db:
            # An orphan may still be active. Operator reconciliation is required.
            if db.execute("SELECT 1 FROM dot_job_runs WHERE stage='uncertain' AND closed=0").fetchone():
                return None
            if db.execute("SELECT 1 FROM dot_runs WHERE status IN ('claimed','running')").fetchone():
                return None
            if db.execute("SELECT 1 FROM tasks t JOIN dot_task_meta m ON m.task_id=t.id "
                          "WHERE t.status='running' AND t.queue_role IN ('research','development')").fetchone():
                return None
            settings = load_policy(config)
            policies = {role: Policy(db, role) for role in ('research', 'development')}
            for policy in policies.values():
                policy.configure(settings, now)
            role_reasons = {role: policy.reasons(now) for role, policy in policies.items()}
            try:
                dev_enabled = development.enabled(config)
            except ValueError:
                dev_enabled = False
            allowed = operations.permissions(config)
            used = shared_used(db, now)
            candidates = db.execute("""SELECT t.id,t.queue_role FROM tasks t
                JOIN dot_task_meta m ON m.task_id=t.id
                LEFT JOIN schedules s ON s.id=t.schedule_id
                WHERE t.status IN ('queued','deferred') AND t.due<=?
                AND t.queue_role IN ('research','development')
                AND m.cancel_requested=0 AND m.pause_requested=0
                AND (s.id IS NULL OR s.auto_pause_reason IS NULL)
                ORDER BY CASE m.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,
                         t.due, t.id""", (now,)).fetchall()
            for item in candidates:
                task_id, role = item['id'], item['queue_role']
                if role == 'development' and (not dev_enabled or 'development' not in allowed):
                    continue
                if any(reason != 'daily_budget' for reason in role_reasons.get(role, ())):
                    continue
                job = operations.task_record(db, task_id)
                source = source_for(db, task_id)
                if job is None:
                    continue
                if role == 'development':
                    if job['schedule_id'] is not None or job['execution_mode'] != 'development':
                        continue
                    if self._dev_expired(db, task_id, now):
                        continue
                if not permitted(self.home, config, job, source):
                    continue
                if job['execution_mode'] != 'script' and used >= settings.daily_call_limit:
                    continue
                lease = lease_seconds(config)
                paused = db.execute("""SELECT * FROM dot_runs WHERE task_id=?
                    AND status IN ('paused','blocked') ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
                if paused:
                    run_id, lease_gen = paused['id'], paused['lease_gen'] + 1
                    db.execute("""UPDATE dot_runs SET status='running',stage='resumed',lease_gen=?,
                        lease_until=?,updated=?,executor=?,error_code=NULL,finished=NULL,closed=0 WHERE id=?""",
                               (lease_gen, now + lease, now, job['execution_mode'], run_id))
                else:
                    attempt_no = db.execute("SELECT coalesce(max(attempt_no),0)+1 FROM dot_runs WHERE task_id=?",
                                            (task_id,)).fetchone()[0]
                    lease_gen = 1
                    run_id = db.execute("""INSERT INTO dot_runs(task_id,attempt_no,executor,lease_gen,
                        lease_until,status,stage,claim_actor,created,updated)
                        VALUES(?,?,?,?,?,'running','claimed',?,?,?)""",
                                        (task_id, attempt_no, job['execution_mode'], lease_gen,
                                         now + lease, role, now, now)).lastrowid
                db.execute("UPDATE tasks SET status='running',started=? WHERE id=?", (now, task_id))
                db.execute("""INSERT OR REPLACE INTO dot_job_runs(task_id,stage,native_thread,native_turn,
                    attempt_id,supplement_seen,progress_count,delivery_id,closed,run_id)
                    VALUES(?,'claimed',NULL,NULL,NULL,?,0,NULL,0,?)""",
                           (task_id, len(job['supplement']), run_id))
                db.execute("UPDATE dot_schedule_windows SET status='running' WHERE task_id=?", (task_id,))
                if job['notify'] == 'always' and not db.execute(
                        "SELECT 1 FROM deliveries WHERE task_id=? AND category='dot'", (task_id,)).fetchone():
                    store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:receipt",
                                  f"任务 #{task_id} · 已接收", task_id=task_id)
                run = run_record(db, run_id)
                return dict(job=operations.task_record(db, task_id), source=dict(source), run=run)
        return None

    def _dev_expired(self, db, task_id, now):
        row = db.execute("SELECT card FROM dot_dev_defs WHERE task_id=? ORDER BY revision DESC LIMIT 1",
                         (task_id,)).fetchone()
        if row is None:
            return True
        card = json.loads(row['card'])
        if card['budget']['deadline'] <= now:
            db.execute("UPDATE tasks SET status='blocked',error_code='deadline_expired',finished=? WHERE id=?",
                       (now, task_id))
            db.execute("""UPDATE dot_dev_workspaces SET status='isolated',updated=?
                WHERE task_id=? AND status IN ('reserved','prepared')""", (now, task_id))
            return True
        return False

    def verify(self, run_id, lease_gen, task_id, *, now=None, lease=None, renew=True):
        """Validate the executor binding, optionally extending its lease."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            run = db.execute('SELECT * FROM dot_runs WHERE id=? AND task_id=?', (run_id, task_id)).fetchone()
            if run is None or run['lease_gen'] != lease_gen or run['status'] != 'running':
                raise LeaseError('stale_executor')
            if run['lease_until'] is None or run['lease_until'] <= now:
                raise LeaseError('lease_expired')
            task = db.execute("""SELECT t.status,m.cancel_requested,m.pause_requested,m.supplement
                FROM tasks t JOIN dot_task_meta m ON m.task_id=t.id WHERE t.id=?""", (task_id,)).fetchone()
            if task is None or task['status'] != 'running':
                raise LeaseError('needs_review')
            if renew:
                db.execute('UPDATE dot_runs SET lease_until=?,updated=? WHERE id=?',
                           (now + (lease or DEFAULT_LEASE), now, run_id))
            return dict(run=dict(run), task=dict(task))

    def renew(self, run_id, lease_gen, task_id, *, lease, now=None):
        with self.transaction() as db:
            now = time.time() if now is None else now
            cur = db.execute("""UPDATE dot_runs SET lease_until=?,updated=? WHERE id=? AND task_id=?
                AND lease_gen=? AND status='running' AND lease_until>?""",
                             (now + lease, now, run_id, task_id, lease_gen, now))
            if not cur.rowcount:
                raise LeaseError('lease_expired')

    # --------------------------------------------------------------- reporting
    def mark_started(self, run, thread, turn, *, now=None):
        now = time.time() if now is None else now
        with self.transaction() as db:
            self._checked(db, run, now)
            db.execute('UPDATE dot_runs SET native_thread=?,native_turn=?,updated=? WHERE id=?',
                       (thread, turn, now, run['id']))
            db.execute('UPDATE dot_job_runs SET native_thread=?,native_turn=? WHERE run_id=?',
                       (thread, turn, run['id']))

    def progress(self, run, job, source, text, event_id, *, now=None, generation=None):
        now = time.time() if now is None else now
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError('invalid_progress')
        with self.transaction() as db:
            self._checked(db, run, now)
            if job['id'] != run['task_id']:
                raise LeaseError('stale_executor')
            job = operations.task_record(db, run['task_id'])
            source = source_for(db, run['task_id'])
            if source is None or not store.authorised(self.home, source['owner']):
                raise LeaseError('permission_changed')
            row = db.execute('SELECT progress_count FROM dot_runs WHERE id=?', (run['id'],)).fetchone()
            if row['progress_count'] >= 20:
                return {'recorded': False, 'reason': 'progress_limit'}
            db.execute('UPDATE dot_runs SET progress=?,progress_at=?,progress_count=progress_count+1,updated=? WHERE id=?',
                       (text, now, now, run['id']))
            if generation:
                service_state.update_progress(db, job['id'], text)
            if job['notify'] == 'always':
                store.deliver(SimpleNamespace(db=db), source, f"dot-job:{job['id']}:progress:{event_id}",
                              f"任务 #{job['id']} · running\n{text}", full=False,
                              task_id=job['id'], now=now)
            return {'recorded': True, 'task_id': job['id'], 'run_id': run['id']}

    def checkpoint(self, run, payload, *, now=None):
        now = time.time() if now is None else now
        if not isinstance(payload, str) or len(payload) > 8000:
            raise ValueError('invalid_checkpoint')
        with self.transaction() as db:
            self._checked(db, run, now)
            db.execute('UPDATE dot_runs SET checkpoint=?,updated=? WHERE id=?', (payload, now, run['id']))
        return {'recorded': True, 'run_id': run['id']}

    def read_control(self, run, job_id, supplement_seen, *, now=None):
        """Return pending supplement/pause/cancel signal for this bound run."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            self._checked(db, run, now)
            row = db.execute("""SELECT m.supplement,m.cancel_requested,m.pause_requested,r.supplement_seen
                FROM dot_task_meta m JOIN dot_job_runs r ON r.task_id=m.task_id
                WHERE m.task_id=? AND r.run_id=?""", (job_id, run['id'])).fetchone()
            if row is None:
                raise LeaseError('stale_executor')
            if row['cancel_requested']:
                return {'signal': 'cancel'}
            if row['pause_requested']:
                return {'signal': 'pause'}
            if len(row['supplement']) > (row['supplement_seen'] or 0):
                text = row['supplement'][row['supplement_seen'] or 0:]
                db.execute('UPDATE dot_job_runs SET supplement_seen=? WHERE task_id=? AND run_id=?',
                           (len(row['supplement']), job_id, run['id']))
                return {'signal': 'supplement', 'text': text}
            return {'signal': None}

    def _checked(self, db, run, now):
        row = db.execute('SELECT * FROM dot_runs WHERE id=? AND task_id=?', (run['id'], run['task_id'])).fetchone()
        if row is None or row['lease_gen'] != run['lease_gen'] or row['status'] != 'running':
            raise LeaseError('stale_executor')
        if row['lease_until'] is None or row['lease_until'] <= now:
            raise LeaseError('lease_expired')
        task = db.execute('SELECT status FROM tasks WHERE id=?', (run['task_id'],)).fetchone()
        if task is None or task['status'] != 'running':
            raise LeaseError('needs_review')
        return row

    def mark_stage(self, run, stage, *, now=None):
        if run is None:
            return
        now = time.time() if now is None else now
        with self.transaction() as db:
            self._checked(db, run, now)
            db.execute('UPDATE dot_runs SET stage=?,updated=? WHERE id=?', (stage, now, run['id']))
            db.execute('UPDATE dot_job_runs SET stage=? WHERE run_id=?', (stage, run['id']))

    def set_task(self, generation, task_id, deadline, text, *, now=None):
        with self.transaction() as db:
            service_state.set_task(db, generation, task_id, deadline, text, now=now)

    def clear_task(self, generation, *, now=None):
        with self.transaction() as db:
            service_state.clear_task(db, generation, now=now)

    def begin_execution(self, run, job, config, *, now=None, role='research'):
        """Reserve one model attempt for this run and mark the execution stage."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            self._checked(db, run, now)
            if job['id'] != run['task_id']:
                raise LeaseError('stale_executor')
            current = operations.task_record(db, run['task_id'])
            if current['cancel_requested'] or current['pause_requested']:
                raise NativeError('cancelled' if current['cancel_requested'] else 'pause_requested')
            from . import budget
            proxy = SimpleNamespace(db=db, write_transaction=nullcontext)
            attempt = budget.reserve(proxy, config, task_id=job['id'], run_id=run['id'], role=role)
            db.execute("UPDATE dot_job_runs SET stage='starting',attempt_id=?,supplement_seen=? WHERE run_id=?",
                       (attempt, len(job['supplement']), run['id']))
            db.execute("UPDATE dot_runs SET stage='starting',updated=? WHERE id=?", (now, run['id']))
            return attempt

    # ---------------------------------------------------------------- effects
    def begin_effect(self, run, business_key, digest, intent, *, now=None):
        now = time.time() if now is None else now
        if not isinstance(business_key, str) or not business_key or len(business_key) > 256:
            raise ValueError('invalid_business_key')
        with self.transaction() as db:
            self._checked(db, run, now)
            job = operations.task_record(db, run['task_id'])
            if job['cancel_requested'] or job['pause_requested']:
                raise LeaseError('cancelled' if job['cancel_requested'] else 'pause_requested')
            old = db.execute('SELECT * FROM dot_effects WHERE business_key=?', (business_key,)).fetchone()
            if old:
                if old['digest'] != digest or old['task_id'] != run['task_id']:
                    raise ValueError('effect_conflict')
                return dict(old, created_new=False)
            db.execute("""INSERT INTO dot_effects(business_key,run_id,task_id,digest,intent,status,created,updated)
                VALUES(?,?,?,?,?,'intended',?,?)""",
                       (business_key, run['id'], run['task_id'], digest, intent, now, now))
            return dict(business_key=business_key, status='intended', digest=digest, created_new=True)

    def complete_effect(self, run, business_key, digest, receipt, *, status='done',
                        error_code=None, now=None):
        now = time.time() if now is None else now
        with self.transaction() as db:
            self._checked(db, run, now)
            row = db.execute('SELECT * FROM dot_effects WHERE business_key=?', (business_key,)).fetchone()
            if row is None or row['digest'] != digest or row['task_id'] != run['task_id']:
                raise ValueError('effect_conflict')
            if row['status'] in ('done', 'failed'):
                if row['status'] == status and row['receipt'] == receipt:
                    return dict(row)
                raise ValueError('effect_conflict')
            db.execute('UPDATE dot_effects SET status=?,receipt=?,error_code=?,updated=? WHERE business_key=?',
                       (status, receipt, error_code, now, business_key))
            return dict(db.execute('SELECT * FROM dot_effects WHERE business_key=?', (business_key,)).fetchone())

    # ----------------------------------------------------------- pause / finish
    def pause_stop(self, run, *, closed=True, checkpoint=None, now=None, generation=None):
        """Executor reached a verified stop for a pause request."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            self._checked(db, run, now)
            task_id = run['task_id']
            job = operations.task_record(db, task_id)
            stored = db.execute('SELECT checkpoint FROM dot_runs WHERE id=?', (run['id'],)).fetchone()['checkpoint']
            if closed and job['cancel_requested']:
                return self._finish_tx(db, run, 'cancelled', None, 'cancelled', True, now,
                                       generation=generation)
            if not closed or not (checkpoint or stored):
                return self._finish_tx(db, run, 'needs_review', None, 'pause_unconfirmed', closed, now,
                                       generation=generation)
            db.execute('''UPDATE dot_runs SET status='paused',lease_until=NULL,closed=1,
                checkpoint=coalesce(?,checkpoint),updated=? WHERE id=?''', (checkpoint, now, run['id']))
            db.execute("UPDATE call_attempts SET outcome='paused',finished_at=? WHERE task_id=? AND run_id=? AND outcome='started'",
                       (now, task_id, run['id']))
            db.execute("UPDATE tasks SET status='paused',started=NULL WHERE id=?", (task_id,))
            db.execute("UPDATE dot_schedule_windows SET status='paused' WHERE task_id=?", (task_id,))
            db.execute("UPDATE dot_task_meta SET pause_requested=0,paused_from='running',version=version+1 WHERE task_id=?",
                       (task_id,))
            db.execute("UPDATE dot_job_runs SET stage='paused',closed=1 WHERE run_id=?", (run['id'],))
            if generation:
                service_state.clear_task(db, generation)
            return {'task_id': task_id, 'status': 'paused', 'run_id': run['id']}

    def blocked_stop(self, run, report, *, closed=True, now=None):
        """Record a verified stop with a structured blocked report."""
        now = time.time() if now is None else now
        if not isinstance(report, dict) or not isinstance(report.get('reason'), str) or not report['reason'].strip():
            raise ValueError('invalid_block_report')
        with self.transaction() as db:
            self._checked(db, run, now)
            if not closed:
                return self._finish_tx(db, run, 'needs_review', None, 'blocked_unconfirmed', False, now)
            body = json.dumps(report, ensure_ascii=False)
            db.execute("""UPDATE dot_runs SET status='blocked',result=?,error_code='blocked',
                lease_until=NULL,closed=1,updated=? WHERE id=?""", (body, now, run['id']))
            db.execute("UPDATE tasks SET status='blocked',result=?,error_code='blocked',finished=NULL WHERE id=?",
                       (body, run['task_id']))
            db.execute("UPDATE dot_schedule_windows SET status='blocked' WHERE task_id=?", (run['task_id'],))
            db.execute("UPDATE dot_job_runs SET stage='blocked',closed=1 WHERE run_id=?", (run['id'],))
            db.execute("""UPDATE call_attempts SET outcome='blocked',finished_at=?
                WHERE task_id=? AND run_id=? AND outcome='started'""", (now, run['task_id'], run['id']))
            job = operations.task_record(db, run['task_id'])
            source = source_for(db, run['task_id'])
            if (job is not None and job.get('queue_role') == 'development' and source is not None
                    and job['notify'] != 'none' and store.authorised(self.home, source['owner'])):
                body = (f"任务 #{run['task_id']} · blocked\n原因：{report['reason']}。"
                        "未继续执行，也未自动重试；恢复条件见阻塞记录。")
                store.deliver(SimpleNamespace(db=db), source, f"dot-job:{run['task_id']}:blocked",
                              body, full=False, task_id=run['task_id'], now=now)
            return {'task_id': run['task_id'], 'status': 'blocked', 'run_id': run['id']}

    def finish(self, run, status, text=None, code=None, *, closed=True, generation=None, now=None):
        now = time.time() if now is None else now
        with self.transaction() as db:
            row = db.execute('SELECT * FROM dot_runs WHERE id=?', (run['id'],)).fetchone()
            if row is None or row['task_id'] != run['task_id'] or row['lease_gen'] != run['lease_gen']:
                raise LeaseError('stale_executor')
            if row['status'] in TERMINAL:
                if row['status'] == status:
                    return {'duplicate': True, 'task_id': run['task_id'], 'status': status}
                raise LeaseError('already_finished')
            if row['status'] == 'paused' and status not in ('cancelled', 'needs_review', 'failed'):
                raise LeaseError('stale_executor')
            self._checked(db, run, now)
            if not closed and status in ('succeeded', 'cancelled'):
                status, code = 'needs_review', code or 'close_unconfirmed'
            return self._finish_tx(db, run, status, text, code, closed, now, generation=generation)

    def quarantine_expired(self, run, *, closed, generation=None):
        """Only the supervisor can retire its own expired generation, never accept its output."""
        with self.transaction() as db:
            now = time.time()
            row = db.execute("""SELECT r.* FROM dot_runs r JOIN tasks t ON t.id=r.task_id
                WHERE r.id=? AND r.task_id=? AND r.lease_gen=? AND r.lease_until<=?
                AND r.status='running' AND t.status='running'""",
                (run['id'], run['task_id'], run['lease_gen'], now)).fetchone()
            if row is not None:
                self._finish_tx(db, row, 'needs_review', None, 'lease_expired', closed, now, generation)

    def _finish_tx(self, db, run, status, text, code, closed, now, generation=None):
        from ..core import outbox
        task_id = run['task_id']
        job = operations.task_record(db, task_id)
        source = source_for(db, task_id)
        if job and job.get('queue_role') == 'development' and status == 'needs_review':
            db.execute("UPDATE dot_dev_workspaces SET status='isolated',updated=? WHERE task_id=? AND status!='isolated'",
                       (now, task_id))
        db.execute('UPDATE tasks SET status=?,result=?,error_code=?,finished=? WHERE id=?',
                   (status, text, code, now, task_id))
        db.execute("""UPDATE dot_runs SET status=?,result=?,error_code=?,closed=?,finished=?,
            updated=?,lease_until=NULL,stage='finished' WHERE id=?""",
                   (status, text, code, int(closed), now, now, run['id']))
        db.execute('UPDATE dot_job_runs SET stage=?,closed=? WHERE run_id=?',
                   ('finished' if closed else 'uncertain', int(closed), run['id']))
        db.execute("UPDATE call_attempts SET outcome=?,error_code=?,finished_at=? WHERE task_id=? AND run_id=? AND outcome='started'",
                   (status, code, now, task_id, run['id']))
        db.execute('UPDATE dot_schedule_windows SET status=? WHERE task_id=?', (status, task_id))
        Policy(db, job.get('queue_role') or 'research').finished(task_id, job['schedule_id'], status, code, now)
        changed = True
        if status == 'succeeded' and job['schedule_id'] is not None:
            previous = db.execute('SELECT result_digest FROM dot_schedule_meta WHERE schedule_id=?',
                                  (job['schedule_id'],)).fetchone()
            from .scripts import change_basis
            digest = outbox.result_digest(change_basis(text) if job['execution_mode'] == 'script' else text)
            changed = previous is None or previous[0] != digest
            db.execute('UPDATE dot_schedule_meta SET result_digest=? WHERE schedule_id=?',
                       (digest, job['schedule_id']))
        if (job['notify'] != 'none' and (job['notify'] != 'changes' or changed or status != 'succeeded')
                and source is not None and store.authorised(self.home, source['owner'])):
            body = f"任务 #{task_id} · {status}\n" + (text if status == 'succeeded' else
                f"原因：{code}。" + ('已确认本次进程停止；停止前已发生的效果仍需按记录核对。' if status == 'cancelled' else '未自动重试。'))
            delivery = store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:terminal", body,
                                     full=status == 'succeeded', task_id=task_id, now=now)
            db.execute('UPDATE dot_runs SET delivery_id=? WHERE id=?', (delivery, run['id']))
            db.execute('UPDATE dot_job_runs SET delivery_id=? WHERE run_id=?', (delivery, run['id']))
        if generation:
            service_state.clear_task(db, generation)
        return {'duplicate': False, 'task_id': task_id, 'status': status, 'task': operations.task_record(db, task_id)}

    # --------------------------------------------------------------- releasing
    def release_unstarted(self, run, *, now=None):
        """Return a provably uninvoked claim to the queue or honour cancellation."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            row = self._checked(db, run, now)
            if not db.execute("""SELECT 1 FROM dot_job_runs WHERE run_id=? AND task_id=?
                AND stage='claimed' AND attempt_id IS NULL""", (run['id'], run['task_id'])).fetchone():
                raise LeaseError('stale_executor')
            return self._release_tx(db, row, now)

    def _release_tx(self, db, run, now):
        task_id = run['task_id']
        job = operations.task_record(db, task_id)
        if job is None:
            raise LeaseError('stale_executor')
        if job['cancel_requested']:
            db.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=?", (now, task_id))
            db.execute("UPDATE dot_schedule_windows SET status='cancelled' WHERE task_id=?", (task_id,))
            status = 'cancelled'
            db.execute("""UPDATE dot_runs SET status='released',finished=?,updated=?,lease_until=NULL,
                error_code='cancelled',closed=1 WHERE id=?""", (now, now, run['id']))
            db.execute("UPDATE dot_job_runs SET stage='finished',closed=1 WHERE run_id=?", (run['id'],))
            source = source_for(db, task_id)
            if source is not None and job['notify'] != 'none' and store.authorised(self.home, source['owner']):
                delivery = store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:terminal",
                                         f"任务 #{task_id} · cancelled\n已取消，未启动执行。",
                                         full=False, task_id=task_id, now=now)
                db.execute('UPDATE dot_job_runs SET delivery_id=? WHERE run_id=?', (delivery, run['id']))
            return {'task_id': task_id, 'status': status}
        moved = db.execute("""SELECT 1 FROM dot_schedule_exceptions
            WHERE schedule_id=? AND original_due=? AND action='move'""",
                           (job['schedule_id'], job['schedule_window'])).fetchone()
        db.execute("UPDATE tasks SET status=?,started=NULL WHERE id=?",
                   ('deferred' if moved else 'queued', task_id))
        # A resumed claim can lose the last budget slot before invocation.
        # Keep its checkpoint eligible for the next lease, also after a restart.
        if run['stage'] == 'resumed':
            db.execute("""UPDATE dot_runs SET status='paused',stage='paused',updated=?,
                lease_until=NULL,closed=1 WHERE id=?""", (now, run['id']))
        else:
            db.execute("UPDATE dot_runs SET status='released',finished=?,updated=?,lease_until=NULL,closed=1 WHERE id=?",
                       (now, now, run['id']))
        db.execute('DELETE FROM dot_job_runs WHERE task_id=?', (task_id,))
        db.execute("UPDATE dot_schedule_windows SET status='queued' WHERE task_id=?", (task_id,))
        return {'task_id': task_id, 'status': 'queued'}

    # ---------------------------------------------------------------- recovery
    def recover(self, *, now=None):
        """Isolate interrupted runs. Only provably uninvoked claims are requeued."""
        now = time.time() if now is None else now
        with self.transaction() as db:
            rows = db.execute("""SELECT t.id,t.status,t.queue_role,r.stage,r.attempt_id
                FROM tasks t JOIN dot_task_meta m ON m.task_id=t.id
                LEFT JOIN dot_job_runs r ON r.task_id=t.id
                WHERE t.queue_role IN ('research','development') AND (t.status='running' OR
                    (t.status='queued' AND m.cancel_requested=1 AND r.task_id IS NULL))""").fetchall()
            for row in rows:
                task_id = row['id']
                if row['status'] == 'queued':
                    self._legacy_release(db, task_id, now)
                    continue
                run = db.execute("""SELECT * FROM dot_runs WHERE task_id=?
                    AND status IN ('claimed','running','paused') ORDER BY id DESC LIMIT 1""",
                                 (task_id,)).fetchone()
                if run is not None:
                    if (row['stage'] == 'claimed' and not row['attempt_id']
                            and run['status'] == 'running'):
                        self._release_tx(db, dict(run), now)
                        continue
                    db.execute("""UPDATE dot_runs SET status='needs_review',closed=0,finished=?,
                        updated=?,lease_until=NULL WHERE id=?""", (now, now, run['id']))
                    db.execute("""UPDATE dot_job_runs SET stage='uncertain'
                        WHERE run_id=?""", (run['id'],))
                elif row['stage'] == 'claimed' and not row['attempt_id']:
                    self._legacy_release(db, task_id, now)
                    continue
                else:
                    db.execute("INSERT OR IGNORE INTO dot_job_runs(task_id,stage) VALUES(?,'uncertain')", (task_id,))
                    db.execute("UPDATE dot_job_runs SET stage='uncertain' WHERE task_id=?", (task_id,))
                if row['queue_role'] == 'development':
                    # Pending effects and workspace state must be reconciled by the
                    # trusted operator; the workspace stays isolated from reuse.
                    db.execute("""UPDATE dot_dev_workspaces SET status='isolated',updated=?
                        WHERE task_id=? AND status IN ('reserved','prepared','sealed')""", (now, task_id))
                self._needs_review_tx(db, task_id, now)
        return None

    def _legacy_release(self, db, task_id, now):
        job = operations.task_record(db, task_id)
        if job is None:
            return
        if job['cancel_requested']:
            db.execute("UPDATE tasks SET status='cancelled',finished=? WHERE id=?", (now, task_id))
            db.execute("UPDATE dot_schedule_windows SET status='cancelled' WHERE task_id=?", (task_id,))
            db.execute("UPDATE dot_job_runs SET stage='finished',closed=1 WHERE task_id=?", (task_id,))
            source = source_for(db, task_id)
            if source is not None and job['notify'] != 'none' and store.authorised(self.home, source['owner']):
                delivery = store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:terminal",
                    f"任务 #{task_id} · cancelled\n已取消，未启动执行。", full=False, task_id=task_id, now=now)
                db.execute('UPDATE dot_job_runs SET delivery_id=? WHERE task_id=?', (delivery, task_id))
            return
        moved = db.execute("""SELECT 1 FROM dot_schedule_exceptions
            WHERE schedule_id=? AND original_due=? AND action='move'""",
                           (job['schedule_id'], job['schedule_window'])).fetchone()
        db.execute("UPDATE tasks SET status=?,started=NULL WHERE id=?",
                   ('deferred' if moved else 'queued', task_id))
        db.execute('DELETE FROM dot_job_runs WHERE task_id=?', (task_id,))
        db.execute("UPDATE dot_schedule_windows SET status='queued' WHERE task_id=?", (task_id,))

    def _needs_review_tx(self, db, task_id, now):
        db.execute("UPDATE tasks SET status='needs_review',error_code='restart',finished=? WHERE id=?",
                   (now, task_id))
        db.execute("UPDATE call_attempts SET outcome='needs_review',error_code='restart',finished_at=? "
                   "WHERE task_id=? AND outcome='started'", (now, task_id))
        db.execute("UPDATE dot_schedule_windows SET status='needs_review' WHERE task_id=?", (task_id,))
        job = operations.task_record(db, task_id)
        source = source_for(db, task_id)
        if job is None or source is None or not store.authorised(self.home, source['owner']) or job['notify'] == 'none':
            return
        if db.execute("SELECT 1 FROM deliveries WHERE task_id=? AND event_id=?", (task_id, f"dot-job:{task_id}:terminal")).fetchone():
            return
        delivery = store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:terminal",
            f"任务 #{task_id} · needs_review\n执行中断，进程停止和已发生的效果尚未核实；未自动重做。",
            full=False, task_id=task_id, now=now)
        db.execute('UPDATE dot_job_runs SET delivery_id=? WHERE task_id=?', (delivery, task_id))
        db.execute('UPDATE dot_runs SET delivery_id=? WHERE id=(SELECT run_id FROM dot_job_runs WHERE task_id=?)',
                   (delivery, task_id))

    # ------------------------------------------------------- development
    def seal_candidate(self, run, sealed, card, *, closed=True, now=None):
        """Executor finished a candidate: hand it to independent review, never success."""
        now = time.time() if now is None else now
        digest = sealed.get('candidate_digest') if isinstance(sealed, dict) else None
        if not isinstance(digest, str) or len(digest) != 64:
            raise ValueError('invalid_candidate')
        with self.transaction() as db:
            self._checked(db, run, now)
            job = operations.task_record(db, run['task_id'])
            if job['cancel_requested'] or job['pause_requested']:
                raise LeaseError('cancelled' if job['cancel_requested'] else 'pause_requested')
            task_id = run['task_id']
            if not closed:
                return self._finish_tx(db, run, 'needs_review', None, 'seal_unconfirmed', False, now)
            db.execute("""UPDATE tasks SET status='needs_review',error_code='candidate_ready',
                result=?,finished=? WHERE id=?""", (digest, now, task_id))
            db.execute("""UPDATE dot_runs SET status='needs_review',stage='sealed',result=?,
                error_code='candidate_ready',closed=1,finished=?,updated=?,lease_until=NULL WHERE id=?""",
                       (digest, now, now, run['id']))
            db.execute("UPDATE dot_job_runs SET stage='sealed',closed=1 WHERE run_id=?", (run['id'],))
            db.execute("""UPDATE call_attempts SET outcome='sealed',finished_at=?
                WHERE task_id=? AND run_id=? AND outcome='started'""", (now, task_id, run['id']))
            db.execute("UPDATE dot_dev_workspaces SET status='sealed',updated=? WHERE workspace_id=?",
                       (now, card['workspace']['workspace_id']))
            source = source_for(db, task_id)
            if (job['notify'] != 'none' and source is not None
                    and store.authorised(self.home, source['owner'])):
                store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:terminal",
                              f"任务 #{task_id} · needs_review\n候选已封存，等待独立审核；未自动判为成功，未提交、推送或部署。",
                              full=False, task_id=task_id, now=now)
            return {'task_id': task_id, 'status': 'needs_review', 'candidate_digest': digest}

    def review_decision(self, task_id, candidate_digest, decision, reason, receipt_text,
                        reviewer, now):
        """Trusted review transaction: bind one decision to one sealed candidate digest."""
        with self.transaction() as db:
            task = db.execute('SELECT t.id,t.status,t.queue_role,t.schedule_id,t.error_code,m.notify '
                              'FROM tasks t JOIN dot_task_meta m ON m.task_id=t.id WHERE t.id=?',
                              (task_id,)).fetchone()
            if task is None or task['queue_role'] != 'development':
                raise LeaseError('not_development_task')
            if task['status'] != 'needs_review' or task['error_code'] != 'candidate_ready':
                raise LeaseError('not_ready_for_review')
            run = db.execute("""SELECT * FROM dot_runs WHERE task_id=? AND status='needs_review'
                ORDER BY id DESC LIMIT 1""", (task_id,)).fetchone()
            if run is None:
                raise LeaseError('not_ready_for_review')
            evidence = db.execute('SELECT 1 FROM dot_dev_evidence WHERE run_id=? AND task_id=? AND candidate_digest=?',
                                  (run['id'], task_id, candidate_digest)).fetchone()
            if evidence is None:
                raise LeaseError('candidate_mismatch')
            old = db.execute('SELECT * FROM dot_dev_reviews WHERE task_id=? AND candidate_digest=?',
                             (task_id, candidate_digest)).fetchone()
            if old is not None:
                return {'duplicate': True, 'task_id': task_id, 'decision': old['decision'],
                        'status': 'succeeded' if old['decision'] == 'accepted' else 'failed'}
            status = 'succeeded' if decision == 'accepted' else 'failed'
            code = None if decision == 'accepted' else (reason or 'rejected')
            db.execute("UPDATE tasks SET status=?,result=?,error_code=?,finished=? WHERE id=?",
                       (status, receipt_text, code, now, task_id))
            db.execute("""INSERT INTO dot_dev_reviews(task_id,candidate_digest,reviewer,decision,reason,receipt,created)
                VALUES(?,?,?,?,?,?,?)""",
                       (task_id, candidate_digest, reviewer, decision, reason, receipt_text, now))
            Policy(db, 'development').finished(task_id, None, status, code, now)
            source = source_for(db, task_id)
            if (source is not None and task['notify'] != 'none'
                    and store.authorised(self.home, source['owner'])):
                delivery = store.deliver(SimpleNamespace(db=db), source, f"dot-job:{task_id}:review",
                                         receipt_text, full=True, task_id=task_id, now=now)
                db.execute('UPDATE dot_job_runs SET delivery_id=? WHERE task_id=?', (delivery, task_id))
            return {'duplicate': False, 'task_id': task_id, 'status': status, 'decision': decision,
                    'candidate_digest': candidate_digest}

    # ------------------------------------------------------- script boundary
    def script_save(self, ctx, row):
        now = time.time()
        with self.transaction() as db:
            self._checked(db, ctx.run, now)
            db.execute('''INSERT OR IGNORE INTO dot_script_versions
                (version,owner,scope,task_id,origin_inbox,name,description,code,input,data_ref,digest,created)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (row['version'], row['owner'], row['scope'], row['task_id'], row['origin_inbox'],
                        row['name'], row['description'], row['code'], row['input'], row['data_ref'],
                        row['digest'], row['created']))
            return db.execute('SELECT * FROM dot_script_versions WHERE version=?', (row['version'],)).fetchone()

    def script_run_insert(self, ctx, values):
        now = time.time()
        with self.transaction() as db:
            self._checked(db, ctx.run, now)
            return db.execute('''INSERT INTO dot_script_runs
                (version,owner,scope,task_id,source,call_id,digest,input_digest,testing,created)
                VALUES(?,?,?,?,?,?,?,?,?,?)''', values).lastrowid

    def script_run_finish(self, ctx, run_id, status, receipt_json):
        now = time.time()
        with self.transaction() as db:
            self._checked(db, ctx.run, now)
            db.execute('UPDATE dot_script_runs SET status=?,receipt=? WHERE id=?',
                       (status, receipt_json, run_id))

    def script_validate(self, ctx, run_id, version):
        now = time.time()
        with self.transaction() as db:
            self._checked(db, ctx.run, now)
            db.execute('UPDATE dot_script_versions SET validated_run=? WHERE version=?', (run_id, version))


@contextmanager
def managed(home, state):
    manager = Management(home, state)
    try:
        yield manager
    finally:
        manager.close()
