"""Real PG behavior checks for PostgresLiveRecoveryRepository.has_due_ready_recovery().

Reuses `lane()` from tests.test_live_recovery_run_terminal_postgres and
`_clone_closing_session()` / `_window()` from tests.test_live_scan_capacity so
every write runs inside a disposable local PG transaction and rolls back cleanly.
No commit is performed here, and no model/provider is invoked.

Controlled fixtures copy `publication_authorization` (and
`publication_authorized_at`) from the seeded `short-A` row in
`owner_truth.live_recovery_sessions` rather than fabricating authorization data.
Synthetic boundaries (direct SQL tweaks for non-contiguous message keys and
non-ready coordinate states) are explicitly marked per test.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import os
import unittest
from uuid import uuid4

import psycopg
from psycopg.errors import QueryCanceled
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from tests.test_live_recovery_run_terminal_postgres import lane
from tests.test_live_scan_capacity import _clone_closing_session, _window


def _short_a_authorization(conn, snap):
    row = conn.execute(
        '''SELECT publication_authorization, publication_authorized_at
           FROM owner_truth.live_recovery_sessions
           WHERE session_id=%s''',
        (snap['session_id'],),
    ).fetchone()
    assert row is not None, 'short-A recovery session missing'
    assert row['publication_authorization'] is not None, (
        'short-A must carry publication_authorization in the smoke database'
    )
    assert row['publication_authorization'].get('feature') == 'ownerTruthCandidateReview', (
        'short-A publication_authorization has unexpected feature'
    )
    return row['publication_authorization'], row['publication_authorized_at']


def _authorize_clone(conn, snap, session_id):
    auth, authorized_at = _short_a_authorization(conn, snap)
    conn.execute(
        '''UPDATE owner_truth.live_recovery_sessions
           SET publication_authorization=%s, publication_authorized_at=%s
           WHERE session_id=%s''',
        (Jsonb(deepcopy(auth)), authorized_at, session_id),
    )
    return auth, authorized_at


def _snapshot_stats(conn, session_id):
    return conn.execute(
        '''SELECT COUNT(*) AS count, COALESCE(MAX(revision), 0) AS max_revision
           FROM owner_truth.live_recovery_snapshots
           WHERE session_id=%s''',
        (session_id,),
    ).fetchone()


def _row_state(conn, session_id, run_id):
    recovery_rows = conn.execute(
        '''SELECT ctid::text AS ctid, xmin::text AS xmin, xmax::text AS xmax,
                  session_id, vault_id, owner_subject_id, authority_epoch,
                  protocol, coordinates, next_scan_at, updated_at,
                  publication_authorization, publication_authorized_at
           FROM owner_truth.live_recovery_sessions
           WHERE session_id=%s''',
        (session_id,),
    ).fetchall()
    snapshot_rows = conn.execute(
        '''SELECT ctid::text AS ctid, xmin::text AS xmin, xmax::text AS xmax,
                  id, session_id, revision, snapshot_hash, snapshot, state,
                  source_id, publication_manifest, failure_code
           FROM owner_truth.live_recovery_snapshots
           WHERE session_id=%s
           ORDER BY revision''',
        (session_id,),
    ).fetchall()
    run_row = conn.execute(
        '''SELECT ctid::text AS ctid, xmin::text AS xmin, xmax::text AS xmax,
                  id, state, failure_code, updated_at
           FROM owner_truth.live_memory_runs
           WHERE id=%s''',
        (run_id,),
    ).fetchone()
    work_unit_count = conn.execute(
        'SELECT COUNT(*) AS count FROM owner_truth.live_memory_work_units WHERE run_id=%s',
        (run_id,),
    ).fetchone()['count']
    snapshot_total = conn.execute(
        'SELECT COUNT(*) AS count FROM owner_truth.live_recovery_snapshots'
    ).fetchone()['count']
    recovery_total = conn.execute(
        'SELECT COUNT(*) AS count FROM owner_truth.live_recovery_sessions'
    ).fetchone()['count']
    return (
        recovery_rows,
        snapshot_rows,
        run_row,
        work_unit_count,
        snapshot_total,
        recovery_total,
    )


class LiveCloseWakeupPostgresTests(unittest.TestCase):
    def test_recent_complete_close_wakes_and_scans_freeze_once(self):
        with lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            probe_now = new_at + timedelta(seconds=2)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            _authorize_clone(conn, snap, session_id)

            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                True,
            )

            changes = repo.scan(now=probe_now, limit=16)
            self.assertEqual([item['sessionId'] for item in changes], [str(session_id)])
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(changes[0]['snapshotRevision'], 1)
            self.assertEqual(
                _snapshot_stats(conn, session_id),
                {'count': 1, 'max_revision': 1},
            )

            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )
            self.assertEqual(repo.scan(now=probe_now, limit=16), [])

            next_scan_at = conn.execute(
                'SELECT next_scan_at FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (session_id,),
            ).fetchone()['next_scan_at']
            self.assertGreater(next_scan_at, probe_now)
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=next_scan_at,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )
            repo.scan(now=next_scan_at, limit=16)
            self.assertEqual(
                _snapshot_stats(conn, session_id),
                {'count': 1, 'max_revision': 1},
            )

    def test_late_repair_pending_snapshot_wakes_and_freezes_once(self):
        with lane() as (conn, repo, run, snap, args):
            old_at, _, _, _ = _window(conn)
            freeze_at = old_at + timedelta(seconds=60)
            wake_at = freeze_at + timedelta(seconds=2)
            probe_now = wake_at + timedelta(seconds=1)
            session_id = _clone_closing_session(conn, run, snap, at=old_at, final_sequence=None)
            _authorize_clone(conn, snap, session_id)

            self.assertIs(
                repo.has_due_ready_recovery(
                    now=old_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )

            first = repo.scan(now=freeze_at, limit=16)
            self.assertEqual([item['sessionId'] for item in first], [str(session_id)])
            self.assertEqual(first[0]['state'], 'frozen')
            self.assertEqual(first[0]['snapshotRevision'], 1)
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=freeze_at,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )

            applied = repo.apply(
                session_id=str(session_id),
                context=args['context'],
                authority_epoch=args['authority_epoch'],
                generation=int(run['capture_generation']),
                action='receipt',
                payload=dict(
                    sequence=2,
                    messageId=str(uuid4()),
                    commandId=str(uuid4()),
                    contentHash='b' * 64,
                    role='owner',
                ),
                now=wake_at,
            )
            self.assertEqual(applied['state'], 'frozen')
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                True,
            )

            second = repo.scan(now=probe_now, limit=16)
            self.assertEqual([item['sessionId'] for item in second], [str(session_id)])
            self.assertEqual(second[0]['state'], 'frozen')
            self.assertEqual(second[0]['snapshotRevision'], 2)
            self.assertEqual(
                _snapshot_stats(conn, session_id),
                {'count': 2, 'max_revision': 2},
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )
            self.assertEqual(repo.scan(now=probe_now, limit=16), [])

    def test_gap_and_incomplete_sequences_do_not_wake(self):
        with self.subTest(case='gap_waits_for_backfill'), lane() as (conn, repo, run, snap, args):
            _, _, new_at, _ = _window(conn)
            wake_at = new_at + timedelta(seconds=2)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=2)
            _authorize_clone(conn, snap, session_id)

            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )
            repo.apply(
                session_id=str(session_id),
                context=args['context'],
                authority_epoch=args['authority_epoch'],
                generation=int(run['capture_generation']),
                action='receipt',
                payload=dict(
                    sequence=2,
                    messageId=str(uuid4()),
                    commandId=str(uuid4()),
                    contentHash='b' * 64,
                    role='owner',
                ),
                now=wake_at,
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=wake_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                True,
            )
            self.assertEqual(_snapshot_stats(conn, session_id)['count'], 0)

        with self.subTest(case='unknown_final_sequence'), lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=None)
            _authorize_clone(conn, snap, session_id)
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )

        with self.subTest(case='synthetic_out_of_range_key_with_matching_count'), lane() as (
            conn,
            repo,
            run,
            snap,
            _,
        ):
            # Synthetic SQL guard fixture: transition() rejects seq > finalSequence,
            # so write keys {"1", "3"} with finalSequence=2 directly to verify the
            # probe's BOOL_AND key-bound check in PostgreSQL.
            _, _, new_at, _ = _window(conn)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=2)
            _authorize_clone(conn, snap, session_id)
            row = conn.execute(
                'SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (session_id,),
            ).fetchone()
            coords = deepcopy(row['coordinates'])
            coords['messages'] = {
                '1': coords['messages']['1'],
                '3': dict(
                    messageId=str(uuid4()),
                    commandId=str(uuid4()),
                    contentHash='c' * 64,
                    role='owner',
                ),
            }
            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET coordinates=%s WHERE session_id=%s',
                (Jsonb(coords), session_id),
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )

    def test_missing_publication_authorization_does_not_wake(self):
        with lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            probe_now = new_at + timedelta(seconds=2)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            row = conn.execute(
                'SELECT publication_authorization FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (session_id,),
            ).fetchone()
            self.assertIsNone(row['publication_authorization'])
            self.assertIs(
                repo.has_due_ready_recovery(now=probe_now, lookback_seconds=5.0),
                False,
            )

            _authorize_clone(conn, snap, session_id)
            self.assertIs(
                repo.has_due_ready_recovery(now=probe_now, lookback_seconds=5.0),
                True,
            )

    def test_historical_and_future_windows_excluded(self):
        with lane() as (conn, repo, run, snap, _):
            _, _, _, probe_now = _window(conn)
            session_id = _clone_closing_session(conn, run, snap, at=probe_now, final_sequence=1)
            _authorize_clone(conn, snap, session_id)

            cases = (
                ('historical_outside_lookback', probe_now - timedelta(seconds=5, milliseconds=1), False),
                ('lower_boundary_inclusive', probe_now - timedelta(seconds=5), True),
                ('upper_boundary_inclusive', probe_now, True),
                ('future_outside_upper_bound', probe_now + timedelta(milliseconds=1), False),
            )
            for label, next_scan_at, expected in cases:
                with self.subTest(case=label):
                    conn.execute(
                        'UPDATE owner_truth.live_recovery_sessions SET next_scan_at=%s WHERE session_id=%s',
                        (next_scan_at, session_id),
                    )
                    self.assertIs(
                        repo.has_due_ready_recovery(now=probe_now, lookback_seconds=5.0),
                        expected,
                    )

    def test_permission_and_authority_mismatch_do_not_wake(self):
        with self.subTest(case='wrong_authorization_feature'), lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            _authorize_clone(conn, snap, session_id)
            conn.execute(
                """UPDATE owner_truth.live_recovery_sessions
                   SET publication_authorization=jsonb_set(
                       publication_authorization, '{feature}', '"otherFeature"'::jsonb
                   )
                   WHERE session_id=%s""",
                (session_id,),
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )

        with self.subTest(case='stale_recovery_authority_epoch'), lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            _authorize_clone(conn, snap, session_id)
            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET authority_epoch=authority_epoch+1 WHERE session_id=%s',
                (session_id,),
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )

    def test_terminal_and_non_ready_states_do_not_wake(self):
        with self.subTest(case='seeded_published_short_a'), lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            _short_a_authorization(conn, snap)
            self.assertEqual(run['state'], 'published')
            row = conn.execute(
                'SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (snap['session_id'],),
            ).fetchone()
            self.assertEqual(row['coordinates']['state'], 'frozen')
            self.assertIs(row['coordinates']['pendingSnapshot'], False)

            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET next_scan_at=%s WHERE session_id=%s',
                (new_at, snap['session_id']),
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )

        with self.subTest(case='cloned_frozen_settled'), lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            freeze_at = new_at + timedelta(seconds=1)
            probe_now = new_at + timedelta(seconds=2)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            _authorize_clone(conn, snap, session_id)
            changes = repo.scan(now=freeze_at, limit=16)
            self.assertEqual([item['sessionId'] for item in changes], [str(session_id)])
            self.assertEqual(changes[0]['state'], 'frozen')

            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET next_scan_at=%s WHERE session_id=%s',
                (freeze_at, session_id),
            )
            self.assertIs(
                repo.has_due_ready_recovery(now=probe_now, lookback_seconds=5.0),
                False,
            )

        for state_name in ('collecting', 'disconnected'):
            with self.subTest(case=f'synthetic_{state_name}'), lane() as (conn, repo, run, snap, _):
                # Synthetic SQL fixture: keep finalSequence=1 and complete messages
                # while setting coordinates.state to a non-repairing/non-frozen state.
                _, _, new_at, _ = _window(conn)
                session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
                _authorize_clone(conn, snap, session_id)
                conn.execute(
                    """UPDATE owner_truth.live_recovery_sessions
                       SET coordinates=jsonb_set(coordinates, '{state}', to_jsonb(%s::text))
                       WHERE session_id=%s""",
                    (state_name, session_id),
                )
                self.assertIs(
                    repo.has_due_ready_recovery(
                        now=new_at + timedelta(seconds=1),
                        lookback_seconds=5.0,
                    ),
                    False,
                )

    def test_timeout_restored_and_no_writes_on_success(self):
        with lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            probe_now = new_at + timedelta(seconds=2)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            _authorize_clone(conn, snap, session_id)

            conn.execute("SET LOCAL statement_timeout = '3456ms'")
            expected_timeout = conn.execute(
                "SELECT current_setting('statement_timeout') AS timeout"
            ).fetchone()['timeout']
            self.assertEqual(expected_timeout, '3456ms')

            before = _row_state(conn, session_id, run['id'])
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                True,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT current_setting('statement_timeout') AS timeout"
                ).fetchone()['timeout'],
                expected_timeout,
            )
            self.assertEqual(_row_state(conn, session_id, run['id']), before)

            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET next_scan_at=%s WHERE session_id=%s',
                (probe_now + timedelta(seconds=5), session_id),
            )
            before_miss = _row_state(conn, session_id, run['id'])
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT current_setting('statement_timeout') AS timeout"
                ).fetchone()['timeout'],
                expected_timeout,
            )
            self.assertEqual(_row_state(conn, session_id, run['id']), before_miss)

    def test_timeout_restored_and_no_writes_on_query_canceled(self):
        # Keep `conn` completely free of locks/writes on `live_recovery_sessions`
        # before `locker` acquires ACCESS EXCLUSIVE (do not call `_window(conn)` here).
        probe_now = datetime.now(timezone.utc) - timedelta(minutes=10)
        with lane() as (conn, repo, _, _, _):
            self.assertIsNone(
                conn.execute('SELECT txid_current_if_assigned() AS txid').fetchone()['txid']
            )
            conn.execute("SET LOCAL statement_timeout = '3456ms'")
            expected_timeout = conn.execute(
                "SELECT current_setting('statement_timeout') AS timeout"
            ).fetchone()['timeout']
            self.assertEqual(expected_timeout, '3456ms')

            with psycopg.connect(os.environ['TEST_LIVE_RECOVERY_DSN'], row_factory=dict_row) as locker:
                locker.execute("SET LOCAL lock_timeout = '2s'")
                locker.execute('LOCK TABLE owner_truth.live_recovery_sessions IN ACCESS EXCLUSIVE MODE')
                try:
                    with self.assertRaises(QueryCanceled):
                        repo.has_due_ready_recovery(
                            now=probe_now,
                            lookback_seconds=5.0,
                            limit=16,
                            statement_timeout_ms=50,
                        )
                finally:
                    locker.rollback()

            self.assertEqual(
                conn.execute(
                    "SELECT current_setting('statement_timeout') AS timeout"
                ).fetchone()['timeout'],
                expected_timeout,
            )
            self.assertIsNone(
                conn.execute('SELECT txid_current_if_assigned() AS txid').fetchone()['txid']
            )
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=probe_now,
                    lookback_seconds=5.0,
                    limit=16,
                    statement_timeout_ms=150,
                ),
                False,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT current_setting('statement_timeout') AS timeout"
                ).fetchone()['timeout'],
                expected_timeout,
            )
            self.assertIsNone(
                conn.execute('SELECT txid_current_if_assigned() AS txid').fetchone()['txid']
            )

    def test_timeout_cap_applies_and_restores_for_session_timeout_values(self):
        class _ObservingCursor:
            def __init__(self, inner, conn, events):
                self._inner = inner
                self._conn = conn
                self._events = events

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

            def _current_timeout(self):
                with self._conn.cursor(row_factory=dict_row) as obs_cur:
                    obs_cur.execute("SELECT current_setting('statement_timeout') AS timeout")
                    return obs_cur.fetchone()['timeout']

            def execute(self, sql, params=None):
                if 'WITH candidates AS' in sql:
                    self._events.append(('probe', sql, params, self._current_timeout()))
                result = self._inner.execute(sql, params)
                if 'set_config' in sql:
                    self._events.append(('set_config', sql, params, self._current_timeout()))
                return result

            def fetchone(self):
                return self._inner.fetchone()

        cases = (
            ('0', '150ms'),
            ('60ms', '60ms'),
            ('1s', '150ms'),
            ('1min', '150ms'),
        )
        with lane() as (conn, repo, run, snap, _):
            _, _, new_at, _ = _window(conn)
            probe_now = new_at + timedelta(seconds=2)
            session_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            _authorize_clone(conn, snap, session_id)
            original_cursor = repo._cursor

            for raw_timeout, expected_effective in cases:
                with self.subTest(initial_timeout=raw_timeout):
                    conn.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        (raw_timeout,),
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT current_setting('statement_timeout') AS timeout"
                        ).fetchone()['timeout'],
                        raw_timeout,
                    )
                    before = _row_state(conn, session_id, run['id'])
                    events = []
                    repo._cursor = lambda: _ObservingCursor(original_cursor(), conn, events)
                    try:
                        found = repo.has_due_ready_recovery(
                            now=probe_now,
                            lookback_seconds=5.0,
                            limit=16,
                            statement_timeout_ms=150,
                        )
                    finally:
                        repo._cursor = original_cursor

                    self.assertIs(found, True)
                    self.assertEqual(
                        [event[0] for event in events],
                        ['set_config', 'probe', 'set_config'],
                    )
                    self.assertEqual(events[0][2], ('150ms',))
                    self.assertEqual(events[0][3], expected_effective)
                    self.assertEqual(events[1][3], expected_effective)
                    self.assertEqual(events[2][2], (raw_timeout,))
                    self.assertEqual(events[2][3], raw_timeout)
                    self.assertEqual(
                        conn.execute(
                            "SELECT current_setting('statement_timeout') AS timeout"
                        ).fetchone()['timeout'],
                        raw_timeout,
                    )
                    self.assertEqual(_row_state(conn, session_id, run['id']), before)


if __name__ == '__main__':
    unittest.main()
