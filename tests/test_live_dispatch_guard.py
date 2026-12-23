"""Real PG regression guard for Live recovery scan() ready-close starvation.

Reuses `lane()` from tests.test_live_recovery_run_terminal_postgres and
`_clone_closing_session()` / `_settle_short_a()` / `_window()` from
tests.test_live_scan_capacity so every write runs inside a disposable local PG
transaction and rolls back cleanly (except the temporary SKIP LOCKED fixture,
which restores the seeded row in a `finally:` block matching
tests/test_live_scan_capacity.py).

Targets:
- Fails on the original `PostgresLiveRecoveryRepository.scan()` when 16 older
  due non-ready rows fill the default batch and crowd out a normal ready close
  or late repair.
- Preserves reverse fairness (ready flood cannot starve older due rows),
  `limit=1` FIFO compatibility, `SKIP LOCKED`, authority checks, authorization
  gates, idempotency, settled exclusion, savepoint failure isolation, and the
  60-second repair window.
"""
from copy import deepcopy
from datetime import timedelta
import os
import unittest
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from tests.test_live_recovery_run_terminal_postgres import lane
from tests.test_live_scan_capacity import (
    _clone_closing_session,
    _settle_short_a,
    _window,
)


def _snapshot_count(conn, session_id):
    return int(
        conn.execute(
            'SELECT COUNT(*) AS count FROM owner_truth.live_recovery_snapshots WHERE session_id=%s',
            (session_id,),
        ).fetchone()['count']
    )


def _seed_gap_backlog(conn, run, snap, *, start_at, count=16):
    ids = []
    for index in range(count):
        gap_at = start_at + timedelta(milliseconds=index + 1)
        ids.append(
            _clone_closing_session(conn, run, snap, at=gap_at, final_sequence=2)
        )
    return ids


def _authorize_clone_from_short_a(conn, snap, session_id):
    row = conn.execute(
        '''SELECT publication_authorization, publication_authorized_at
           FROM owner_truth.live_recovery_sessions
           WHERE session_id=%s''',
        (snap['session_id'],),
    ).fetchone()
    assert row is not None and row['publication_authorization'] is not None
    assert row['publication_authorization'].get('feature') == 'ownerTruthCandidateReview'
    conn.execute(
        '''UPDATE owner_truth.live_recovery_sessions
           SET publication_authorization=%s, publication_authorized_at=%s
           WHERE session_id=%s''',
        (Jsonb(deepcopy(row['publication_authorization'])), row['publication_authorized_at'], session_id),
    )


