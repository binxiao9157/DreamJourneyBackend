-- Owned by DreamJourneyBackend/deploy/admin-observer-v1.sql.
-- Installed explicitly by DBA; additive views only; no business table mutation.
BEGIN;
SET LOCAL lock_timeout='2s';
SET LOCAL statement_timeout='10s';
CREATE SCHEMA IF NOT EXISTS dj_admin_contract;
REVOKE ALL ON SCHEMA dj_admin_contract FROM PUBLIC;
CREATE OR REPLACE VIEW dj_admin_contract.accounts_v1 WITH(security_barrier=true) AS
 SELECT md5('dj-admin-v1:'||id) account_id, status, created_at, updated_at FROM public.subjects;
CREATE OR REPLACE VIEW dj_admin_contract.sources_v1 WITH(security_barrier=true) AS
 SELECT s.id::text id,md5('dj-admin-v1:'||s.owner_subject_id) account_id,s.vault_id,
 s.source_kind,s.state,s.source_version,s.row_version,s.created_at,s.updated_at,
 s.metadata->>'sessionId' session_id,
 CASE WHEN s.metadata->>'captureMode'='live' THEN 'live'
 WHEN s.source_kind='text' AND s.metadata->>'origin'='ownerTextCaptureV1' THEN 'archive'
 WHEN s.source_kind='conversation' AND (s.metadata->>'captureMode' IN ('naturalInput','text') OR s.metadata->>'origin'='interviewReviewBatchCandidateProposal') THEN 'text'
 ELSE 'unknown' END entry,
 s.metadata->>'completeness' completeness
 FROM owner_truth.sources s;
-- Mirrors live recovery progress. Count only sequence keys; never project message bodies.
CREATE OR REPLACE VIEW dj_admin_contract.live_publications_v1 WITH(security_barrier=true) AS
 SELECT p.id,p.session_id,p.source_id,r.vault_id,md5('dj-admin-v1:'||r.owner_subject_id) account_id,
        p.revision,p.state,p.failure_code,p.created_at,
        CASE WHEN jsonb_typeof(r.coordinates->'messages') IS DISTINCT FROM 'object' OR seq.invalid<>0
               THEN 'unverified'
             WHEN seq.received < coalesce(pos.final_seq,seq.highest) THEN 'partial'
             WHEN p.state IN ('published','noChange') AND r.coordinates->>'state'='frozen'
              AND r.coordinates->'pendingSnapshot'='false'::jsonb
              AND pos.final_seq BETWEEN 0 AND 10000 AND seq.received=pos.final_seq
              AND seq.highest=pos.final_seq
              AND CASE WHEN jsonb_typeof(r.coordinates->'snapshots')='array'
                       THEN jsonb_array_length(r.coordinates->'snapshots') END=p.revision
              AND r.coordinates->'snapshots'->-1->>'snapshotId'=p.id::text
              AND r.coordinates->'snapshots'->-1->>'revision'=p.revision::text
             THEN CASE WHEN p.publication_manifest->>'completeness'='partial' THEN 'partial' ELSE 'complete' END
             ELSE 'unverified' END completeness
 FROM owner_truth.live_recovery_snapshots p JOIN owner_truth.live_recovery_sessions r ON r.session_id=p.session_id
 CROSS JOIN LATERAL (
   SELECT CASE WHEN jsonb_typeof(r.coordinates->'finalSequence')='number'
                     AND r.coordinates->>'finalSequence' ~ '^(0|[1-9][0-9]{0,4})$'
               THEN (r.coordinates->>'finalSequence')::int END final_seq
 ) pos
 CROSS JOIN LATERAL (
   SELECT count(n) received, coalesce(max(n),0) highest, count(*)-count(n) invalid
   FROM (SELECT CASE WHEN k ~ '^[1-9][0-9]{0,4}$' THEN k::int END n
         FROM jsonb_object_keys(CASE WHEN jsonb_typeof(r.coordinates->'messages')='object'
                                     THEN r.coordinates->'messages' ELSE '{}'::jsonb END) k) keys
 ) seq;
