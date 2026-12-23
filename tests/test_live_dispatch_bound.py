"""Real PG tests for bounded recent-candidate dispatch in scan().

Complements tests/test_live_dispatch_guard.py (kept unmodified) by verifying:
- 16 real gaps + 1 authorized new close inside the 60s window saves one cycle.
- Old tasks outside the 60s window are never abandoned and progress via FIFO.
- Tasks beyond the 32-candidate cap are never abandoned across multiple rounds.
- More than 32 ready closes in the window still advance older non-ready rows.
- Concurrent scan() calls with SKIP LOCKED neither block nor duplicate rows.
- Stale authority is excluded both inside and outside the window, and no new
  publication permission requirement is added to scan().
"""
from copy import deepcopy
from datetime import timedelta
import os
import unittest

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.services.owner_truth_live_recovery import PostgresLiveRecoveryRepository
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


def _copy_publication_auth(conn, snap, session_id):
    row = conn.execute(
        '''SELECT publication_authorization, publication_authorized_at
           FROM owner_truth.live_recovery_sessions
           WHERE session_id=%s''',
        (snap['session_id'],),
    ).fetchone()
    assert row is not None and row['publication_authorization'] is not None
    assert row['publication_authorization'].get('feature') == 'ownerTruthCandidateReview'
    auth_copy = deepcopy(row['publication_authorization'])
    conn.execute(
        '''UPDATE owner_truth.live_recovery_sessions
           SET publication_authorization=%s, publication_authorized_at=%s
           WHERE session_id=%s''',
        (Jsonb(auth_copy), row['publication_authorized_at'], session_id),
    )
    return auth_copy


