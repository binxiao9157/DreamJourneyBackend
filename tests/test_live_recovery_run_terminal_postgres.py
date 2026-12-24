"""Real PG boundary checks. Seed with scripts/backend-live-recovery-run-terminal-smoke.py.

Set TEST_LIVE_RECOVERY_DSN to that disposable local database. No production DSN.
Controlled fault fixtures are rolled back or restored; no model is invoked here.
"""
import os
from pathlib import Path
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from urllib.parse import urlparse

import unittest
from contextlib import contextmanager
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.owner_truth_live_recovery import PostgresLiveRecoveryRepository, LiveRecoveryConflict


@contextmanager
def lane():
    dsn = os.environ.get('TEST_LIVE_RECOVERY_DSN')
    if not dsn:
        raise unittest.SkipTest('requires disposable local PG smoke database')
    parsed = urlparse(dsn)
    assert parsed.hostname in {'localhost', '127.0.0.1'}
    assert parsed.path.startswith('/dj_live_recovery_')
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        run = conn.execute("SELECT * FROM owner_truth.live_memory_runs WHERE product_session_id='short-A'").fetchone()
        assert run is not None, 'run the local smoke script first'
        snap = conn.execute('''SELECT s.* FROM owner_truth.live_recovery_snapshots s
            JOIN owner_truth.interview_sessions i ON i.id=s.session_id WHERE i.product_session_id='short-A' ''').fetchone()
        context = OwnerTruthCommandContext(vault_id=run['vault_id'], owner_subject_id=run['owner_subject_id'], actor_subject_id=run['owner_subject_id'])
        args = dict(snapshot_id=str(snap['id']), source_id=str(snap['source_id']), manifest=snap['publication_manifest'], context=context, authority_epoch=run['authority_epoch'])
        repo = PostgresLiveRecoveryRepository(conn)
        try:
            yield conn, repo, run, snap, args
        finally:
            conn.rollback()


def state(conn, run):
    return conn.execute('SELECT state FROM owner_truth.live_memory_runs WHERE id=%s', (run['id'],)).fetchone()['state']


def organizing(conn, run):
    conn.execute("UPDATE owner_truth.live_memory_runs SET state='organizing' WHERE id=%s", (run['id'],))


def _check_publication_settles_and_replay_keeps_budget(lane):
    conn, repo, run, snap, args = lane
    organizing(conn, run)
    repo.publish_snapshot(**args)
    repo.publish_snapshot(**args)
    result = conn.execute('SELECT * FROM owner_truth.live_memory_runs WHERE id=%s', (run['id'],)).fetchone()
    assert result['state'] == 'published'
    for field in ('provider_request_count', 'reserved_input_tokens', 'reserved_output_tokens', 'organization_started_at', 'last_progress_at', 'budget_policy_hash', 'failure_code'):
        assert result[field] == run[field]


def _check_ineligible_run_is_not_finished(lane, guard):
    conn, repo, run, snap, args = lane
    organizing(conn, run)
    if guard == 'unfrozen-body':
        conn.execute("UPDATE owner_truth.live_recovery_sessions SET coordinates=jsonb_set(coordinates,'{pendingSnapshot}','true') WHERE session_id=%s", (snap['session_id'],))
    elif guard == 'newer-snapshot':
        conn.execute('''INSERT INTO owner_truth.live_recovery_snapshots (id,session_id,revision,snapshot_hash,snapshot)
            VALUES (%s,%s,%s,%s,%s)''', (uuid4(), snap['session_id'], snap['revision']+1, snap['snapshot_hash'], Jsonb(snap['snapshot'])))
    elif guard == 'pending-atom':
        conn.execute("UPDATE owner_truth.live_memory_work_units SET state='planned' WHERE run_id=%s AND kind='atomExtraction'", (run['id'],))
    else:
        conn.execute("UPDATE owner_truth.live_memory_runs SET state='failed',failure_code='controlled-original-fault' WHERE id=%s", (run['id'],))
    repo.publish_snapshot(**args)
    assert state(conn, run) == ('failed' if guard == 'failed-run' else 'organizing')