CREATE OR REPLACE VIEW dj_admin_contract.source_results_v1 WITH(security_barrier=true) AS
 SELECT s.*,
 (SELECT jsonb_agg(jsonb_build_object('id',e.id,'status',e.status,'failure_code',e.failure_code,'created_at',e.created_at,'completed_at',e.completed_at) ORDER BY e.created_at,e.id)
  FROM owner_truth.extraction_results e WHERE e.source_id=s.id::uuid AND e.vault_id=s.vault_id) extractions,
 (SELECT jsonb_agg(jsonb_build_object('id',c.id,'decision',c.decision_status,'version',c.row_version,'updated_at',c.updated_at))
  FROM owner_truth.memory_candidates c WHERE c.source_id=s.id::uuid AND c.vault_id=s.vault_id) candidates,
 (SELECT jsonb_agg(jsonb_build_object('id',m.id,'status',m.status,'version',m.row_version,'current_version',v.version_number,'updated_at',m.updated_at))
  FROM owner_truth.memories m LEFT JOIN owner_truth.memory_versions v ON v.memory_id=m.id AND v.vault_id=m.vault_id AND v.is_current
  WHERE m.source_id=s.id::uuid AND m.vault_id=s.vault_id) memories,
 (SELECT count(*) FROM owner_truth.answer_citations a WHERE a.source_id=s.id::uuid AND a.vault_id=s.vault_id) citation_count,
 (SELECT jsonb_agg(jsonb_build_object('id',t.id,'state',t.state,'version',t.current_version))
  FROM owner_truth.live_memory_topics t JOIN owner_truth.live_memory_topic_revisions r ON t.id=r.topic_id AND t.current_version=r.version
  WHERE r.source_id=s.id::uuid AND t.vault_id=s.vault_id) topics,
 CASE WHEN p.id IS NOT NULL THEN jsonb_build_object('id',p.id,'revision',p.revision,'state',p.state,
      'failure_code',p.failure_code,'completeness',p.completeness,'created_at',p.created_at) END publication
 FROM dj_admin_contract.sources_v1 s
 LEFT JOIN (
   SELECT DISTINCT ON (source_id,vault_id,account_id) *
   FROM dj_admin_contract.live_publications_v1 WHERE source_id IS NOT NULL
   ORDER BY source_id,vault_id,account_id,revision DESC,id
 ) p ON p.source_id=s.id::uuid AND p.vault_id=s.vault_id AND p.account_id=s.account_id;
CREATE OR REPLACE VIEW dj_admin_contract.sessions_v1 WITH(security_barrier=true) AS
 WITH source_rows AS MATERIALIZED (SELECT * FROM dj_admin_contract.source_results_v1 WHERE created_at>=now()-interval '90 days'),
 session_sources AS (
   SELECT session_id,vault_id,account_id,jsonb_agg(to_jsonb(r) ORDER BY r.created_at,r.id) AS items
   FROM source_rows r WHERE session_id IS NOT NULL GROUP BY session_id,vault_id,account_id
 ), scoped AS MATERIALIZED (
   -- Bind each source group once, before the thread join can skew the row estimate.
   SELECT i.id,i.owner_subject_id,i.vault_id,i.current_thread_id,i.state,i.created_at,i.updated_at,
          i.continuous_client_sequence,i.close_requested_client_sequence,i.product_session_id,src.items
   FROM owner_truth.interview_sessions i LEFT JOIN session_sources src
     ON src.session_id=i.id::text AND src.vault_id=i.vault_id AND src.account_id=md5('dj-admin-v1:'||i.owner_subject_id)
 )
 SELECT 'session:'||s.id id,md5('dj-admin-v1:'||s.owner_subject_id) account_id,s.vault_id,
 CASE WHEN t.entry_mode='live' THEN 'live' WHEN t.entry_mode IN ('naturalInput','recommendation','resume') THEN 'text' ELSE 'unknown' END entry,
 s.state,s.created_at,s.updated_at,s.continuous_client_sequence saved_watermark,
 s.close_requested_client_sequence requested_watermark,
 (SELECT count(*) FROM owner_truth.conversation_messages m WHERE m.session_id=s.id AND m.vault_id=s.vault_id) body_count,
 (SELECT count(*) FROM owner_truth.conversation_messages m WHERE m.session_id=s.id AND m.vault_id=s.vault_id AND m.author='owner') user_turns,
 COALESCE(s.items,'[]'::jsonb) sources,
 COALESCE((SELECT jsonb_agg(jsonb_build_object('id',r.id,'state',r.state,'failure_code',r.failure_code,'updated_at',r.updated_at,'request_count',r.provider_request_count))
  FROM owner_truth.live_memory_runs r WHERE r.vault_id=s.vault_id AND r.product_session_id=COALESCE(s.product_session_id,s.id::text)),'[]'::jsonb) runs,
 (SELECT jsonb_build_object('id',p.id,'revision',p.revision,'state',p.state,'completeness',p.completeness)
  FROM dj_admin_contract.live_publications_v1 p WHERE p.session_id=s.id AND p.vault_id=s.vault_id
    AND p.account_id=md5('dj-admin-v1:'||s.owner_subject_id) ORDER BY p.revision DESC LIMIT 1) session_publication
 FROM scoped s JOIN owner_truth.conversation_threads t ON t.id=s.current_thread_id AND t.vault_id=s.vault_id
 UNION ALL
 SELECT 'source:'||r.id,r.account_id,r.vault_id,r.entry,r.state,r.created_at,r.updated_at,
 NULL::bigint,NULL::bigint,NULL::bigint,NULL::bigint,jsonb_build_array(to_jsonb(r)),'[]'::jsonb,NULL::jsonb
 FROM source_rows r
 WHERE NOT EXISTS(SELECT 1 FROM owner_truth.interview_sessions s WHERE s.id::text=r.session_id
                  AND s.vault_id=r.vault_id AND md5('dj-admin-v1:'||s.owner_subject_id)=r.account_id);
