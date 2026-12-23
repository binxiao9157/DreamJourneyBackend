"""Isolated PG regression checks for Live recovery scan capacity.

Reuses `lane()` from tests.test_live_recovery_run_terminal_postgres so each test
runs inside a disposable local PG transaction and rolls back cleanly.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import unittest
import os
import psycopg
from psycopg.rows import dict_row

from app.services.owner_truth_live_recovery import PostgresLiveRecoveryRepository

from psycopg.types.json import Jsonb

from app.services.owner_truth_live_recovery import enroll, transition
from tests.test_live_recovery_run_terminal_postgres import lane


def _window(conn):
    row = conn.execute(
        'SELECT MIN(next_scan_at) AS min_at FROM owner_truth.live_recovery_sessions'
    ).fetchone()
    now_utc = datetime.now(timezone.utc)
    ceiling = min(row['min_at'], now_utc) if row and row['min_at'] is not None else now_utc
    base = ceiling - timedelta(minutes=10)
    return base, base + timedelta(seconds=5), base + timedelta(seconds=10), base + timedelta(seconds=30)


def _settle_short_a(conn, run, snap, *, next_scan_at, latest_state='published', run_state='published',
                    final_sequence='keep', older_bad_state=None):
    assert run['source_id'] is None
    snaps = conn.execute(
        'SELECT * FROM owner_truth.live_recovery_snapshots WHERE session_id=%s ORDER BY revision',
        (snap['session_id'],),
    ).fetchall()
    assert snaps
    if older_bad_state is not None:
        base_snap = snaps[-1]
        conn.execute(
            'UPDATE owner_truth.live_recovery_snapshots SET state=%s WHERE id=%s',
            (older_bad_state, base_snap['id']),
        )
        new_id = uuid4()
        new_rev = int(base_snap['revision']) + 1
        new_hash = 'b' * 64
        new_payload = deepcopy(base_snap['snapshot'])
        new_payload['revision'] = new_rev
        conn.execute(
            '''INSERT INTO owner_truth.live_recovery_snapshots
               (id, session_id, revision, snapshot_hash, snapshot, state)
               VALUES (%s,%s,%s,%s,%s,%s)''',
            (new_id, base_snap['session_id'], new_rev, new_hash, Jsonb(new_payload), latest_state),
        )
        snaps.append(dict(id=new_id, revision=new_rev, snapshot_hash=new_hash))
    else:
        for earlier in snaps[:-1]:
            conn.execute(
                "UPDATE owner_truth.live_recovery_snapshots SET state='published' WHERE id=%s",
                (earlier['id'],),
            )
        conn.execute(
            'UPDATE owner_truth.live_recovery_snapshots SET state=%s WHERE id=%s',
            (latest_state, snaps[-1]['id']),
        )
    conn.execute(
        'UPDATE owner_truth.live_memory_runs SET state=%s WHERE id=%s',
        (run_state, run['id']),
    )
    row = conn.execute(
        'SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
        (snap['session_id'],),
    ).fetchone()
    coords = deepcopy(row['coordinates'])
    coords['state'] = 'frozen'
    coords['pendingSnapshot'] = False
    coords['generation'] = int(run['capture_generation'])
    if final_sequence != 'keep':
        coords['finalSequence'] = final_sequence
    coords['snapshots'] = [
        {
            'snapshotId': str(item['id']),
            'revision': int(item['revision']),
            'hash': str(item['snapshot_hash']).strip(),
        }
        for item in snaps
    ]
    conn.execute(
        'UPDATE owner_truth.live_recovery_sessions SET coordinates=%s, next_scan_at=%s WHERE session_id=%s',
        (Jsonb(coords), next_scan_at, snap['session_id']),
    )
    return coords, len(snaps)


def _clone_closing_session(conn, run, snap, *, at, final_sequence=1, role='owner'):
    src_session = conn.execute(
        '''SELECT vault_id, owner_subject_id, current_thread_id, policy_version, authority_epoch
           FROM owner_truth.interview_sessions WHERE id=%s''',
        (snap['session_id'],),
    ).fetchone()
    src_thread = conn.execute(
        'SELECT entry_mode, policy_version FROM owner_truth.conversation_threads WHERE id=%s',
        (src_session['current_thread_id'],),
    ).fetchone()
    thread_id, session_id = uuid4(), uuid4()
    product_id = f'scan-cap-{session_id.hex[:12]}'
    conn.execute(
        '''INSERT INTO owner_truth.conversation_threads
           (id, vault_id, owner_subject_id, state, entry_mode, policy_version, authority_epoch)
           VALUES (%s,%s,%s,'ended',%s,%s,%s)''',
        (thread_id, src_session['vault_id'], src_session['owner_subject_id'],
         src_thread['entry_mode'], src_thread['policy_version'], src_session['authority_epoch']),
    )
    conn.execute(
        '''INSERT INTO owner_truth.interview_sessions
           (id, vault_id, owner_subject_id, current_thread_id, state, policy_version, authority_epoch, product_session_id)
           VALUES (%s,%s,%s,%s,'ended',%s,%s,%s)''',
        (session_id, src_session['vault_id'], src_session['owner_subject_id'], thread_id,
         src_session['policy_version'], src_session['authority_epoch'], product_id),
    )
    coords = enroll(
        session_id=str(session_id),
        owner_id=run['owner_subject_id'],
        vault_id=run['vault_id'],
        generation=int(run['capture_generation']),
        authority_epoch=int(run['authority_epoch']),
        now=at,
    )
    coords = transition(
        coords, action='receipt', generation=coords['generation'], now=at,
        payload=dict(sequence=1, messageId=str(uuid4()), commandId=str(uuid4()),
                     contentHash='a' * 64, role=role),
    )
    coords = transition(
        coords, action='close', generation=coords['generation'], now=at,
        payload=dict(finalSequence=final_sequence),
    )
    conn.execute(
        '''INSERT INTO owner_truth.live_recovery_sessions
           (session_id, vault_id, owner_subject_id, authority_epoch, protocol, coordinates, next_scan_at)
           VALUES (%s,%s,%s,%s,'live-recovery-v1',%s,%s)''',
        (session_id, run['vault_id'], run['owner_subject_id'], run['authority_epoch'],
         Jsonb(coords), at),
    )
    return session_id


class LiveScanCapacityTests(unittest.TestCase):
    def test_settled_head_skipped_and_new_close_hit_first(self):
        for snapshot_state in ('published', 'noChange'):
            with self.subTest(snapshot_state=snapshot_state), lane() as (conn, repo, run, snap, _):
                old_at, _, new_at, scan_now = _window(conn)
                _settle_short_a(conn, run, snap, next_scan_at=old_at, latest_state=snapshot_state)
                new_session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
                changes = repo.scan(now=scan_now, limit=1)
                self.assertEqual([item['sessionId'] for item in changes], [str(new_session_id)])
                self.assertEqual(changes[0]['state'], 'frozen')
                self.assertEqual(changes[0]['snapshotRevision'], 1)

    def test_seeded_real_publication_is_excluded_without_state_repair(self):
        # The HTTP/default-worker smoke produced these coordinates and states.
        # Only move its due time: no manual settlement is allowed in this check.
        with lane() as (conn, repo, run, snap, _):
            self.assertEqual(run['state'], 'published')
            self.assertIn(snap['state'], ('published', 'noChange'))
            old_at, _, _, scan_now = _window(conn)
            conn.execute('UPDATE owner_truth.live_recovery_sessions SET next_scan_at=%s WHERE session_id=%s',
                         (old_at, snap['session_id']))
            before = conn.execute('SELECT * FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                                  (snap['session_id'],)).fetchone()
            for at in (scan_now, scan_now + timedelta(minutes=2)):
                changes = repo.scan(now=at, limit=64)
                self.assertNotIn(str(snap['session_id']), [x['sessionId'] for x in changes])
            self.assertEqual(before, conn.execute('SELECT * FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                                                 (snap['session_id'],)).fetchone())

    def test_skip_locked_still_defers_eligible_row_until_unlock(self):
        with lane() as (conn, repo, run, snap, _):
            scan_now = datetime.now(timezone.utc) + timedelta(days=1)
            target = str(snap['session_id'])
            # Smoke settles all scenes. Commit a controlled run-state fixture
            # in this disposable DB, then restore it even on assertion failure.
            with psycopg.connect(os.environ['TEST_LIVE_RECOVERY_DSN'], row_factory=dict_row) as locker:
                try:
                    locker.execute("UPDATE owner_truth.live_memory_runs SET state='organizing' WHERE id=%s", (run['id'],))
                    locker.commit()
                    self.assertIn(target, [x['sessionId'] for x in repo.scan(now=scan_now, limit=64)])
                    conn.rollback()
                    locker.execute('SELECT session_id FROM owner_truth.live_recovery_sessions WHERE session_id=%s FOR UPDATE', (target,))
                    conn.execute("SET LOCAL lock_timeout='250ms'")
                    self.assertNotIn(target, [x['sessionId'] for x in repo.scan(now=scan_now, limit=64)])
                    conn.rollback()
                    locker.rollback()
                    self.assertIn(target, [x['sessionId'] for x in repo.scan(now=scan_now, limit=64)])
                finally:
                    conn.rollback()
                    locker.rollback()
                    locker.execute('UPDATE owner_truth.live_memory_runs SET state=%s WHERE id=%s', (run['state'], run['id']))
                    locker.commit()

    def test_default_batch_skips_seventeen_real_settled_closes_unchanged(self):
        with lane() as (conn, repo, run, snap, args):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            ids = []
            for n in range(17):
                at = old_at + timedelta(milliseconds=n+1)
                sid = _clone_closing_session(conn, run, snap, at=at, role='assistant')
                result = repo.scan(now=at, limit=1)
                self.assertEqual([x['sessionId'] for x in result], [str(sid)])
                frozen = conn.execute('SELECT id FROM owner_truth.live_recovery_snapshots WHERE session_id=%s', (sid,)).fetchone()
                repo.publish_snapshot(snapshot_id=str(frozen['id']), source_id=None, manifest=None,
                                      context=args['context'], authority_epoch=args['authority_epoch'])
                self.assertEqual(conn.execute('SELECT state FROM owner_truth.live_memory_runs WHERE product_session_id=(SELECT product_session_id FROM owner_truth.interview_sessions WHERE id=%s)',
                                              (sid,)).fetchone()['state'], 'published')
                conn.execute('UPDATE owner_truth.live_recovery_sessions SET next_scan_at=%s WHERE session_id=%s', (at, sid))
                ids.append(sid)
            before = conn.execute('SELECT * FROM owner_truth.live_recovery_sessions WHERE session_id=ANY(%s) ORDER BY session_id', (ids,)).fetchall()
            new_id = _clone_closing_session(conn, run, snap, at=new_at)
            result = repo.scan(now=scan_now)  # exercise production default limit=16
            hit = [x for x in result if x['sessionId']==str(new_id)]
            self.assertEqual(len(hit), 1)
            self.assertEqual((hit[0]['state'], hit[0]['snapshotRevision']), ('frozen', 1))
            self.assertEqual(before, conn.execute('SELECT * FROM owner_truth.live_recovery_sessions WHERE session_id=ANY(%s) ORDER BY session_id', (ids,)).fetchall())

    def test_pending_or_failed_latest_snapshot_still_scanned(self):
        for bad_state in ('pending', 'failed'):
            with self.subTest(bad_state=bad_state), lane() as (conn, repo, run, snap, _):
                old_at, _, new_at, scan_now = _window(conn)
                _settle_short_a(conn, run, snap, next_scan_at=old_at, latest_state=bad_state)
                _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
                changes = repo.scan(now=scan_now, limit=1)
                self.assertEqual([item['sessionId'] for item in changes], [str(snap['session_id'])])

    def test_pending_or_failed_older_snapshot_still_scanned(self):
        for bad_state in ('pending', 'failed'):
            with self.subTest(bad_state=bad_state), lane() as (conn, repo, run, snap, _):
                old_at, _, new_at, scan_now = _window(conn)
                _settle_short_a(conn, run, snap, next_scan_at=old_at,
                                latest_state='published', older_bad_state=bad_state)
                _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
                changes = repo.scan(now=scan_now, limit=1)
                self.assertEqual([item['sessionId'] for item in changes], [str(snap['session_id'])])

    def test_terminal_failure_does_not_starve_new_ready_session_after_later_success(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at, older_bad_state='published')
            _settle_short_a(conn, run, snap, next_scan_at=old_at, older_bad_state='failed')
            conn.execute("""UPDATE owner_truth.live_recovery_snapshots SET failure_code='sourceInactive'
                         WHERE session_id=%s AND revision=%s""", (snap['session_id'], snap['revision']+1))
            closing = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            self.assertEqual([s['sessionId'] for s in repo.scan(now=scan_now, limit=1)], [str(closing)])

    def test_non_published_run_still_scanned(self):
        for run_state in ('organizing', 'failed'):
            with self.subTest(run_state=run_state), lane() as (conn, repo, run, snap, _):
                old_at, _, new_at, scan_now = _window(conn)
                _settle_short_a(conn, run, snap, next_scan_at=old_at, run_state=run_state)
                _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
                changes = repo.scan(now=scan_now, limit=1)
                self.assertEqual([item['sessionId'] for item in changes], [str(snap['session_id'])])

    def test_late_receipt_wakes_settled_session(self):
        with lane() as (conn, repo, run, snap, args):
            old_at, wake_at, new_at, scan_now = _window(conn)
            coords, prev_rev = _settle_short_a(conn, run, snap, next_scan_at=old_at, final_sequence=None)
            _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            next_seq = max((int(k) for k in coords['messages']), default=0) + 1
            repo.apply(
                session_id=str(snap['session_id']),
                context=args['context'],
                authority_epoch=args['authority_epoch'],
                generation=int(run['capture_generation']),
                action='receipt',
                payload=dict(sequence=next_seq, messageId=str(uuid4()), commandId=str(uuid4()),
                             contentHash='c' * 64, role='owner'),
                now=wake_at,
            )
            self.assertEqual(conn.execute('SELECT state FROM owner_truth.live_memory_runs WHERE id=%s',
                                          (run['id'],)).fetchone()['state'], 'organizing')
            changes = repo.scan(now=scan_now, limit=1)
            self.assertEqual([item['sessionId'] for item in changes], [str(snap['session_id'])])
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(conn.execute('SELECT state FROM owner_truth.live_memory_runs WHERE id=%s',
                                          (run['id'],)).fetchone()['state'], 'organizing')
            self.assertEqual(changes[0]['snapshotRevision'], prev_rev + 1)

    def test_final_sequence_only_close_wakes_settled_session(self):
        with lane() as (conn, repo, run, snap, args):
            old_at, wake_at, new_at, scan_now = _window(conn)
            coords, prev_rev = _settle_short_a(conn, run, snap, next_scan_at=old_at, final_sequence=None)
            _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            max_seq = max((int(k) for k in coords['messages']), default=0)
            repo.apply(
                session_id=str(snap['session_id']),
                context=args['context'],
                authority_epoch=args['authority_epoch'],
                generation=int(run['capture_generation']),
                action='close',
                payload=dict(finalSequence=max_seq),
                now=wake_at,
            )
            self.assertEqual(conn.execute('SELECT state FROM owner_truth.live_memory_runs WHERE id=%s',
                                          (run['id'],)).fetchone()['state'], 'organizing')
            changes = repo.scan(now=scan_now, limit=1)
            self.assertEqual([item['sessionId'] for item in changes], [str(snap['session_id'])])
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(conn.execute('SELECT state FROM owner_truth.live_memory_runs WHERE id=%s',
                                          (run['id'],)).fetchone()['state'], 'organizing')
            self.assertEqual(changes[0]['snapshotRevision'], prev_rev + 1)

    def test_unexpired_gap_stays_repairing(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            gap_session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=2)
            changes = repo.scan(now=scan_now, limit=1)
            self.assertEqual([item['sessionId'] for item in changes], [str(gap_session_id)])
            self.assertEqual(changes[0]['state'], 'repairing')
            self.assertEqual(changes[0]['snapshotRevision'], 0)

    def test_stale_authority_not_scanned(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, _, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at, run_state='organizing')
            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET authority_epoch=authority_epoch+1 WHERE session_id=%s',
                (snap['session_id'],),
            )
            self.assertEqual(repo.scan(now=scan_now, limit=1), [])


if __name__ == '__main__':
    unittest.main()