def _check_cross_identity_rejected(lane, invalid):
    conn, repo, run, snap, args = lane
    bad = deepcopy(args)
    if invalid == 'source': bad['source_id'] = str(uuid4())
    elif invalid == 'hash': bad['manifest']['hash'] = '0'*64
    elif invalid == 'owner': bad['context'] = replace(args['context'], owner_subject_id='other', actor_subject_id='other')
    else: bad['authority_epoch'] += 1
    organizing(conn, run)
    with unittest.TestCase().assertRaises(LiveRecoveryConflict):
        repo.publish_snapshot(**bad)
    assert state(conn, run) == 'organizing'
    assert conn.execute('SELECT publication_manifest FROM owner_truth.live_recovery_snapshots WHERE id=%s',(snap['id'],)).fetchone()['publication_manifest'] == snap['publication_manifest']


def _check_later_transaction_fault_rolls_back_snapshot_and_run(lane):
    conn, repo, run, snap, args = lane
    organizing(conn, run)
    conn.execute("UPDATE owner_truth.live_recovery_snapshots SET state='pending' WHERE id=%s", (snap['id'],))
    with unittest.TestCase().assertRaisesRegex(RuntimeError, 'after publication'):
        with conn.transaction():
            repo.publish_snapshot(**args)
            assert state(conn, run) == 'published'
            raise RuntimeError('after publication')
    assert state(conn, run) == 'organizing'
    assert conn.execute('SELECT state FROM owner_truth.live_recovery_snapshots WHERE id=%s',(snap['id'],)).fetchone()['state'] == 'pending'


def _check_empty_snapshot_no_change_finishes(lane):
    conn, repo, run, snap, args = lane
    organizing(conn, run)
    empty = deepcopy(snap['snapshot']); empty['messages'] = {}; empty['revision'] += 1
    new_id = uuid4()
    conn.execute('''INSERT INTO owner_truth.live_recovery_snapshots (id,session_id,revision,snapshot_hash,snapshot)
        VALUES (%s,%s,%s,%s,%s)''',(new_id,snap['session_id'],empty['revision'],snap['snapshot_hash'],Jsonb(empty)))
    repo.publish_snapshot(**{**args,'snapshot_id':str(new_id),'source_id':None,'manifest':None})
    assert state(conn,run) == 'published'
    assert conn.execute('SELECT state,failure_code FROM owner_truth.live_recovery_snapshots WHERE id=%s',(new_id,)).fetchone() == dict(state='noChange',failure_code='noOwnerText')


