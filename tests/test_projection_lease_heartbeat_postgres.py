"""Private-socket-only, synthetic lease SQL concurrency regression.

Uses the actual repository, with reduced coordination tables preserving job
primary/unique keys and claim indexes. No provider or application data.
"""
import os
import time
import unittest
from threading import Thread, Event
from uuid import uuid4
import re
import psycopg
from app.async_effects.contracts import AsyncEffectIntent, AsyncEffectTarget
from app.async_effects.lease_repository import (
    PostgresAsyncEffectLeaseRepository as Repository,
    AsyncEffectLeaseLost, AsyncEffectLeaseCancelled, AsyncEffectLeaseError,
)

DSN = os.environ.get('DJ_LEASE_TEST_SOCKET')

@unittest.skipUnless(DSN and re.fullmatch(r'host=/private/tmp/dj-lease-[a-zA-Z0-9_-]+/s port=55489 dbname=postgres user=lease_test', DSN), 'private socket required')
class ProjectionLeasePostgresTests(unittest.TestCase):
    def connect(self):
        connection = psycopg.connect(DSN, dbname=self.dbname)
        connection.execute("SET statement_timeout='1500ms'")
        connection.commit()
        return connection

    def setUp(self):
        # Allocate a new, per-case database. Never drop a pre-existing schema.
        self.dbname = "test_projection_" + uuid4().hex
        admin = psycopg.connect(DSN, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(self.dbname)))
        self.addCleanup(
            admin.execute, psycopg.sql.SQL("DROP DATABASE {}").format(psycopg.sql.Identifier(self.dbname))
        )
        self.connections = []
        self.addCleanup(self.close_connections)
        connection = self.open()
        connection.execute('CREATE SCHEMA async_effects')
        connection.execute('''CREATE TABLE async_effects.operations (
            operation_id text PRIMARY KEY, operation_type text, payload_hash text,
            state text DEFAULT 'accepted', attempt int DEFAULT 0,
            terminal_at timestamptz, updated_at timestamptz DEFAULT now())''')
        connection.execute('''CREATE TABLE async_effects.jobs (
            job_id text PRIMARY KEY, operation_id text, owner_subject_id text, vault_id text,
            resource_type text, resource_id text, resource_version int, purpose text,
            authority_epoch int, stable_key text, job_type text, payload_hash text,
            max_attempts int, attempt int DEFAULT 0, state text DEFAULT 'pending',
            available_at timestamptz DEFAULT now(), created_at timestamptz DEFAULT now(),
            updated_at timestamptz DEFAULT now(), terminal_at timestamptz,
            lease_owner text, lease_until timestamptz, heartbeat_at timestamptz,
            cancel_requested_at timestamptz,
            UNIQUE(operation_id,job_type), UNIQUE(vault_id,stable_key,job_type))''')
        connection.execute('CREATE INDEX jobs_claim ON async_effects.jobs(state,available_at,created_at)')
        connection.execute('''CREATE TABLE async_effects.outbox_events (
            event_id text PRIMARY KEY, operation_id text, event_type text,
            payload_hash text, state text DEFAULT 'pending', attempt int DEFAULT 0,
            dispatched_at timestamptz, updated_at timestamptz DEFAULT now())''')
        connection.execute('''CREATE TABLE async_effects.job_attempts (
            attempt_id text PRIMARY KEY, job_id text, operation_id text,
            owner_subject_id text, vault_id text, resource_type text, resource_id text,
            resource_version int, purpose text, authority_epoch int, stable_key text,
            state text, attempt int, error_code text, terminal_reason_code text,
            finished_at timestamptz, updated_at timestamptz DEFAULT now(), UNIQUE(job_id,attempt))''')
        connection.execute('CREATE TABLE async_effects.results (value text)')
        self.intent = AsyncEffectIntent(
            operation_type='ownerTruth.memoryProjection.rebuild',
            target=AsyncEffectTarget(owner_subject_id='synthetic-owner',vault_id='synthetic-vault',
                resource_type='memory',resource_id='synthetic-resource',resource_version=1,
                purpose='ownerTruth.memoryProjection',authority_epoch=1),
            payload_hash='a'*64, event_type='ownerTruth.memoryProjection.rebuild',
            job_type='ownerTruth.memoryProjection.rebuild',max_attempts=3)
        i=self.intent;t=i.target
        connection.execute('INSERT INTO async_effects.operations(operation_id,operation_type,payload_hash) VALUES(%s,%s,%s)',(i.operation_id,i.operation_type,i.payload_hash))
        connection.execute('INSERT INTO async_effects.outbox_events(event_id,operation_id,event_type,payload_hash) VALUES(%s,%s,%s,%s)',(i.outbox_event_id,i.operation_id,i.event_type,i.payload_hash))
        connection.execute('''INSERT INTO async_effects.jobs(job_id,operation_id,owner_subject_id,vault_id,
            resource_type,resource_id,resource_version,purpose,authority_epoch,stable_key,job_type,payload_hash,max_attempts)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (i.job_id,i.operation_id,t.owner_subject_id,t.vault_id,t.resource_type,t.resource_id,
             t.resource_version,t.purpose,t.authority_epoch,i.stable_key,i.job_type,i.payload_hash,i.max_attempts))
        connection.commit()
        self.lease=Repository(connection).claim_next(worker_id='lease-test',lease_seconds=1,supported_job_types=[i.job_type])
        connection.commit()
        self.main=connection

    def open(self):
        c=self.connect(); self.connections.append(c); return c

    def close_connections(self):
        for c in self.connections:
            c.rollback();c.close()

    def test_default_share_still_blocks_heartbeat_red_control(self):
        Repository(self.main).load_intent(self.lease)
        other=self.open(); other.execute("SET LOCAL lock_timeout='150ms'")
        with self.assertRaises(psycopg.errors.LockNotAvailable):
            Repository(other).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=True)

    def test_projection_renews_beyond_initial_deadline_and_excludes_claim(self):
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        other=self.open()
        for _ in range(4):
            time.sleep(.35)
            Repository(other).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=True);other.commit()
        self.assertIsNone(Repository(other).claim_next(worker_id='contender',lease_seconds=1,supported_job_types=[self.intent.job_type]))
        other.commit()
        last_heartbeat = other.execute('SELECT heartbeat_at FROM async_effects.jobs').fetchone()[0]
        self.main.execute("INSERT INTO async_effects.results VALUES ('projection+receipt')")
        Repository(self.main).complete(self.lease,outcome='succeeded',expected_intent=self.intent)
        self.main.commit()
        terminal = other.execute('SELECT terminal_at FROM async_effects.jobs').fetchone()[0]
        self.assertGreaterEqual(terminal, last_heartbeat)
        self.assertEqual(other.execute('SELECT state FROM async_effects.jobs').fetchone()[0],'succeeded')
        self.assertEqual(other.execute('SELECT count(*) FROM async_effects.results').fetchone()[0],1)

    def test_expired_lease_not_resurrected_by_old_transaction_now(self):
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        self.main.execute("INSERT INTO async_effects.results VALUES ('must rollback')")
        time.sleep(1.1)
        other=self.open()
        self.assertIsNone(Repository(other).claim_next(worker_id='contender',lease_seconds=1,supported_job_types=[self.intent.job_type]));other.commit()
        with self.assertRaises(AsyncEffectLeaseLost):
            Repository(self.main).complete(self.lease,outcome='succeeded',expected_intent=self.intent)
        self.main.rollback()
        self.assertEqual(other.execute('SELECT count(*) FROM async_effects.results').fetchone()[0],0)
        self.assertIsNotNone(Repository(other).claim_next(worker_id='contender',lease_seconds=1,supported_job_types=[self.intent.job_type]))

    def test_cancellation_is_prompt_and_rolls_back_result(self):
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        self.main.execute("INSERT INTO async_effects.results VALUES ('must rollback')")
        other=self.open();other.execute("SET LOCAL lock_timeout='150ms'")
        Repository(other).request_cancel(self.lease.job_id);other.commit()
        with self.assertRaises(AsyncEffectLeaseCancelled):
            Repository(self.main).complete(self.lease,outcome='succeeded',expected_intent=self.intent)
        self.main.rollback()
        self.assertEqual(other.execute('SELECT count(*) FROM async_effects.results').fetchone()[0],0)

    def test_stale_attempt_cannot_complete_after_reclaim(self):
        time.sleep(1.1)
        other=self.open()
        replacement=Repository(other).claim_next(worker_id='contender',lease_seconds=1,supported_job_types=[self.intent.job_type]);other.commit()
        self.assertEqual(replacement.attempt,2)
        with self.assertRaises(AsyncEffectLeaseLost):
            Repository(self.main).load_intent(self.lease,allow_heartbeat=True)

    def test_heartbeat_committed_before_load_is_visible_and_final_update_works(self):
        other=self.open();Repository(other).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=True);other.commit()
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        Repository(other).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=True);other.commit()
        Repository(self.main).complete(self.lease,outcome='succeeded',expected_intent=self.intent);self.main.commit()
        with self.assertRaises(AsyncEffectLeaseLost):
            Repository(other).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=True)

    def test_projection_error_rolls_back_before_retry(self):
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        self.main.execute("INSERT INTO async_effects.results VALUES ('must rollback')")
        self.main.rollback()
        Repository(self.main).release_retryable(self.lease,retry_seconds=1);self.main.commit()
        other=self.open()
        self.assertEqual(other.execute('SELECT count(*) FROM async_effects.results').fetchone()[0],0)
        self.assertEqual(other.execute('SELECT state FROM async_effects.jobs').fetchone()[0],'retryWait')

    def test_default_transaction_clock_control_can_complete_after_wall_expiry(self):
        # Historical behavior is retained for shared callers; projection opts in.
        Repository(self.main).load_intent(self.lease)
        time.sleep(1.1)
        Repository(self.main).complete(self.lease,outcome='succeeded')
        self.main.commit()
        self.assertEqual(self.main.execute('SELECT state FROM async_effects.jobs').fetchone()[0],'succeeded')

    def test_key_and_immutable_operation_locks_remain_protected(self):
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        other=self.open()
        for statement in (
            "UPDATE async_effects.jobs SET job_id='changed'",
            "UPDATE async_effects.operations SET payload_hash='changed'",
            "UPDATE async_effects.outbox_events SET payload_hash='changed'",
        ):
            other.execute("SET LOCAL lock_timeout='100ms'")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                other.execute(statement)
            other.rollback()

    def test_inflight_heartbeat_allows_load_then_completion_serializes(self):
        other=self.open()
        Repository(other).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=True)
        # Renewal holds its non-key row lock before the projection reads.
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        done=Event(); errors=[]
        def finish():
            try:
                Repository(self.main).complete(self.lease,outcome='succeeded',expected_intent=self.intent)
                self.main.commit()
            except Exception as exc:
                errors.append(exc)
            finally:
                done.set()
        thread=Thread(target=finish);thread.start()
        observer=self.open()
        deadline=time.monotonic()+.5
        blocked=False
        try:
            while time.monotonic()<deadline:
                blockers=observer.execute('SELECT pg_blocking_pids(%s)',(self.main.info.backend_pid,)).fetchone()[0]
                observer.commit()
                if other.info.backend_pid in blockers:
                    blocked=True;break
                time.sleep(.01)
        finally:
            other.commit()
            thread.join(2)
        self.assertTrue(blocked, 'completion must serialize against the in-flight renewal')
        self.assertTrue(done.is_set())
        self.assertEqual(errors,[])

    def _heartbeat_waits_past_deadline(self, *, enforce_wall_clock, update=True):
        blocker=self.open()
        blocker.execute("UPDATE async_effects.jobs SET updated_at=clock_timestamp()" if update else "SELECT job_id FROM async_effects.jobs FOR NO KEY UPDATE")
        renewal=self.open(); done=Event(); errors=[]
        def renew():
            try:
                Repository(renewal).heartbeat(self.lease,lease_seconds=1,enforce_wall_clock=enforce_wall_clock)
                renewal.commit()
            except Exception as exc:
                errors.append(exc);renewal.rollback()
            finally:
                done.set()
        thread=Thread(target=renew);thread.start()
        observer=self.open(); deadline=time.monotonic()+.5;blocked=False
        try:
            while time.monotonic()<deadline:
                blockers=observer.execute('SELECT pg_blocking_pids(%s)',(renewal.info.backend_pid,)).fetchone()[0]
                observer.commit()
                if blocker.info.backend_pid in blockers:
                    blocked=True;break
                time.sleep(.01)
            # Hold the actual independent lock beyond the original lease.
            time.sleep(1.1)
        finally:
            blocker.commit();thread.join(2)
        self.assertTrue(blocked)
        self.assertTrue(done.is_set())
        return errors

    def test_default_heartbeat_clock_control_resurrects_after_lock_wait(self):
        self.assertEqual(self._heartbeat_waits_past_deadline(enforce_wall_clock=False),[])

    def test_projection_heartbeat_cannot_resurrect_after_lock_wait(self):
        errors=self._heartbeat_waits_past_deadline(enforce_wall_clock=True)
        self.assertEqual(len(errors),1)
        self.assertIsInstance(errors[0],AsyncEffectLeaseLost)

    def test_projection_heartbeat_cannot_resurrect_after_lock_only_wait(self):
        errors=self._heartbeat_waits_past_deadline(enforce_wall_clock=True,update=False)
        self.assertEqual(len(errors),1)
        self.assertIsInstance(errors[0],AsyncEffectLeaseLost)

    def test_projection_completion_cannot_commit_after_lock_only_wait(self):
        Repository(self.main).load_intent(self.lease,allow_heartbeat=True)
        self.main.execute("INSERT INTO async_effects.results VALUES ('must rollback')")
        blocker=self.open()
        blocker.execute('SELECT job_id FROM async_effects.jobs FOR NO KEY UPDATE')
        done=Event();errors=[]
        def finish():
            try:
                Repository(self.main).complete(self.lease,outcome='succeeded',expected_intent=self.intent)
                self.main.commit()
            except Exception as exc:
                errors.append(exc);self.main.rollback()
            finally:
                done.set()
        thread=Thread(target=finish);thread.start()
        observer=self.open();deadline=time.monotonic()+.5;blocked=False
        try:
            while time.monotonic()<deadline:
                blockers=observer.execute('SELECT pg_blocking_pids(%s)',(self.main.info.backend_pid,)).fetchone()[0]
                observer.commit()
                if blocker.info.backend_pid in blockers:
                    blocked=True;break
                time.sleep(.01)
            time.sleep(1.1)
        finally:
            blocker.commit();thread.join(2)
        self.assertTrue(blocked);self.assertTrue(done.is_set())
        self.assertEqual(len(errors),1);self.assertIsInstance(errors[0],AsyncEffectLeaseLost)
        self.assertEqual(observer.execute('SELECT count(*) FROM async_effects.results').fetchone()[0],0)

    def test_changed_intent_rolls_back_publication_even_if_lease_is_current(self):
        repo = Repository(self.main)
        intent = repo.load_intent(self.lease, allow_heartbeat=True)
        self.main.execute("INSERT INTO async_effects.results VALUES ('must rollback')")
        other = self.open()
        other.execute("UPDATE async_effects.jobs SET max_attempts = max_attempts + 1")
        other.commit()
        with self.assertRaisesRegex(AsyncEffectLeaseError, "intent changed"):
            repo.complete(self.lease, outcome="succeeded", expected_intent=intent)
        self.main.rollback()
        self.assertEqual(other.execute("SELECT count(*) FROM async_effects.results").fetchone()[0], 0)
