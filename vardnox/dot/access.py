"""Authorisation mapping for Dot objects and sources.

The trusted layer maps an authenticated caller (binding + conversation scope)
to visible objects and actions. Thread scopes only see their own objects; the
authorised management DM (scope ``main``) can view and manage every object
owned by the same binding, across threads and old sources. Explicit grants in
``dot_grants`` widen access with separate view / read_result / manage actions.
"""

import json
import time

from . import store

ACTIONS = ('view', 'read_result', 'manage')
GRANT_KINDS = ('task', 'schedule', 'rule')


def binding_of(owner):
    binding, _ = store.binding_for(owner)
    return binding


def subject_of(owner):
    return json.dumps(list(binding_of(owner)), separators=(',', ':'))


def management_surface(owner, scope):
    try:
        binding, channel = store.binding_for(owner)
    except ValueError:
        return False
    return scope == 'main' and channel.startswith('D')


def grant(state, subject_owner, kind, record_id, action, *, now=None):
    if kind not in GRANT_KINDS or action not in ACTIONS:
        raise ValueError('invalid_grant')
    now = time.time() if now is None else now
    subject = subject_of(subject_owner)
    with state.write_transaction():
        row = state.db.execute(
            'SELECT id FROM dot_grants WHERE subject=? AND kind=? AND record_id=? AND action=?',
            (subject, kind, record_id, action)).fetchone()
        if row:
            state.db.execute('UPDATE dot_grants SET revoked=NULL, granted=? WHERE id=?', (now, row['id']))
        else:
            state.db.execute('INSERT INTO dot_grants(subject,kind,record_id,action,granted) VALUES(?,?,?,?,?)',
                             (subject, kind, record_id, action, now))
    return dict(subject=subject, kind=kind, record_id=record_id, action=action)


def revoke(state, subject_owner, kind, record_id, action, *, now=None):
    now = time.time() if now is None else now
    subject = subject_of(subject_owner)
    with state.write_transaction():
        state.db.execute("""UPDATE dot_grants SET revoked=? WHERE subject=? AND kind=? AND record_id=?
            AND action=? AND revoked IS NULL""", (now, subject, kind, record_id, action))


def granted_ids(db, owner, kind, action):
    subject = subject_of(owner)
    accepted = {'view': ('view', 'read_result', 'manage'),
                'read_result': ('read_result', 'manage'),
                'manage': ('manage',)}[action]
    marks = ','.join('?' for _ in accepted)
    rows = db.execute(f"""SELECT record_id FROM dot_grants WHERE subject=? AND kind=?
        AND revoked IS NULL AND action IN ({marks})""", (subject, kind, *accepted)).fetchall()
    return {row[0] for row in rows}


def owned_ids(db, kind, owner, scope):
    return {row[0] for row in db.execute(
        'SELECT record_id FROM dot_owners WHERE kind=? AND owner=? AND scope=?', (kind, owner, scope))}


def same_binding_ids(db, kind, owner):
    binding = binding_of(owner)
    result = set()
    for row in db.execute('SELECT DISTINCT record_id,owner FROM dot_owners WHERE kind=?', (kind,)):
        try:
            if binding_of(row['owner']) == binding:
                result.add(row['record_id'])
        except ValueError:
            continue
    return result


def can_access(db, caller_owner, caller_scope, kind, record_id, action='view'):
    """Check one action on one object; unknown or revoked objects fail closed."""
    if action not in ACTIONS:
        return False
    if kind not in GRANT_KINDS:
        return False
    owner_row = db.execute('SELECT owner,scope FROM dot_owners WHERE kind=? AND record_id=?',
                           (kind, record_id)).fetchone()
    if owner_row is None:
        return False
    own = ((db.execute('SELECT 1 FROM dot_owners WHERE kind=? AND record_id=? AND owner=? AND scope=?',
                       (kind, record_id, caller_owner, caller_scope)).fetchone() is not None)
           and not db.execute("""SELECT 1 FROM dot_grants WHERE subject=? AND kind=? AND record_id=?
               AND action=? AND revoked IS NOT NULL""", (subject_of(caller_owner), kind, record_id, action)).fetchone())
    if own:
        return True
    try:
        same = binding_of(caller_owner) == binding_of(owner_row['owner'])
    except ValueError:
        same = False
    if same and management_surface(caller_owner, caller_scope):
        return True
    return record_id in granted_ids(db, caller_owner, kind, action)