class RecoveryRunTerminalPostgresTests(unittest.TestCase):
    def test_launch_waits_only_for_active_queued_projection_behind_current_versions(self):
        from types import SimpleNamespace
        from app.async_effects.repository import PostgresEffectKernelRepository
        from app.services.owner_truth_memory_projection_effects import build_memory_projection_rebuild_effect_intent_for_version
        from app.services.postgres_store import PostgresStore
        with lane() as (conn, _, run, *_):
            owner = run['owner_subject_id']
            # Run the actual scheduling query inside the fixture's rollback-only transaction.
            reader = SimpleNamespace(_fetchone=lambda sql, params: conn.execute(sql, params).fetchone())
            def pending():
                return PostgresStore.live_owner_projection_pending(reader, owner)
            # The smoke rotates the personal vault independently of the Live fixture vault.
            epoch = conn.execute("SELECT authority_epoch FROM owner_truth.vaults WHERE vault_id=%s",
                                 (owner,)).fetchone()["authority_epoch"]
            conn.execute("INSERT INTO owner_truth.memory_revisions(vault_id,revision) VALUES(%s,1)", (owner,))
            conn.execute("""INSERT INTO owner_truth.memory_projection_checkpoints
                (vault_id,authority_epoch,owner_subject_id,projection_source,state,entry_count,source_hash,
                 projection_hash,schema_version,created_at,updated_at,rights_revision,rights_event_hash,memory_revision)
                SELECT owner_subject_id, %s, owner_subject_id, projection_source, 'ready',
                       entry_count, source_hash, projection_hash, schema_version, created_at, updated_at,
                       0, 'none', 1
                FROM owner_truth.memory_projection_checkpoints WHERE vault_id=%s""", (epoch, run['vault_id']))
            conn.execute("UPDATE owner_truth.memory_revisions SET revision=2 WHERE vault_id=%s", (owner,))
            self.assertFalse(pending())
            PostgresEffectKernelRepository(conn).accept(build_memory_projection_rebuild_effect_intent_for_version(
                context=OwnerTruthCommandContext(vault_id=owner, owner_subject_id=owner, actor_subject_id=owner),
                memory_version_id=str(uuid4()), memory_version=1, authority_epoch=epoch, content_hash='a'*64))
            self.assertTrue(pending())
            conn.execute("""UPDATE owner_truth.memory_projection_checkpoints
                            SET memory_revision=2, state='ready' WHERE vault_id=%s""", (owner,))
            self.assertFalse(pending())
            for revision, state in [(1, 'active'), (2, 'revoked')]:
                conn.execute("""INSERT INTO owner_truth.projection_rights_events
                    (vault_id,authority_epoch,revision,owner_subject_id,rights_state,event_hash,command_id_hash)
                    VALUES(%s,%s,%s,%s,%s,%s,%s)""", (owner, epoch, revision, owner, state,
                                                       str(revision)*64, str(revision+2)*64))
                self.assertEqual(pending(), state == 'active')

    def test_expiry_preview_lock_renewal_batch_rollback_and_dedupe(self):
        from app.services.owner_truth_echo_conversation_context import PostgresOwnerTruthEchoConversationContextRepository
        with lane() as (conn, _, run, _, args):
            ctx = args["context"]
            repo = PostgresOwnerTruthEchoConversationContextRepository(conn)
            before = conn.execute("SELECT count(*) AS n FROM owner_truth.echo_answer_turns").fetchone()
            self.assertGreater(before["n"], 0)
            for name in ["expired", "forgotten", "active", "on-read"]:
                repo.append_exchange(context=ctx, product_session_id=name, request_id=name,
                                     user_text="旧问题", assistant_text="旧回复")
            conn.execute("""UPDATE owner_truth.echo_conversation_contexts SET expires_at=now()
                         WHERE product_session_id IN ('expired','forgotten','on-read')""")
            self.assertFalse(repo.read(context=ctx, product_session_id="on-read").turns)
            self.assertEqual(repo.expire_batch(apply=False)["backlog"], 2)
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                with conn.transaction():
                    self.assertEqual(repo.expire_batch(apply=True, limit=1)["backlog"], 1)
                    raise RuntimeError("rollback")
            self.assertEqual(repo.expire_batch(apply=True)["deleted"], 2)
            self.assertEqual(repo.expire_batch(apply=True)["deleted"], 0)
            self.assertTrue(repo.read(context=ctx, product_session_id="active").turns)
            self.assertEqual(before, conn.execute("SELECT count(*) AS n FROM owner_truth.echo_answer_turns").fetchone())

            # A second connection is renewing this expired row. Never block or
            # delete its new version, even when the first scan saw it expired.
            with psycopg.connect(os.environ["TEST_LIVE_RECOVERY_DSN"]) as other:
                other.execute("""INSERT INTO owner_truth.echo_conversation_contexts
                    (vault_id,owner_subject_id,product_session_id,expires_at) VALUES (%s,%s,'renew',now())""",
                    (ctx.vault_id, ctx.owner_subject_id))
                other.commit()
                try:
                    other.execute("""UPDATE owner_truth.echo_conversation_contexts SET expires_at=now()+interval '1 day'
                                     WHERE product_session_id='renew'""")
                    self.assertEqual(repo.expire_batch(apply=True)["deleted"], 0)
                    other.commit()
                    self.assertEqual(repo.expire_batch(apply=True)["backlog"], 0)
                finally:
                    other.rollback()
                    other.execute("DELETE FROM owner_truth.echo_conversation_contexts WHERE product_session_id='renew'")

    def test_expiry_removes_turn_bodies_without_requests_before_forgetting_digests(self):
        from app.services.owner_truth_echo_conversation_context import PostgresOwnerTruthEchoConversationContextRepository
        with lane() as (conn, _, run, _, _), psycopg.connect(os.environ["TEST_LIVE_RECOVERY_DSN"]) as other:
            repo = PostgresOwnerTruthEchoConversationContextRepository(conn)
            session = str(uuid4())
            # Smoke data can age during a long run. Exclude it inside this rollback-only fixture.
            conn.execute("""UPDATE owner_truth.echo_answer_turns SET expires_at=now()+interval '1 day'
                            WHERE expires_at<=now()""")
            def insert(db, turn, days):
                db.execute("""INSERT INTO owner_truth.echo_answer_turns
                    (vault_id,owner_subject_id,persona_scope,product_session_id,client_turn_id,
                     request_hash,authority_epoch,state,body,expires_at,forget_at)
                    VALUES (%s,%s,'personal',%s,%s,'digest',%s,'answered',%s,
                        now() + %s * interval '1 day',now() + %s * interval '1 day')""",
                    (run['vault_id'],run['owner_subject_id'],session,turn,run['authority_epoch'],
                     Jsonb(dict(query='PRIVATE')),days,days+6))
            def rows():
                return {r['client_turn_id']: (r['body'],r['state'],r['request_hash']) for r in conn.execute(
                    "SELECT * FROM owner_truth.echo_answer_turns WHERE product_session_id=%s",(session,))}
            for name, days in [('active',1),('due',0),('older',-2),('forget',-7),('forget2',-8)]:
                insert(conn,name,days)
            insert(other,'locked',-4)
            other.commit()
            try:
                other.execute("SELECT ordinal FROM owner_truth.echo_answer_turns WHERE product_session_id=%s FOR UPDATE",(session,))
                original = rows()
                preview = repo.expire_batch()['turns']
                self.assertEqual((preview['redactionBacklog'],preview['forgetBacklog']),(3,2))
                self.assertNotIn('PRIVATE',str(preview))
                self.assertEqual(original,rows())
                with self.assertRaisesRegex(RuntimeError,'rollback'):
                    with conn.transaction():
                        repo.expire_batch(apply=True)
                        raise RuntimeError('rollback')
                self.assertEqual(original,rows())
                for remaining in (1,0):
                    batch = repo.expire_batch(apply=True,limit=1)['turns']
                    self.assertEqual((batch['redacted'],batch['deleted']),(1,1))
                    self.assertEqual((batch['redactionBacklog'],batch['forgetBacklog']),(remaining+1,remaining))
                self.assertEqual(rows()['locked'],original['locked'])
                other.rollback()
                with conn.transaction(force_rollback=True):
                    self.assertEqual(repo.expire_batch(apply=True)['turns']['redacted'],1)
                    again = repo.expire_batch(apply=True)['turns']
                    self.assertEqual((again['redacted'],again['deleted'],again['redactionBacklog']),(0,0,0))
                    self.assertEqual(rows(),dict(active=original['active'],**{
                        key:(None,'expired','digest') for key in ('due','older','locked')}))
            finally:
                conn.rollback()
                other.rollback()
                other.execute("DELETE FROM owner_truth.echo_answer_turns WHERE product_session_id=%s",(session,))
                other.commit()

    def test_close_and_restarted_scan_keep_lease_cutoff_and_no_change_gap(self):
        for scan_first in (False, True):
            with self.subTest(scan_first=scan_first), lane() as (conn, repo, run, snap, args):
                sid = str(snap["session_id"])
                scope = dict(session_id=sid, context=args["context"], authority_epoch=args["authority_epoch"])
                now = datetime.now(timezone.utc)
                lease = now - timedelta(seconds=110)
                record = conn.execute("SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s",
                                      (sid,)).fetchone()["coordinates"]
                # Leave the old immutable snapshot in place, with only the assistant
                # message in the new input. Neither ordering may extend the lease.
                record.update(state="collecting", leaseDeadline=lease.isoformat(), finalSequence=None,
                              repairDeadline=None, closeRequestedAt=None, messages={"1": record["messages"]["2"]})
                conn.execute("""UPDATE owner_truth.live_recovery_sessions SET coordinates=%s,next_scan_at=%s
                                WHERE session_id=%s""", (Jsonb(record), lease, sid))
                if scan_first:
                    repo.scan(now=now)
                repo.apply(**scope, generation=1, action="close", payload={"finalSequence": 2}, now=now)
                repo = PostgresLiveRecoveryRepository(conn)
                repo.scan(now=now + timedelta(seconds=1))
                new_id = conn.execute("""SELECT id FROM owner_truth.live_recovery_snapshots
                    WHERE session_id=%s AND revision>%s ORDER BY revision DESC LIMIT 1""",
                    (sid, snap["revision"])).fetchone()["id"]
                repo.publish_snapshot(**{**args, "snapshot_id": str(new_id), "source_id": None, "manifest": None})
                current = repo.read(**scope)
                self.assertEqual(datetime.fromisoformat(current["repairDeadline"]), lease + timedelta(seconds=60))
                self.assertEqual(current["missingRanges"], [[2, 2]])
                self.assertEqual(current["publication"]["state"], "noChange")
                self.assertEqual(current["publication"]["completeness"], "partial")
                self.assertTrue(current["publication"]["isPartial"])
                # Install within the fixture transaction so the actual deployment view is checked too.
                contract = (Path(__file__).resolve().parents[1]/'deploy/admin-observer-v1.sql').read_text()
                conn.execute(contract.split('BEGIN;',1)[1].rsplit('COMMIT;',1)[0])
                observed = conn.execute("""SELECT session_publication FROM dj_admin_contract.sessions_v1
                                           WHERE id=%s""",('session:'+sid,)).fetchone()['session_publication']
                self.assertEqual((observed['state'],observed['completeness']),('noChange','partial'))
                repo.apply(**scope, generation=1, action="close", payload={"finalSequence": 2}, now=now)
                repo.scan(now=now + timedelta(seconds=2))
                self.assertEqual(repo.read(**scope)["snapshotRevision"], current["snapshotRevision"])

    def test_session_review_is_bound_to_authority_snapshot_and_current_index(self):
        from app.services.owner_truth_live_topics import PostgresLiveTopicRepository, LiveThemeConflict
        with lane() as (conn, repo, run, snap, args):
            topics = PostgresLiveTopicRepository(conn)
            scope = dict(context=args["context"], session_id=str(snap["session_id"]),
                         generation=run["capture_generation"], revision=snap["revision"])
            status = topics.session_review(**scope)
            self.assertEqual(status["pendingCount"], 0)
            self.assertEqual(status["indexState"], "ready")
            for change in (dict(session_id=str(uuid4())), dict(revision=snap["revision"]+1),
                           dict(generation=42), dict(context=replace(scope["context"], actor_subject_id="foreign"))):
                with self.assertRaises(LiveThemeConflict):
                    topics.session_review(**{**scope, **change})
            with self.assertRaises(LiveThemeConflict):
                topics.session_review(**scope, retry=True)
            # A ready checkpoint without the corresponding current version is insufficient.
            removed = conn.execute("""DELETE FROM owner_truth.search_documents
                WHERE memory_version_id IN (
                    SELECT id FROM owner_truth.memory_versions WHERE source_id=%s)""", (snap["source_id"],))
            self.assertGreater(removed.rowcount, 0)
            self.assertNotEqual(topics.session_review(**scope)["indexState"], "ready")
            self.assertEqual(conn.execute("SELECT publication_manifest FROM owner_truth.live_recovery_snapshots WHERE id=%s",
                                         (snap["id"],)).fetchone()["publication_manifest"], snap["publication_manifest"])

    def test_blocked_job_reconciles_only_bound_pending_snapshot_and_rolls_back(self):
        with lane() as (conn, repo, run, snap, args):
            from app.async_effects.contracts import AsyncEffectIntent, AsyncEffectTarget
            from app.async_effects.repository import PostgresEffectKernelRepository
            from app.async_effects.lease_repository import PostgresAsyncEffectLeaseRepository
            source = str(uuid4())
            def status():
                return conn.execute("SELECT state,failure_code FROM owner_truth.live_recovery_snapshots WHERE id=%s",
                                    (snap["id"],)).fetchone()
            conn.execute("SAVEPOINT before_terminal")
            # A published manifest is immutable. Use a separate synthetic pending revision.
            pending = uuid4()
            conn.execute("""INSERT INTO owner_truth.sources
                (id,vault_id,owner_subject_id,source_kind,state,source_version,content_hash,
                 policy_version,authority_epoch,row_version,metadata,content_payload)
                SELECT %s,vault_id,owner_subject_id,source_kind,'deleted',source_version,content_hash,
                       policy_version,authority_epoch,row_version,metadata||%s,content_payload
                FROM owner_truth.sources WHERE id=%s""",
                (source, Jsonb({"snapshotId":str(pending),"snapshotRevision":snap["revision"]+1}), snap["source_id"]))
            conn.execute("""INSERT INTO owner_truth.live_recovery_snapshots
                (id,session_id,revision,snapshot,snapshot_hash,source_id)
                SELECT %s,session_id,revision+1,snapshot,snapshot_hash,%s
                FROM owner_truth.live_recovery_snapshots WHERE id=%s""", (pending, source, snap["id"]))
            def pending_status():
                return conn.execute("SELECT state,failure_code FROM owner_truth.live_recovery_snapshots WHERE id=%s",
                                    (pending,)).fetchone()
            intent = AsyncEffectIntent(operation_type="ownerTruth.source.created",
                job_type="ownerTruth.live.recoverySnapshot", payload_hash="a"*64,
                target=AsyncEffectTarget(owner_subject_id=run["owner_subject_id"], vault_id=run["vault_id"],
                    resource_type="source",resource_id=source,resource_version=1,
                    purpose="candidateExtraction",authority_epoch=run["authority_epoch"]))
            PostgresEffectKernelRepository(conn).accept(intent)
            leases = PostgresAsyncEffectLeaseRepository(conn)
            job = leases.claim_next(worker_id="test",lease_seconds=60,supported_job_types=[intent.job_type])
            self.assertEqual(repo.reconcile_terminal_snapshots(job_id=job.job_id, apply=True), [])
            leases.complete(job, outcome="blocked", error_code="sourceInactive")
            self.assertEqual(repo.reconcile_terminal_snapshots(job_id=job.job_id), [str(pending)])
            self.assertEqual(pending_status()["state"], "pending")
            self.assertEqual(repo.reconcile_terminal_snapshots(job_id=job.job_id, apply=True), [str(pending)])
            self.assertEqual(pending_status(), {"state":"failed", "failure_code":"sourceInactive"})
            self.assertEqual(status()["state"], "published")
            self.assertEqual(repo.reconcile_terminal_snapshots(job_id=job.job_id, apply=True), [])
            conn.execute("ROLLBACK TO before_terminal")
            self.assertEqual(status()["state"], "published")
            self.assertIsNone(pending_status())
            self.assertIsNone(conn.execute("SELECT state FROM async_effects.jobs WHERE job_id=%s",
                                          (job.job_id,)).fetchone())

    def test_settles_and_replay_keeps_budget(self):
        with lane() as values: _check_publication_settles_and_replay_keeps_budget(values)

    def test_ineligible_guards(self):
        for guard in ('unfrozen-body', 'newer-snapshot', 'pending-atom', 'failed-run'):
            with self.subTest(guard=guard), lane() as values:
                _check_ineligible_run_is_not_finished(values, guard)

    def test_identity_guards(self):
        for invalid in ('source', 'hash', 'owner', 'epoch'):
            with self.subTest(invalid=invalid), lane() as values:
                _check_cross_identity_rejected(values, invalid)

    def test_transaction_abort(self):
        with lane() as values: _check_later_transaction_fault_rolls_back_snapshot_and_run(values)

    def test_empty_snapshot(self):
        with lane() as values: _check_empty_snapshot_no_change_finishes(values)

    def test_concurrent_late_coordinate_wins_over_old_publication(self):
        # Repository-level race, separate from the HTTP/body/default-Worker
        # late repair smoke. Hold the recovery row, apply a controlled receipt,
        # then prove the old publisher waits and cannot finish newer work.
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import time
        with lane() as values:
            conn, repo, run, snap, args = values
            original = conn.execute('SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s FOR UPDATE', (snap['session_id'],)).fetchone()['coordinates']
            altered = deepcopy(original); altered['finalSequence'] = None
            conn.execute('UPDATE owner_truth.live_recovery_sessions SET coordinates=%s WHERE session_id=%s', (Jsonb(altered),snap['session_id']))
            started = Event(); pid = []
            def old_publisher():
                with psycopg.connect(os.environ['TEST_LIVE_RECOVERY_DSN']) as other:
                    other.execute("SET lock_timeout='5s'")
                    pid.append(other.info.backend_pid); started.set()
                    PostgresLiveRecoveryRepository(other).publish_snapshot(**args)
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(old_publisher)
                    try:
                        self.assertTrue(started.wait(2))
                        until = time.monotonic()+2
                        blocked = False
                        while time.monotonic()<until:
                            blocked = conn.execute('SELECT %s=ANY(pg_blocking_pids(%s)) AS blocked',(conn.info.backend_pid,pid[0])).fetchone()['blocked']
                            if blocked: break
                            time.sleep(.01)
                        self.assertTrue(blocked, 'publisher did not wait on recovery row')
                        repo.apply(session_id=str(snap['session_id']),context=args['context'],authority_epoch=args['authority_epoch'],generation=1,action='receipt',payload=dict(sequence=3,messageId=str(uuid4()),commandId=str(uuid4()),contentHash='a'*64,role='owner'))
                        self.assertEqual(state(conn,run),'organizing')
                        conn.commit()
                    finally:
                        conn.rollback()  # release row even if the race assertion fails
                    future.result(timeout=6)
                self.assertEqual(state(conn,run),'organizing')
                pending = conn.execute('SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s',(snap['session_id'],)).fetchone()['coordinates']
                self.assertTrue(pending['pendingSnapshot'])
            finally:
                conn.rollback()
                conn.execute('UPDATE owner_truth.live_recovery_sessions SET coordinates=%s WHERE session_id=%s',(Jsonb(original),snap['session_id']))
                conn.execute('UPDATE owner_truth.live_memory_runs SET state=%s,updated_at=%s WHERE id=%s',(run['state'],run['updated_at'],run['id']))
                conn.commit()