class LiveScanDispatchGuardPostgresTests(unittest.TestCase):
    def test_ready_close_not_starved_by_sixteen_older_gap_rows(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            ready_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)

            changes = repo.scan(now=scan_now)
            self.assertEqual(len(changes), 16)
            self.assertEqual(changes[0]['sessionId'], str(ready_id))
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(changes[0]['snapshotRevision'], 1)
            self.assertEqual(_snapshot_count(conn, ready_id), 1)
            self.assertNotIn(str(snap['session_id']), [item['sessionId'] for item in changes])

            returned_gaps = [item['sessionId'] for item in changes[1:]]
            self.assertEqual(returned_gaps, [str(sid) for sid in gap_ids[:15]])
            self.assertTrue(all(item['state'] == 'repairing' for item in changes[1:]))
            self.assertTrue(all(item['snapshotRevision'] == 0 for item in changes[1:]))

    def test_late_repair_not_starved_by_sixteen_older_gap_rows(self):
        with lane() as (conn, repo, run, snap, args):
            old_at, wake_at, _, scan_now = _window(conn)
            coords, prev_rev = _settle_short_a(
                conn, run, snap, next_scan_at=old_at, final_sequence=None
            )
            _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            next_seq = max((int(k) for k in coords['messages']), default=0) + 1
            repo.apply(
                session_id=str(snap['session_id']),
                context=args['context'],
                authority_epoch=args['authority_epoch'],
                generation=int(run['capture_generation']),
                action='receipt',
                payload=dict(
                    sequence=next_seq,
                    messageId=str(uuid4()),
                    commandId=str(uuid4()),
                    contentHash='d' * 64,
                    role='owner',
                ),
                now=wake_at,
            )

            changes = repo.scan(now=scan_now)
            self.assertEqual(len(changes), 16)
            self.assertEqual(changes[0]['sessionId'], str(snap['session_id']))
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(changes[0]['snapshotRevision'], prev_rev + 1)

    def test_older_non_ready_row_not_starved_by_sixteen_ready_closes(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            older_gap_id = _clone_closing_session(conn, run, snap, at=old_at, final_sequence=2)
            ready_ids = [
                _clone_closing_session(
                    conn, run, snap, at=new_at + timedelta(milliseconds=i + 1), final_sequence=1
                )
                for i in range(16)
            ]

            first = repo.scan(now=scan_now)
            self.assertEqual(len(first), 16)
            first_ids = [item['sessionId'] for item in first]
            self.assertIn(str(older_gap_id), first_ids)
            frozen_in_first = [item for item in first if item['state'] == 'frozen']
            self.assertEqual(len(frozen_in_first), 15)
            self.assertEqual(
                [item['sessionId'] for item in first[:8]],
                [str(sid) for sid in ready_ids[:8]],
            )

            second = repo.scan(now=scan_now)
            self.assertEqual([item['sessionId'] for item in second], [str(ready_ids[-1])])
            self.assertEqual(second[0]['state'], 'frozen')
            self.assertEqual(second[0]['snapshotRevision'], 1)

    def test_limit_one_preserves_fifo_with_older_non_ready_row(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            older_gap_id = _clone_closing_session(conn, run, snap, at=old_at, final_sequence=2)
            _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)

            changes = repo.scan(now=scan_now, limit=1)
            self.assertEqual([item['sessionId'] for item in changes], [str(older_gap_id)])
            self.assertEqual(changes[0]['state'], 'repairing')
            self.assertEqual(changes[0]['snapshotRevision'], 0)

    def test_gap_rows_keep_sixty_second_repair_window_and_remain_repairing(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            ready_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)

            changes = repo.scan(now=scan_now)
            self.assertEqual(changes[0]['sessionId'], str(ready_id))
            gap_rows = conn.execute(
                '''SELECT session_id, coordinates, next_scan_at
                   FROM owner_truth.live_recovery_sessions
                   WHERE session_id=ANY(%s)
                   ORDER BY next_scan_at, session_id''',
                (gap_ids[:15],),
            ).fetchall()
            self.assertEqual(len(gap_rows), 15)
            for row in gap_rows:
                expected_deadline = old_at + timedelta(
                    milliseconds=gap_ids.index(row['session_id']) + 1,
                    seconds=60,
                )
                self.assertEqual(row['coordinates']['state'], 'repairing')
                self.assertEqual(row['coordinates']['repairDeadline'], expected_deadline.isoformat())
                self.assertEqual(row['next_scan_at'], expected_deadline)
                self.assertEqual(_snapshot_count(conn, row['session_id']), 0)

    def test_ready_close_idempotent_under_backlog(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            ready_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)

            first = repo.scan(now=scan_now)
            self.assertEqual(first[0]['sessionId'], str(ready_id))
            self.assertEqual(_snapshot_count(conn, ready_id), 1)

            second = repo.scan(now=scan_now)
            self.assertNotIn(str(ready_id), [item['sessionId'] for item in second])
            self.assertEqual(_snapshot_count(conn, ready_id), 1)

    def test_unauthorized_ready_close_still_freezes_without_wakeup_bypass(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            ready_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)

            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )
            changes = repo.scan(now=scan_now)
            self.assertEqual(changes[0]['sessionId'], str(ready_id))
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(_snapshot_count(conn, ready_id), 1)
            auth_row = conn.execute(
                'SELECT publication_authorization FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (ready_id,),
            ).fetchone()
            self.assertIsNone(auth_row['publication_authorization'])

            _authorize_clone_from_short_a(conn, snap, ready_id)
            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                False,
            )

    def test_stale_authority_and_out_of_range_keys_excluded_from_ready_slice(self):
        with self.subTest(case='stale_authority'), lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            stale_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET authority_epoch=authority_epoch+1 WHERE session_id=%s',
                (stale_id,),
            )

            changes = repo.scan(now=scan_now)
            self.assertEqual(len(changes), 16)
            self.assertNotIn(str(stale_id), [item['sessionId'] for item in changes])
            self.assertEqual(_snapshot_count(conn, stale_id), 0)

        with self.subTest(case='synthetic_out_of_range_keys'), lane() as (conn, repo, run, snap, _):
            # Synthetic SQL guard fixture: transition() rejects seq > finalSequence,
            # so write keys {"1", "3"} with finalSequence=2 directly to confirm
            # the ready-slice SQL guard rejects non-contiguous keys safely.
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            bad_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=2)
            row = conn.execute(
                'SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (bad_id,),
            ).fetchone()
            coords = deepcopy(row['coordinates'])
            coords['messages'] = {
                '1': coords['messages']['1'],
                '3': dict(
                    messageId=str(uuid4()),
                    commandId=str(uuid4()),
                    contentHash='e' * 64,
                    role='owner',
                ),
            }
            conn.execute(
                'UPDATE owner_truth.live_recovery_sessions SET coordinates=%s WHERE session_id=%s',
                (Jsonb(coords), bad_id),
            )

            changes = repo.scan(now=scan_now)
            self.assertEqual([item['sessionId'] for item in changes], [str(sid) for sid in gap_ids])
            self.assertNotIn(str(bad_id), [item['sessionId'] for item in changes])

    def test_terminal_planner_failure_isolated_for_ready_close_under_backlog(self):
        with lane() as (conn, repo, run, snap, args):
            old_at, wake_at, _, scan_now = _window(conn)
            coords, prev_rev = _settle_short_a(
                conn, run, snap, next_scan_at=old_at, final_sequence=None, run_state='failed'
            )
            _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            next_seq = max((int(k) for k in coords['messages']), default=0) + 1
            repo.apply(
                session_id=str(snap['session_id']),
                context=args['context'],
                authority_epoch=args['authority_epoch'],
                generation=int(run['capture_generation']),
                action='receipt',
                payload=dict(
                    sequence=next_seq,
                    messageId=str(uuid4()),
                    commandId=str(uuid4()),
                    contentHash='f' * 64,
                    role='owner',
                ),
                now=wake_at,
            )

            changes = repo.scan(now=scan_now)
            self.assertEqual(len(changes), 16)
            self.assertEqual(changes[0]['sessionId'], str(snap['session_id']))
            self.assertEqual(changes[0]['state'], 'frozen')
            self.assertEqual(changes[0]['snapshotRevision'], prev_rev + 1)
            self.assertEqual(changes[0]['plannerFailure'], 'LiveLongMemoryError')
            self.assertTrue(all(item['state'] == 'repairing' for item in changes[1:]))

    def test_ready_close_skip_locked_defers_until_unlock(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            target = str(snap['session_id'])
            with psycopg.connect(os.environ['TEST_LIVE_RECOVERY_DSN'], row_factory=dict_row) as locker:
                original = locker.execute(
                    '''SELECT coordinates, next_scan_at
                       FROM owner_truth.live_recovery_sessions
                       WHERE session_id=%s''',
                    (snap['session_id'],),
                ).fetchone()
                try:
                    ready_coords = deepcopy(original['coordinates'])
                    ready_coords['state'] = 'frozen'
                    ready_coords['pendingSnapshot'] = True
                    locker.execute(
                        '''UPDATE owner_truth.live_recovery_sessions
                           SET coordinates=%s, next_scan_at=%s
                           WHERE session_id=%s''',
                        (Jsonb(ready_coords), new_at, snap['session_id']),
                    )
                    locker.execute(
                        "UPDATE owner_truth.live_memory_runs SET state='organizing' WHERE id=%s",
                        (run['id'],),
                    )
                    locker.commit()

                    locker.execute(
                        'SELECT session_id FROM owner_truth.live_recovery_sessions WHERE session_id=%s FOR UPDATE',
                        (target,),
                    )
                    gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
                    conn.execute("SET LOCAL lock_timeout='250ms'")
                    locked_changes = repo.scan(now=scan_now)
                    self.assertEqual(
                        [item['sessionId'] for item in locked_changes],
                        [str(sid) for sid in gap_ids],
                    )
                    self.assertNotIn(target, [item['sessionId'] for item in locked_changes])

                    conn.rollback()
                    locker.rollback()

                    _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
                    unlocked_changes = repo.scan(now=scan_now)
                    self.assertEqual(unlocked_changes[0]['sessionId'], target)
                    self.assertEqual(unlocked_changes[0]['state'], 'frozen')
                finally:
                    conn.rollback()
                    locker.rollback()
                    locker.execute(
                        '''UPDATE owner_truth.live_recovery_sessions
                           SET coordinates=%s, next_scan_at=%s
                           WHERE session_id=%s''',
                        (Jsonb(original['coordinates']), original['next_scan_at'], snap['session_id']),
                    )
                    locker.execute(
                        'UPDATE owner_truth.live_memory_runs SET state=%s WHERE id=%s',
                        (run['state'], run['id']),
                    )
                    locker.commit()


if __name__ == '__main__':
    unittest.main()