class LiveScanDispatchBoundPostgresTests(unittest.TestCase):
    def test_authorized_new_close_saves_cycle_with_sixteen_in_window_gaps(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            ready_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            expected_auth = _copy_publication_auth(conn, snap, ready_id)

            self.assertIs(
                repo.has_due_ready_recovery(
                    now=new_at + timedelta(seconds=1),
                    lookback_seconds=5.0,
                ),
                True,
            )

            first = repo.scan(now=scan_now)
            self.assertEqual(len(first), 16)
            self.assertEqual(first[0]['sessionId'], str(ready_id))
            self.assertEqual(first[0]['state'], 'frozen')
            self.assertEqual(first[0]['snapshotRevision'], 1)
            self.assertEqual(_snapshot_count(conn, ready_id), 1)
            self.assertEqual(
                [item['sessionId'] for item in first[1:]],
                [str(sid) for sid in gap_ids[:15]],
            )
            self.assertTrue(all(item['state'] == 'repairing' for item in first[1:]))
            self.assertTrue(all(item['snapshotRevision'] == 0 for item in first[1:]))

            auth_row = conn.execute(
                'SELECT publication_authorization FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (ready_id,),
            ).fetchone()
            self.assertEqual(auth_row['publication_authorization'], expected_auth)

            second = repo.scan(now=scan_now)
            self.assertEqual([item['sessionId'] for item in second], [str(gap_ids[15])])
            self.assertEqual(second[0]['state'], 'repairing')
            self.assertEqual(second[0]['snapshotRevision'], 0)
            self.assertEqual(_snapshot_count(conn, ready_id), 1)

    def test_old_tasks_outside_window_not_abandoned_and_progress_across_rounds(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            ancient_ready_id = _clone_closing_session(
                conn, run, snap, at=scan_now - timedelta(seconds=120), final_sequence=1
            )
            ancient_gap_id = _clone_closing_session(
                conn, run, snap, at=scan_now - timedelta(seconds=110), final_sequence=2
            )
            recent_gap_ids = _seed_gap_backlog(conn, run, snap, start_at=new_at, count=16)
            recent_ready_id = _clone_closing_session(
                conn, run, snap, at=new_at + timedelta(milliseconds=100), final_sequence=1
            )

            first = repo.scan(now=scan_now)
            self.assertEqual(len(first), 16)
            self.assertEqual(first[0]['sessionId'], str(recent_ready_id))
            self.assertEqual(first[0]['state'], 'frozen')
            self.assertEqual(first[0]['snapshotRevision'], 1)
            self.assertEqual(
                [item['sessionId'] for item in first[1:]],
                [str(ancient_ready_id), str(ancient_gap_id)]
                + [str(sid) for sid in recent_gap_ids[:13]],
            )
            self.assertEqual(first[1]['state'], 'frozen')
            self.assertEqual(first[1]['snapshotRevision'], 1)
            self.assertEqual(first[2]['state'], 'frozen')
            self.assertEqual(first[2]['snapshotRevision'], 1)
            self.assertTrue(all(item['state'] == 'repairing' for item in first[3:]))

            second = repo.scan(now=scan_now)
            self.assertEqual(
                [item['sessionId'] for item in second],
                [str(sid) for sid in recent_gap_ids[13:]],
            )
            self.assertTrue(all(item['state'] == 'repairing' for item in second))
            self.assertEqual(repo.scan(now=scan_now), [])

            expired_now = new_at + timedelta(seconds=61)
            third = repo.scan(now=expired_now)
            self.assertEqual(
                {item['sessionId'] for item in third},
                {str(sid) for sid in recent_gap_ids},
            )
            self.assertTrue(all(item['state'] == 'frozen' for item in third))
            self.assertTrue(all(item['snapshotRevision'] == 1 for item in third))

    def test_tasks_beyond_candidate_cap_not_abandoned_and_progress_across_rounds(self):
        with self.subTest(case='with_newest_ready_and_older_ready'), lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            older_ready_id = _clone_closing_session(conn, run, snap, at=old_at, final_sequence=1)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=34)
            newest_ready_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)

            first = repo.scan(now=scan_now)
            self.assertEqual(len(first), 16)
            self.assertEqual(first[0]['sessionId'], str(newest_ready_id))
            self.assertEqual(first[0]['state'], 'frozen')
            self.assertEqual(first[1]['sessionId'], str(older_ready_id))
            self.assertEqual(first[1]['state'], 'frozen')
            self.assertEqual(
                [item['sessionId'] for item in first[2:]],
                [str(sid) for sid in gap_ids[:14]],
            )

            second = repo.scan(now=scan_now)
            self.assertEqual(
                [item['sessionId'] for item in second],
                [str(sid) for sid in gap_ids[14:30]],
            )

            third = repo.scan(now=scan_now)
            self.assertEqual(
                [item['sessionId'] for item in third],
                [str(sid) for sid in gap_ids[30:]],
            )
            self.assertEqual(repo.scan(now=scan_now), [])

            all_seen = [item['sessionId'] for item in first + second + third]
            self.assertEqual(len(all_seen), len(set(all_seen)))
            self.assertEqual(
                set(all_seen),
                {str(newest_ready_id), str(older_ready_id)} | {str(sid) for sid in gap_ids},
            )

        with self.subTest(case='older_ready_crowded_out_of_top_32_falls_back_to_fifo'), lane() as (conn, repo, run, snap, _):
            old_at, _, _, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            older_ready_id = _clone_closing_session(conn, run, snap, at=old_at, final_sequence=1)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=34)

            first = repo.scan(now=scan_now)
            self.assertEqual(len(first), 16)
            self.assertEqual(first[0]['sessionId'], str(older_ready_id))
            self.assertEqual(first[0]['state'], 'frozen')
            self.assertEqual(
                [item['sessionId'] for item in first[1:]],
                [str(sid) for sid in gap_ids[:15]],
            )

    def test_over_thirty_two_ready_closes_still_advance_older_gap_and_drain(self):
        with lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            older_gap_id = _clone_closing_session(conn, run, snap, at=old_at, final_sequence=2)
            ready_ids = [
                _clone_closing_session(
                    conn, run, snap, at=new_at + timedelta(milliseconds=i + 1), final_sequence=1
                )
                for i in range(36)
            ]

            first = repo.scan(now=scan_now)
            self.assertEqual(len(first), 16)
            self.assertEqual(
                [item['sessionId'] for item in first[:8]],
                [str(sid) for sid in ready_ids[4:12]],
            )
            self.assertEqual(first[8]['sessionId'], str(older_gap_id))
            self.assertEqual(first[8]['state'], 'repairing')
            self.assertEqual(
                [item['sessionId'] for item in first[9:13]],
                [str(sid) for sid in ready_ids[:4]],
            )
            self.assertEqual(
                [item['sessionId'] for item in first[13:16]],
                [str(sid) for sid in ready_ids[12:15]],
            )

            second = repo.scan(now=scan_now)
            self.assertEqual(len(second), 16)
            self.assertEqual(
                {item['sessionId'] for item in second},
                {str(sid) for sid in ready_ids[15:31]},
            )

            third = repo.scan(now=scan_now)
            self.assertEqual(len(third), 5)
            self.assertEqual(
                {item['sessionId'] for item in third},
                {str(sid) for sid in ready_ids[31:]},
            )
            self.assertEqual(repo.scan(now=scan_now), [])

            all_ids = [item['sessionId'] for item in first + second + third]
            self.assertEqual(len(all_ids), len(set(all_ids)))
            self.assertEqual(
                set(all_ids),
                {str(older_gap_id)} | {str(sid) for sid in ready_ids},
            )
            self.assertEqual(_snapshot_count(conn, older_gap_id), 0)
            for sid in ready_ids:
                self.assertEqual(_snapshot_count(conn, sid), 1)

    def test_concurrent_scans_do_not_block_or_duplicate_rows(self):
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

                    # First worker claims and holds row lock without committing.
                    locker.execute("SET LOCAL lock_timeout='250ms'")
                    worker1_repo = PostgresLiveRecoveryRepository(locker)
                    worker1_changes = worker1_repo.scan(now=scan_now, limit=2)
                    self.assertEqual([item['sessionId'] for item in worker1_changes], [target])
                    self.assertEqual(worker1_changes[0]['state'], 'frozen')

                    # Second worker sees uncommitted peer locks, skips target,
                    # still accelerates its own unlocked ready close.
                    gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
                    unlocked_ready_id = _clone_closing_session(
                        conn, run, snap, at=new_at + timedelta(milliseconds=1), final_sequence=1
                    )
                    conn.execute("SET LOCAL lock_timeout='250ms'")
                    worker2_changes = repo.scan(now=scan_now)
                    worker2_ids = [item['sessionId'] for item in worker2_changes]
                    self.assertNotIn(target, worker2_ids)
                    self.assertEqual(worker2_changes[0]['sessionId'], str(unlocked_ready_id))
                    self.assertEqual(worker2_changes[0]['state'], 'frozen')
                    self.assertEqual(worker2_ids[1:], [str(sid) for sid in gap_ids[:15]])

                    conn.rollback()
                    locker.rollback()

                    # After peer rollback, target becomes claimable again.
                    _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
                    after_changes = repo.scan(now=scan_now)
                    self.assertEqual(after_changes[0]['sessionId'], target)
                    self.assertEqual(after_changes[0]['state'], 'frozen')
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

    def test_stale_authority_excluded_and_old_backlog_only_advances_fifo(self):
        with self.subTest(case='stale_authority_inside_and_outside_window'), lane() as (conn, repo, run, snap, _):
            old_at, _, new_at, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            gap_ids = _seed_gap_backlog(conn, run, snap, start_at=old_at, count=16)
            stale_recent_id = _clone_closing_session(conn, run, snap, at=new_at, final_sequence=1)
            stale_old_id = _clone_closing_session(
                conn, run, snap, at=scan_now - timedelta(seconds=120), final_sequence=1
            )
            conn.execute(
                '''UPDATE owner_truth.live_recovery_sessions
                   SET authority_epoch=authority_epoch+1
                   WHERE session_id=ANY(%s)''',
                ([stale_recent_id, stale_old_id],),
            )

            changes = repo.scan(now=scan_now)
            self.assertEqual([item['sessionId'] for item in changes], [str(sid) for sid in gap_ids])
            self.assertEqual(_snapshot_count(conn, stale_recent_id), 0)
            self.assertEqual(_snapshot_count(conn, stale_old_id), 0)
            self.assertEqual(repo.scan(now=scan_now), [])

        with self.subTest(case='unauthorized_ready_close_gains_no_permission'), lane() as (conn, repo, run, snap, _):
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
            auth_row = conn.execute(
                'SELECT publication_authorization FROM owner_truth.live_recovery_sessions WHERE session_id=%s',
                (ready_id,),
            ).fetchone()
            self.assertIsNone(auth_row['publication_authorization'])

        with self.subTest(case='old_backlog_outside_window_advances_without_ready_hits'), lane() as (conn, repo, run, snap, _):
            old_at, _, _, scan_now = _window(conn)
            _settle_short_a(conn, run, snap, next_scan_at=old_at)
            old_gaps = _seed_gap_backlog(
                conn, run, snap, start_at=scan_now - timedelta(seconds=90), count=17
            )

            first = repo.scan(now=scan_now)
            self.assertEqual([item['sessionId'] for item in first], [str(sid) for sid in old_gaps[:16]])
            self.assertTrue(all(item['state'] == 'frozen' for item in first))
            second = repo.scan(now=scan_now)
            self.assertEqual([item['sessionId'] for item in second], [str(old_gaps[16])])
            self.assertEqual(second[0]['state'], 'frozen')
            self.assertEqual(repo.scan(now=scan_now), [])


if __name__ == '__main__':
    unittest.main()
