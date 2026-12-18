"""Regression for two integration gaps found on GitHub main; synthetic only."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import unittest
from uuid import uuid4
from app.observability.events import EvidenceEventConflict
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
from app.services.postgres_store import PostgresStore
from app.services.owner_truth_memory_search_projection import (
    PostgresOwnerTruthMemorySearchDocumentProjectionRepository,
    OwnerTruthMemorySearchProjectionAccessDenied,
)

def operation_event(
    event_id: str,
    *,
    operation_id: str = "op_release_policy",
    reason: str = "policyAllowed",
    occurred_at: str = "2026-07-16T12:00:00+00:00",
):
    return {
        "eventId": event_id,
        "schemaVersion": 1,
        "type": "operation",
        "operationId": operation_id,
        "correlationId": None,
        "principalHash": None,
        "resourceType": "releasePolicy",
        "resourceIdHash": None,
        "state": "succeeded",
        "reason": reason,
        "attempt": 1,
        "occurredAt": occurred_at,
        "env": "test",
        "build": "42",
        "redactionVersion": 1,
        "operation": "releasePolicyDecision",
        "route": "GET /config/runtime",
        "latencyMs": 0,
        "policyVersion": "release-policy-v1",
        "clientBuild": 42,
        "feature": "runtimeConfig",
        "decision": "typedRuntimeContract",
    }

class SearchReadAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.owner, self.vault = str(uuid4()), str(uuid4())
        self.context=OwnerTruthCommandContext(vault_id=self.vault,owner_subject_id=self.owner,actor_subject_id=self.owner)

    def repository(self, vault):
        self.queries=[]
        outer=self
        class Cursor:
            def execute(self, sql, params):
                outer.queries.append((sql,params))
                self.row = vault if len(outer.queries)==1 else None
            def fetchone(self):return self.row
        @contextmanager
        def cursor():yield Cursor()
        repo=PostgresOwnerTruthMemorySearchDocumentProjectionRepository.__new__(PostgresOwnerTruthMemorySearchDocumentProjectionRepository)
        repo._cursor=cursor
        return repo

    def test_owner_without_first_index_still_gets_rebuilding(self):
        repo=self.repository(dict(owner_subject_id=self.owner,authority_epoch=7,status='active'))
        self.assertIsNone(repo.read(context=self.context))
        self.assertEqual(len(self.queries),2)
        self.assertIn('FOR SHARE',self.queries[0][0])

    def test_other_owner_denied_before_missing_index_read(self):
        repo=self.repository(dict(owner_subject_id=str(uuid4()),authority_epoch=7,status='active'))
        with self.assertRaises(OwnerTruthMemorySearchProjectionAccessDenied):repo.read(context=self.context)
        self.assertEqual(len(self.queries),1)

    def test_missing_and_inactive_vault_denied_before_index_read(self):
        for vault in (None,dict(owner_subject_id=self.owner,authority_epoch=7,status='deleted')):
            with self.subTest(vault=vault):
                repo=self.repository(vault)
                with self.assertRaises(OwnerTruthMemorySearchProjectionAccessDenied):repo.read(context=self.context)
                self.assertEqual(len(self.queries),1)


class EvidenceTimezoneTests(unittest.TestCase):
    def store(self, changes=None):
        store=PostgresStore.__new__(PostgresStore)
        def fetchone(sql, params, **kwargs):
            expires = datetime.fromisoformat(params[5]).astimezone(timezone(timedelta(hours=8))) if params[5] else None
            return dict(event_id=params[0],payload_hash=params[7],retention_class=params[4],
                expires_at=expires,legal_hold=params[6],**{}) | (changes or {})
        store._fetchone=fetchone
        return store

    def test_returned_non_utc_same_instant_is_not_a_conflict(self):
        result=self.store().append_evidence_event(operation_event('evt_timezone'),retention_class='rolloutObservation',expires_at_iso='2026-08-15T12:00:00+00:00')
        self.assertEqual(result['outcome'],'appended')

    def test_none_expiration_remains_none(self):
        self.assertEqual(self.store().append_evidence_event(operation_event('evt_no_expiry'),retention_class='rolloutObservation',expires_at_iso=None)['outcome'],'appended')

    def test_real_timestamp_payload_retention_and_hold_conflicts_stay_strict(self):
        for changes in (dict(expires_at=datetime(2026,8,15,12,0,1,tzinfo=timezone.utc)),dict(expires_at=None),dict(payload_hash='different'),dict(retention_class='different'),dict(legal_hold=True)):
            with self.subTest(changes=changes):
                with self.assertRaises(EvidenceEventConflict):
                    self.store(changes).append_evidence_event(operation_event('evt_conflict'),retention_class='rolloutObservation',expires_at_iso='2026-08-15T12:00:00+00:00')

if __name__=='__main__':unittest.main()