CREATE OR REPLACE VIEW dj_admin_contract.source_content_v1 WITH(security_barrier=true) AS
 SELECT s.id::text id,md5('dj-admin-v1:'||s.owner_subject_id) account_id,s.vault_id,s.state,
 CASE WHEN s.state='active' THEN s.content_payload ELSE NULL END content
 FROM owner_truth.sources s;
-- Rolling 24h, independent of the 90-day organization snapshot. No body,
-- provider payload, transcript, attempt, answer or session identifier.
CREATE OR REPLACE VIEW dj_admin_contract.echo_observations_v1 WITH(security_barrier=true) AS
 SELECT md5('dj-admin-v1:'||t.owner_subject_id) account_id,t.vault_id,
        t.expires_at - interval '24 hours' AS created_at,t.body->>'channel' AS entry,
        CASE WHEN t.body->>'channel'='live' THEN 'audio' ELSE 'text' END AS kind,
        CASE WHEN t.body->>'channel'='text' AND t.body->>'launchKind' IN ('cold','postSave','reentry')
             THEN t.body->>'launchKind' END AS launch_kind,
        CASE WHEN t.state='superseded' THEN 'cancelled'
             WHEN t.state='failed' THEN CASE WHEN t.body->>'failureKind'='timeout' THEN 'timeout' ELSE 'failed' END
             WHEN t.body->>'delivery' IN ('completed','displayed') THEN t.body->>'delivery'
             WHEN t.body->>'endReason' IN ('stopped','interrupted','timeout','failed','unknown') THEN t.body->>'endReason'
             WHEN t.body->>'delivery'='notStarted' THEN 'not_started'
             WHEN t.body->>'delivery'='interrupted' THEN 'interrupted'
             ELSE 'unknown' END AS outcome,
        t.state='answered' AS generated,
        coalesce(t.body->>'playbackStarted'='true' OR t.body->>'delivery' IN ('started','completed'),false) AS started,
        CASE WHEN (t.body->>'delivery'='displayed' OR t.body->>'playbackStarted'='true')
                   AND t.body->>'firstOutputMs' ~ '^[0-9]{1,6}$'
             THEN (t.body->>'firstOutputMs')::integer END AS latency_ms,
        CASE WHEN t.body->>'channel'='live' AND t.body->>'playbackStarted'='true'
                   AND t.body->>'firstOutputMs' ~ '^[0-9]{1,6}$'
                   AND t.body->>'speechEndToPlaybackMs' ~ '^[0-9]{1,6}$'
             THEN CASE WHEN (t.body->>'speechEndToPlaybackMs')::integer
                            BETWEEN (t.body->>'firstOutputMs')::integer AND 600000
                       THEN (t.body->>'speechEndToPlaybackMs')::integer END END AS speech_end_ms
 FROM owner_truth.echo_answer_turns t JOIN owner_truth.vaults v
   ON v.vault_id=t.vault_id AND v.owner_subject_id=t.owner_subject_id AND v.authority_epoch=t.authority_epoch
 WHERE v.status='active' AND t.expires_at>now() AND t.persona_scope='personal'
   AND t.body->>'channel' IN ('text','live') AND t.state IN ('answered','failed','superseded','processing')
 UNION ALL
 SELECT md5('dj-admin-v1:'||v.owner_subject_id),v.vault_id,e.occurred_at,'live','microphone',
        e.payload->>'feature',e.payload->>'reason',false,false,
        CASE WHEN e.payload->>'reason'='listening' AND e.payload->>'latencyMs' ~ '^[0-9]{1,6}$'
             THEN (e.payload->>'latencyMs')::integer END, NULL::integer
 FROM public.evidence_events e JOIN owner_truth.vaults v
   ON v.vault_id=v.owner_subject_id AND v.status='active'
   AND encode(sha256(convert_to('echo-mic-v1:'||v.authority_epoch||':'||v.owner_subject_id,'UTF8')),'hex')=e.payload->>'principalHash'
 WHERE e.event_type='operation' AND e.payload->>'operation'='echoMicrophone'
   AND e.occurred_at>=now()-interval '24 hours' AND e.expires_at>now()
   AND e.payload->>'feature' IN ('cold','postSave','reentry')
   AND e.payload->>'reason' IN ('listening','failed','timeout','cancelled');
REVOKE ALL ON ALL TABLES IN SCHEMA dj_admin_contract FROM PUBLIC;
COMMIT;
