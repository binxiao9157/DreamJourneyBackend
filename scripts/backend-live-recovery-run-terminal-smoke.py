"""Local-only real HTTP + disposable PostgreSQL protocol integration probe."""
import sys, json, importlib.util, uuid, os
from urllib.parse import urlparse
from pathlib import Path
from dataclasses import replace
from datetime import datetime,timedelta,timezone
from concurrent.futures import ThreadPoolExecutor
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import psycopg, httpx
import app.main as main
from app.core.config import Settings
from app.db.migrator import PostgresMigrator,default_migrations_dir
from app.services.postgres_store import PostgresStore
from app.domain.owner_truth.source_commands import OwnerTruthCommandContext
spec=importlib.util.spec_from_file_location('helper', ROOT/'scripts/backend-owner-truth-live-candidate-formal-postgres-smoke.py')
h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)
DB='dj_live_recovery_'+uuid.uuid4().hex[:10]
ADMIN=os.environ['LOCAL_LIVE_TEST_ADMIN_DSN']
parsed=urlparse(ADMIN)
assert parsed.hostname in {'127.0.0.1','localhost'}, 'local disposable PostgreSQL only'
DSN=parsed._replace(path='/'+DB).geturl()
OUTPUT=Path(os.environ['LOCAL_LIVE_TEST_OUTPUT'])
OUTPUT.mkdir(parents=True,exist_ok=True)
with psycopg.connect(ADMIN,autocommit=True) as c:
    c.execute(psycopg.sql.SQL("CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8'").format(psycopg.sql.Identifier(DB)))
PostgresMigrator(dsn=DSN,migrations_dir=default_migrations_dir(),build_id='local-live-recovery').apply()
# Fixture predates the occupied-seat guard in migration 0131.
with psycopg.connect(DSN) as c:
    c.execute("INSERT INTO registration_records(kind,id,payload) VALUES ('seats',%s,%s)",
              (main.stable_user_id('13900000432'), json.dumps({"status":"occupied","source":"local-live-smoke"})))
store=PostgresStore(dsn=DSN,pool_min_size=1,pool_max_size=1);store.open_pool(wait=True)
main.store=store
main.settings=replace(main.settings,owner_truth_live_recovery_enabled=True,owner_truth_live_long_memory_pipeline_enabled=True)
main.BACKEND_API_TOKEN='';main.AUTH_LEGACY_PHONE_LOGIN_ENABLED=True
main.AUTH_ROUTE_MODE='enforce';main.AUTH_OWNERSHIP_MODE='enforce';main.OWNER_TRUTH_CANDIDATE_REVIEW_QA_ENABLED=True
# Use the ordinary API startup/shutdown; do not bypass lifespan.
import socket, threading, time, uvicorn
listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(128);port=listener.getsockname()[1]
server=uvicorn.Server(uvicorn.Config(main.app,host='127.0.0.1',port=port,lifespan='on',log_level='error'))
thread=threading.Thread(target=lambda:server.run(sockets=[listener]),daemon=True);thread.start()
limit=time.monotonic()+15
while not server.started and thread.is_alive() and time.monotonic()<limit:time.sleep(.01)
assert server.started,'default API startup did not complete'

client=httpx.Client(base_url=f'http://127.0.0.1:{port}',timeout=20)
results={}
from tests.test_owner_truth_live_long_memory_pipeline import _typed_memory
from app.domain.owner_truth.live_topics import digest
from app.async_effects.owner_truth_candidate_extraction_worker import OwnerTruthCandidateExtractionWorkerRuntime
from app.domain.owner_truth.source_commands import OwnerTruthCommandAuthorizationCapture
active={};model_requests=[]
settings=replace(main.settings,store_backend='postgres',database_url=DSN,deepseek_api_key='local-controlled',
    async_effect_v1_enabled=True,async_effect_worker_enabled=True,owner_truth_candidate_extraction_worker_enabled=True,
    owner_truth_live_memory_organization_enabled=True)
def model(request):
    data=json.loads(request.content)
    try:body=json.loads(data['messages'][1]['content'])
    except ValueError:return active['handler'](request)
    model_requests.append(list(body) if isinstance(body,dict) else [])
    if 'relationScreen' in body:
        value=dict(schemaVersion='live-relation-screen-v1',inputHash=body['inputHash'],targets=[
            dict(topicId=t['topicId'],version=t['version'],proposalHash=t['proposalHash'],verdict='uncertain')
            for t in body['relationScreen']['targets']])
    elif 'material' in body:
        material=body['material'];target=next((t for t in material['targets'] if t['topicId']==active.get('target')),None)
        if 'proposal' in body:
            if target and target['state'] in ('accepted','rejected'):
                assert body['proposal']['summary']==material['theme']['summary']
                assert body['proposal']['title']==material['theme']['title']
            value=dict(schemaVersion='owner-truth-live-theme-relation-support-v1',inputHash=body['inputHash'],proposalHash=body['proposalHash'],
                verdict='supported',sameSubjectEvent=body['proposal']['relation'] not in ('none','uncertain'),compatibleTime=True,correctionsResolved=body['proposal']['relation']=='correction',summarySupported=True,correctionIntentSupported=not active.get('deny_intent',False))
        elif active.get('relation')=='uncertain':
            value=dict(schemaVersion='owner-truth-live-theme-relation-v1',inputHash=body['inputHash'],relation='uncertain',targetTopicId=None)
        elif target is None:
            value=dict(schemaVersion='owner-truth-live-theme-relation-v1',inputHash=body['inputHash'],relation='none',targetTopicId=None)
        else:
            relation=active['relation'];new=material['atoms'];old=target['atoms']
            correction=next((a for a in old if '两年' in a['content'].get('claim','')),old[0])
            claims=[(a['content'].get('claim') or a['content'].get('summary')) for a in new]
            if target['state']=='pending':claims=[(a['content'].get('claim') or a['content'].get('summary')) for a in old if relation!='correction' or a['atomId']!=correction['atomId']]+claims
            value=dict(schemaVersion='owner-truth-live-theme-relation-v1',inputHash=body['inputHash'],relation=relation,
                targetTopicId=target['topicId'],targetVersion=target['version'],targetHash=target['proposalHash'],
                duplicateAtomIds=[a['atomId'] for a in new] if relation=='duplicate' else [],
                replaces={new[0]['atomId']:correction['atomId']} if relation=='correction' else {},title='杭州求学',summary='；'.join(claims))
            if target['state'] in ('accepted','rejected'):
                value.update(title=material['theme']['title'],summary=material['theme']['summary']+'【模型错误混入旧事实】')
            if relation=='correction' and not active.get('omit_intent',False):
                value['correctionEvidence']={new[0]['atomId']:dict(evidenceId=new[0]['evidence'][0]['evidenceId'],quote=new[0]['evidence'][0]['text'])}
    elif 'atoms' in body:
        if 'proposal' in body:
            value=dict(schemaVersion='owner-truth-live-theme-support-v1',inputHash=body['inputHash'],proposalHash=body['proposalHash'],
                themes=[dict(key=t['key'],atomIds=t['atomIds'],evidenceIds=t['evidenceIds'],verdict='supported',sameSubjectEvent=True,
                    compatibleTime=True,correctionsResolved=True) for t in body['proposal']['themes']])
        else:
            atoms=body['atoms'];value=dict(schemaVersion='owner-truth-live-theme-v1',inputHash=body['inputHash'],omittedAtomIds=[],
                themes=[dict(key='scene',title='合成主题',summary='；'.join((a['content'].get('claim') or a['content'].get('summary')) for a in atoms),
                    atomIds=[a['atomId'] for a in atoms],evidenceIds=sorted({e for a in atoms for e in a['evidenceIds']}),
                    dimensions=sorted({d for a in atoms for d in a['dimensions']}))])
            if active.get('split_topics'):
                value['themes']=[dict(key=f'scene-{i}',title=f'合成主题{i}',summary=a['content']['claim'],
                    atomIds=[a['atomId']],evidenceIds=a['evidenceIds'],dimensions=a['dimensions']) for i,a in enumerate(atoms)]
    else:return active['handler'](request)
    return httpx.Response(200,request=request,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(value,ensure_ascii=False)}}]})
model_server,model_thread=h.start_controlled_model_http(model)
worker=None
try:
    owner,headers,auth=h.FORMAL.login(client,phone='13900000432');headers['X-DreamJourney-QA-Owner-Truth']='1';vault='local-relations'
    with psycopg.connect(DSN) as c:c.execute('INSERT INTO owner_truth.vaults(vault_id,owner_subject_id) VALUES(%s,%s)',(vault,owner))
    # Same personal request over two HTTP connections, with the model deliberately stalled.
    from unittest.mock import patch
    with psycopg.connect(DSN) as c:
        c.execute('INSERT INTO owner_truth.vaults(vault_id,owner_subject_id) VALUES(%s,%s) ON CONFLICT DO NOTHING',(owner,owner))
    with psycopg.connect(DSN,autocommit=True) as c:
        c.execute((ROOT/'deploy/admin-observer-v1.sql').read_text(encoding='utf-8'))
    launch = dict(userId=owner, attemptId=str(uuid.uuid4()), launchKind='cold', outcome='listening', elapsedMs=100)
    for _ in range(2):
        ack = client.post('/echo/voice-launch-receipt', headers=headers, json=launch)
        assert ack.status_code == 200 and ack.json() == {'received': True}, ack.status_code
    entered,release=threading.Event(),threading.Event()
    def answer(**kwargs):
        assert store._current_uow.get() is None, 'provider held a database connection'
        assert store.uow_metrics()['pool']['poolAvailable'] == 1
        if kwargs['query'].endswith('只聊住宿'):
            return '只讨论住宿。'
        entered.set()
        assert release.wait(8)
        return '已显示的回答。'
    scope=dict(userId=owner,productSessionId='personal-live',clientTurnId='first')
    question=dict(scope,query='聊聊书法吧',deliveryChannel='text')
    def probe():
        waits, samples = [], []
        checkout = store._pool.getconn
        def timed_checkout(**kwargs):
            start = time.perf_counter()
            conn = checkout(**kwargs)
            waits.append((time.perf_counter() - start)*1000)
            return conn
        with patch.object(store._pool, 'getconn', side_effect=timed_checkout):
            for _ in range(20):
                start = time.perf_counter()
                response = client.get('/config/runtime', headers=headers)
                assert response.status_code == 200, response.status_code
                samples.append((time.perf_counter()-start)*1000)
        assert len(waits) >= len(samples)
        def p95(values):
            return round(sorted(values)[int((len(values)-1)*.95)], 3)
        return dict(checkoutP95ms=p95(waits), configP95ms=p95(samples), requests=len(samples), errors=0)
    baseline = probe()
    with patch.object(main.DeepSeekEchoAnswerProxy,'request_answer',side_effect=answer) as proxy, ThreadPoolExecutor() as pool:
        first=pool.submit(client.post,'/echo/answers',headers={**headers,'X-Echo-Launch-Kind':'postSave'},json=question)
        try:
            assert entered.wait(4), first.result().text if first.done() else 'model never called'
            start = time.perf_counter()
            stalled = probe()
            for route,payload in [('/echo/answers',question),('/echo/answers/status',scope)]:
                check=client.post(route,headers=headers,json=payload)
                assert check.status_code==202 and check.json()['status']=='processing',check.text
            time.sleep(max(0, 2.5 - (time.perf_counter() - start)))
            results['slow-provider'] = dict(control=baseline, delayed=stalled,
                waitSeconds=round(time.perf_counter()-start, 3), poolSize=1)
        finally:
            release.set()
        response=first.result()
        assert response.status_code==200,response.text
        aid=response.json()['answer']['answerId']
        from app.services.owner_truth_echo_conversation_context import PostgresOwnerTruthEchoConversationContextRepository
        def injected_failure(repo, **kwargs):
            repo._connection.execute("SELECT 1/0")
        with patch.object(PostgresOwnerTruthEchoConversationContextRepository, 'append_exchange', injected_failure):
            ack=client.post('/echo/answers/delivery',headers=headers,json=dict(scope,answerId=aid,channel='text',state='displayed'))
            assert ack.json()['conversationContext']['source']=='serverUnavailable', ack.text
            assert client.post('/echo/answers/status', headers=headers, json=scope).json()['delivery']=='displayed'
        for _ in range(2):
            ack=client.post('/echo/answers/delivery',headers=headers,json=dict(scope,answerId=aid,channel='text',state='displayed'))
            assert ack.status_code==200 and ack.json()['conversationContext']['revision']==1,ack.text
        replay=client.post('/echo/answers',headers=headers,json=question)
        assert replay.json()['answer']['answerId']==aid and not replay.json()['shouldPlay'] and proxy.call_count==1
        live = dict(scope, clientTurnId='second')
        spoken = client.post('/echo/answers', headers=headers,
                             json=dict(live, query='接着说书法吧', deliveryChannel='live')).json()
        assert spoken['shouldPlay'] and proxy.call_count == 2
        receipt = dict(live, answerId=spoken['answer']['answerId'], channel='live', playbackAttemptId='try-one')
        for state, segments, revision in [('started', [], 1), ('completed', [0], 2), ('completed', [0], 2)]:
            ack = client.post('/echo/answers/delivery',
                              headers={**headers, 'X-Echo-First-Output-Ms':'123' if state == 'started' else '885',
                                       'X-Echo-Speech-End-To-Playback-Ms':'523' if state == 'started' else '980'},
                              json=dict(receipt, state=state, playedSegments=segments))
            assert ack.status_code == 200 and ack.json()['conversationContext']['revision'] == revision, ack.text
        with psycopg.connect(DSN) as c:
            observations = c.execute("""SELECT kind,outcome,latency_ms,launch_kind,speech_end_ms FROM dj_admin_contract.echo_observations_v1
                                        WHERE vault_id=%s ORDER BY kind""",(owner,)).fetchall()
            assert observations == [('audio','completed',123,None,523),('microphone','listening',100,'cold',None),
                                    ('text','displayed',None,'postSave',None)], observations
        assert not client.post('/echo/answers/status', headers=headers, json=live).json()['shouldPlay']
        entered.clear()
        release.clear()
        cancelled = dict(scope, clientTurnId='cancelled')
        pending = pool.submit(client.post, '/echo/answers', headers=headers,
                              json=dict(cancelled, query='聊聊旅行', deliveryChannel='text'))
        try:
            assert entered.wait(4)
            for _ in range(2):
                ack = client.post('/echo/answers/delivery', headers=headers,
                                  json=dict(cancelled, channel='text', state='cancelled'))
                assert ack.json() == {'state':'cancelled'}, ack.text
        finally:
            release.set()
        assert pending.result().status_code == 409
        status = client.post('/echo/answers/status', headers=headers, json=cancelled).json()
        assert status['status'] == 'superseded' and 'answer' not in status
        results['slow-provider']['cancelledBeforeCommit'] = True

        for action in ('replaced', 'revoked'):
            entered.clear()
            release.clear()
            old = dict(scope, productSessionId=action, clientTurnId='old')
            pending = pool.submit(client.post, '/echo/answers', headers=headers,
                                  json=dict(old, query='聊聊旅行', deliveryChannel='text'))
            try:
                assert entered.wait(4)
                if action == 'replaced':
                    replacement = client.post('/echo/answers', headers=headers, json=dict(
                        old, clientTurnId='new', replacesTurnId='old', query='只聊住宿', deliveryChannel='text'))
                    assert replacement.status_code == 200, replacement.text
                    assert replacement.json()['answer']['text'] == '只讨论住宿。'
                else:
                    with psycopg.connect(DSN) as c:
                        c.execute("SET LOCAL lock_timeout='1s'")
                        assert c.execute("""UPDATE owner_truth.vaults SET authority_epoch=authority_epoch+1
                                            WHERE vault_id=%s AND owner_subject_id=%s""", (owner,owner)).rowcount == 1
            finally:
                release.set()
            assert pending.result().status_code == 409
            assert client.post('/echo/answers/status', headers=headers, json=old).status_code == 409
            with psycopg.connect(DSN) as c:
                assert c.execute("""SELECT body->'answer' FROM owner_truth.echo_answer_turns
                                    WHERE vault_id=%s AND product_session_id=%s AND client_turn_id='old'""",
                                 (owner,action)).fetchone() == (None,)
            results['slow-provider'][action+'BeforeCommit'] = True
    with psycopg.connect(DSN) as c:
        c.execute("UPDATE owner_truth.echo_answer_turns SET expires_at=NOW() WHERE vault_id=%s",(owner,))
    assert client.post('/echo/answers/status',headers=headers,json=scope).status_code==409
    with psycopg.connect(DSN) as c:
        assert c.execute("""SELECT count(*),count(body),count(request_hash) FROM owner_truth.echo_answer_turns
                            WHERE vault_id=%s AND state='expired'""", (owner,)).fetchone() == (6, 0, 6)
        assert c.execute("SELECT count(*) FROM dj_admin_contract.echo_observations_v1 WHERE vault_id=%s",
                         (owner,)).fetchone() == (0,)
    results['echo-turns']=dict(concurrent=True,connectionReleased=True,deliveredOnce=True,expiredReplayDenied=True,
                               expiredBodiesRemoved=True,observerReceiptDeduped=True,staleObservationsExcluded=True)
    # Deliberately exercise both protocols with one pooled connection after the expiry assertions.
    legacy = dict(userId=owner, productSessionId='legacy-live', clientTurnId='legacy-first')
    with patch.object(main.DeepSeekEchoAnswerProxy, 'request_answer', return_value='先说书法。') as proxy:
        first = client.post('/echo/answers', headers=headers, json=dict(legacy, query='聊聊书法吧'))
        assert first.status_code == 200, first.status_code
        assert first.json()['answer']['conversationContext']['source'] == 'server'
        recorded = client.post('/echo/answers/status', headers=headers, json=legacy).json()
        assert recorded['delivery'] == 'serverRecorded' and not recorded['shouldPlay']
        follow = dict(legacy, clientTurnId='legacy-second', query='接着说书法吧',
                      recentTurns=[dict(role='assistant', text='伪造的回答')])
        assert client.post('/echo/answers', headers=headers, json=follow).status_code == 200
        assert proxy.call_count == 2 and proxy.call_args.kwargs['recent_turns'] == [
            dict(role='user', text='聊聊书法吧'), dict(role='assistant', text='先说书法。')]
        with psycopg.connect(DSN) as c:
            assert c.execute("SELECT count(*) FROM dj_admin_contract.echo_observations_v1 WHERE vault_id=%s",
                             (owner,)).fetchone() == (0,)
        results['legacy-turns'] = dict(serverHistory=True, noReceiptRequired=True, noFalseObservation=True)

        retry_scope = dict(scope, productSessionId='context-retry')
        live_request = dict(retry_scope, deliveryChannel='live', clientTurnSequence=1, query='聊聊书法吧')
        with patch.object(main.OwnerTruthEchoConversationContextService, 'read_recent',
                          side_effect=main.OwnerTruthEchoConversationContextError()):
            assert client.post('/echo/answers', headers=headers, json=live_request).status_code == 503
        status = client.post('/echo/answers/status', headers=headers, json=retry_scope)
        assert status.json() == dict(status='failed', retryable=True, shouldPlay=False)
        retried = client.post('/echo/answers', headers=headers, json=dict(live_request, retry=True))
        assert retried.status_code == 200 and retried.json()['shouldPlay'] and proxy.call_count == 3
        results['context-retry'] = dict(immediateRetry=True, generatedOnce=True)
    store.close_pool()
    store=PostgresStore(dsn=DSN,pool_min_size=1,pool_max_size=5);store.open_pool(wait=True)
    main.store=store
    capture=OwnerTruthCommandAuthorizationCapture(feature='ownerTruthCandidateReview',policy_version='local-test',policy_revision=1,
        emergency_revision=0,account_generation_hash='a'*64,decision_id_hash='b'*64,audience='authenticated',cohort='internal',client_build=1,
        expires_at=(datetime.now(timezone.utc)+timedelta(minutes=20)).isoformat())
    context=OwnerTruthCommandContext(vault_id=vault,owner_subject_id=owner,actor_subject_id=owner,authorization_capture=capture)
    settings=replace(settings,deepseek_base_url=f'http://127.0.0.1:{model_server.server_port}/chat/completions')
    worker=OwnerTruthCandidateExtractionWorkerRuntime(settings=settings,store=store,worker_id='cross-scene-local')
    def scene(name,text,target=None,relation='none',expected='published',question_only=False, missing_seq=None, unknown_end=False):
        sid,tid=str(uuid.uuid4()),str(uuid.uuid4());base=f'/v2/vaults/{vault}/interview-sessions'
        active.clear();active.update(target=target,relation=relation,omit_intent=name=='ambiguous-omit_intent',deny_intent=name=='ambiguous-deny_intent')
        active['split_topics']=name=='review-pair'
        texts=text if isinstance(text,list) else [text]
        turns=[t for i,value in enumerate(texts) for t in (dict(index=2*i+1,role='user',text=value),dict(index=2*i+2,role='assistant',text='我听到了。'))]
        claims = ['我于2019年毕业于乙大学。'] if name == 'evidence-conflict' else texts
        active['handler']=h.controlled_extractor(settings,turns=turns,memories=[] if question_only else [_typed_memory(value,[2*i+1]) for i,value in enumerate(claims)],store=store,expose_handler=True)[0]
        r=client.post(base,headers=headers,json=dict(commandId=name,threadId=tid,sessionId=sid,entryMode='live',productSessionId=name,recoveryProtocol='live-recovery-v1'));assert r.status_code==201,r.text
        receipt=r.json()['receipt']
        status = client.get(base+'/'+sid+'/live-delivery-status', headers=headers, params={'productSessionId':name})
        assert status.status_code == 200, status.text
        for field in ('protocol', 'sessionId', 'generation', 'version'):
            assert status.json()['recovery'][field] == r.json()['recovery'][field], field
        for turn in turns:
            if turn['index']==missing_seq:continue
            r=client.post(base+'/'+sid+'/messages',headers=headers,json=dict(commandId=name+str(turn['index']),threadId=tid,messageId=str(uuid.uuid4()),
                expectedThreadVersion=receipt['threadVersion'],expectedSessionVersion=receipt['sessionVersion'],text=turn['text'],
                role='owner' if turn['role']=='user' else 'assistant',captureMode='live',clientSequenceNumber=turn['index'],capturedAt=(datetime(2026,10,2,tzinfo=timezone.utc)+timedelta(seconds=(turn['index']-1)*15)).isoformat()))
            assert r.status_code==201,r.text;receipt=r.json()['receipt']
        with store.request_unit_of_work(correlation_id=name,command_id=name):store.owner_truth_live_recovery_repository().authorize_publication(session_id=sid,context=context,authority_epoch=receipt['authorityEpoch'])
        r=client.post(base+'/'+sid+'/recovery',headers=headers,json=dict(protocol='live-recovery-v1',generation=1,action='close',finalSequence=None if unknown_end else len(turns)));assert r.status_code==200,r.text
        if missing_seq or unknown_end:
            with store.request_unit_of_work(correlation_id=name+'-freeze',command_id=name+'-freeze'):
                store.owner_truth_live_recovery_repository().scan(now=datetime.now(timezone.utc)+timedelta(seconds=61))
        for i in range(80):
            result=worker.run_once()
            with psycopg.connect(DSN) as c:row=c.execute('SELECT state,publication_manifest,source_id FROM owner_truth.live_recovery_snapshots WHERE session_id=%s ORDER BY revision DESC LIMIT 1',(sid,)).fetchone()
            if row and row[0] in ('published','noChange','failed'):break
            time.sleep(.05)
        assert row and row[0]==expected,(row,result)
        status=client.post(base+'/'+sid+'/recovery', headers=headers,
                           json=dict(protocol='live-recovery-v1',generation=1,action='status'))
        assert status.status_code==200,status.text
        observed=status.json()
        coverage='partial' if observed['missingRanges'] else 'unverified' if unknown_end else 'complete'
        assert observed['publication']['completeness']==coverage,observed['publication']
        with psycopg.connect(DSN) as c:
            run=c.execute('SELECT state FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(name,)).fetchone()
            assert run and run[0]=='published',('published snapshot must settle run',name,row[0],run)
        cards=client.get(f'/v2/vaults/{vault}/live-memory-themes',headers=headers);assert cards.status_code==200,cards.text
        return cards.json()['themes'],row
    def confirm(card,action='accept'):
        path=f"/v2/vaults/{vault}/live-memory-themes/{card['topicId']}"
        value=dict(commandId=str(uuid.uuid4()),version=card['version'],proposalHash=card['proposalHash'],action=action)
        r=client.post(path+'/preview',headers=headers,json=value);assert r.status_code==200,r.text
        proposal=r.json()['groupProposal'];value.update(expectedMemoryRevision=proposal['baseMemoryRevision'],expectedGroupProposalId=proposal['groupProposalId'],expectedGroupProposalHash=proposal['groupProposalHash'])
        r=client.post(path+'/confirm',headers=headers,json=value);assert r.status_code==201,r.text
        return r.json()
    cards,row=scene('historical-base','我在杭州读了两年书。');old=cards[0]
    confirm(old)
    with psycopg.connect(DSN) as c:
        historical=c.execute("SELECT id,payload,is_current FROM owner_truth.memory_versions ORDER BY id").fetchall()
    gates=[]
    scenarios=[('short-A',['我今年开始学陶艺。']),
        ('logical10',[f'2026年我在青岛参加同一次陶艺课程，第{i+1}节学习第{i+1}种花纹。' for i in range(20)]),
        ('short-B',['我每周三在社区教书法。'])]
    for name,texts in scenarios:
        if name=='logical10':assert gates[-1]=='short-A'
        cards,row=scene(name,texts,old['topicId'],'uncertain')
        source=str(row[2]);fresh=[t for t in cards if t['sourceId']==source]
        assert fresh and row[1]['deferredRelations'],(name,row)
        details=[m for t in fresh for m in t['memberDetails'].values()]
        assert {m['statement'] for m in details}==set(texts),(name,details)
        assert len(details)==len(texts) and not row[1]['omittedAtomIds']
        assert all(t.get('linkedTopicId') is None for t in fresh)
        assert all(m['sourceId']==source for t in fresh for m in t['members'].values())
        with psycopg.connect(DSN) as c:
            now=c.execute("SELECT id,payload,is_current FROM owner_truth.memory_versions WHERE id=ANY(%s::uuid[]) ORDER BY id",([r[0] for r in historical],)).fetchall()
            assert now==historical,'historical memory changed without confirmation'
            count=c.execute('SELECT count(*) FROM owner_truth.conversation_messages WHERE session_id=(SELECT session_id FROM owner_truth.live_recovery_snapshots WHERE source_id=%s)',(source,)).fetchone()[0]
            assert count==len(texts)*2
        confirmed=[confirm(t) for t in fresh]
        version_ids=[m['memoryVersionId'] for result in confirmed for m in result['members']]
        store.close_pool()
        store=PostgresStore(dsn=DSN,pool_min_size=1,pool_max_size=5);store.open_pool(wait=True)
        main.store=store
        worker=OwnerTruthCandidateExtractionWorkerRuntime(settings=settings,store=store,worker_id='cross-scene-rebuilt')
        with psycopg.connect(DSN) as c:
            formal=c.execute('SELECT payload FROM owner_truth.memory_versions WHERE id=ANY(%s::uuid[]) AND is_current',(version_ids,)).fetchall()
            assert {r[0]['content']['claim'] for r in formal}==set(texts)
        for result in confirmed:
            for member in result['members']:
                reply=client.get(f"/v2/vaults/{vault}/memories/{member['memoryId']}",headers=headers)
                assert reply.status_code==200,reply.text
        # A settled snapshot must not republish on the next ordinary Worker poll.
        before={t['topicId'] for t in fresh}
        with psycopg.connect(DSN) as c:
            requests_before=c.execute('SELECT provider_request_count FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(name,)).fetchone()[0]
        for _ in range(3):worker.run_once()
        with psycopg.connect(DSN) as c:
            settled=c.execute('SELECT state,provider_request_count FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(name,)).fetchone()
            assert settled==('published',requests_before),('settled poll changed state/budget',settled,requests_before)
        with psycopg.connect(DSN) as c:
            assert c.execute('SELECT count(*) FROM owner_truth.live_memory_topic_revisions WHERE source_id=%s',(source,)).fetchone()[0]==len(fresh)
        gates.append(name)
        results[name]=dict(messages=count,expectedFacts=len(texts),themes=len(fresh),formalVersions=len(version_ids),
            deferredRelations=len(row[1]['deferredRelations']),exactFacts=True,exactSource=True,historyUnchanged=True,reopenedRead=True,idempotent=True)
        print(json.dumps(dict(scene=name,result=results[name]),ensure_ascii=False),flush=True)
    # Default Worker partial publication -> actual HTTP late repair -> revision 2.
    for kind in ('late-body','late-final'):
        texts=['我每周一学油画。','我每周五练素描。']
        _,first=scene(kind,texts,missing_seq=3 if kind=='late-body' else None,unknown_end=kind=='late-final')
        with psycopg.connect(DSN) as c:
            sid,tid=c.execute('SELECT s.session_id,i.current_thread_id FROM owner_truth.live_recovery_snapshots s JOIN owner_truth.interview_sessions i ON i.id=s.session_id WHERE s.source_id=%s',(first[2],)).fetchone()
            sid,tid=str(sid),str(tid)
            original=c.execute('SELECT snapshot_hash,snapshot FROM owner_truth.live_recovery_snapshots WHERE source_id=%s',(first[2],)).fetchone()
            budget=c.execute('SELECT provider_request_count,reserved_input_tokens,reserved_output_tokens,organization_started_at,budget_policy_hash FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(kind,)).fetchone()
        base=f'/v2/vaults/{vault}/interview-sessions/{sid}'
        if kind=='late-body':
            body=dict(protocol='live-recovery-v1',generation=1,commandId=kind+'3',threadId=tid,messageId=str(uuid.uuid4()),expectedThreadVersion=1,expectedSessionVersion=1,text=texts[1],role='owner',captureMode='live',clientSequenceNumber=3,capturedAt='2026-10-04T00:00:00Z')
            response=client.post(base+'/recovery/messages',headers=headers,json=body)
            assert response.status_code==201,response.text
        else:
            response=client.post(base+'/recovery',headers=headers,json=dict(protocol='live-recovery-v1',generation=1,action='close',finalSequence=4))
            assert response.status_code==200,response.text
        with psycopg.connect(DSN) as c:
            reopened=c.execute('SELECT state,provider_request_count,reserved_input_tokens,reserved_output_tokens,organization_started_at,budget_policy_hash FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(kind,)).fetchone()
            assert reopened[0]=='organizing' and reopened[1:]==budget,('late repair must retain budget',reopened,budget)
        for _ in range(80):
            worker.run_once()
            with psycopg.connect(DSN) as c:
                last=c.execute('SELECT revision,state,publication_manifest FROM owner_truth.live_recovery_snapshots WHERE session_id=%s ORDER BY revision DESC LIMIT 1',(sid,)).fetchone()
            if last[0]==2 and last[1]=='published':break
            time.sleep(.05)
        assert last[0:2]==(2,'published'),last
        assert last[2]['completeness']=='receivedComplete'
        with psycopg.connect(DSN) as c:
            assert c.execute('SELECT snapshot_hash,snapshot FROM owner_truth.live_recovery_snapshots WHERE source_id=%s',(first[2],)).fetchone()==original
            before=c.execute('SELECT state,provider_request_count FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(kind,)).fetchone()
            assert before[0]=='published',before
        if kind=='late-body':
            response=client.post(base+'/recovery/messages',headers=headers,json=body)
            assert response.status_code==200,response.text
        else:
            response=client.post(base+'/recovery',headers=headers,json=dict(protocol='live-recovery-v1',generation=1,action='close',finalSequence=4))
            assert response.status_code==200,response.text
        with store.request_unit_of_work(correlation_id='settled-scan',command_id='settled-scan'):
            store.owner_truth_live_recovery_repository().scan(now=datetime.now(timezone.utc)+timedelta(seconds=180))
        worker.run_once()
        with psycopg.connect(DSN) as c:
            assert c.execute('SELECT state,provider_request_count FROM owner_truth.live_memory_runs WHERE product_session_id=%s',(kind,)).fetchone()==before
            coords=c.execute('SELECT coordinates FROM owner_truth.live_recovery_sessions WHERE session_id=%s',(sid,)).fetchone()[0]
            assert not coords.get('firstPlannerFailure'),coords.get('firstPlannerFailure')
            assert len(coords['snapshots'])==2
        results[kind]=dict(partialSettled=True,reopenedSameBudget=True,secondRevisionPublished=True,duplicateIdempotent=True,scanNoFalseFailure=True)
    # A control may reach the server after the first snapshot and preview.
    cards,first=scene('late-exclusion',['我在厦门学过茶艺。','上一句别记。'],missing_seq=3)
    card=next(t for t in cards if t['sourceId']==str(first[2]))
    with psycopg.connect(DSN) as c:
        sid,tid=c.execute("""SELECT s.session_id,i.current_thread_id
            FROM owner_truth.live_recovery_snapshots s JOIN owner_truth.interview_sessions i
            ON i.id=s.session_id WHERE s.source_id=%s""",(first[2],)).fetchone()
    path=f"/v2/vaults/{vault}/live-memory-themes/{card['topicId']}"
    value=dict(commandId=str(uuid.uuid4()),version=card['version'],proposalHash=card['proposalHash'],action='accept')
    preview=client.post(path+'/preview',headers=headers,json=value)
    assert preview.status_code==200,preview.text
    proposal=preview.json()['groupProposal']
    value.update(expectedMemoryRevision=proposal['baseMemoryRevision'],
        expectedGroupProposalId=proposal['groupProposalId'],expectedGroupProposalHash=proposal['groupProposalHash'])
    message=dict(protocol='live-recovery-v1',generation=1,commandId='late-exclusion3',threadId=str(tid),
        messageId=str(uuid.uuid4()),expectedThreadVersion=1,expectedSessionVersion=1,text='上一句别记。',
        role='owner',captureMode='live',clientSequenceNumber=3,capturedAt='2026-10-04T00:00:00Z')
    for status in (201,200):
        response=client.post(f'/v2/vaults/{vault}/interview-sessions/{sid}/recovery/messages',headers=headers,json=message)
        assert response.status_code==status,response.text
    pending=client.get(f'/v2/vaults/{vault}/live-memory-themes',headers=headers).json()['themes']
    assert {t['topicId'] for t in pending}=={t['topicId'] for t in cards}-{card['topicId']}
    assert client.post(path+'/preview',headers=headers,json=value).status_code==409
    stale=client.post(path+'/confirm',headers=headers,json=value)
    assert stale.status_code==409 and stale.json()['detail']['writeOutcome']=='notApplied',stale.text
    before=len(model_requests)
    for _ in range(3):
        worker.run_once()
    assert len(model_requests)==before, 'excluded text reached the organizer'
    with psycopg.connect(DSN) as c:
        assert c.execute("""SELECT revision,state FROM owner_truth.live_recovery_snapshots
            WHERE session_id=%s ORDER BY revision""",(sid,)).fetchall()==[(1,'published'),(2,'noChange')]
        assert c.execute("""SELECT state FROM owner_truth.live_memory_runs
            WHERE product_session_id='late-exclusion'""").fetchone()==('published',)
    results['late-exclusion']=dict(previousPreviewBlocked=True,otherCardsPreserved=True,noRetryExposure=True)
    before=len(model_requests)
    _,row=scene('nothing-kept','我小时候住在武汉，这句别记。',expected='noChange')
    assert row[2] is None and len(model_requests)==before, 'withdrawn fact produced a source or model request'
    results['nothing-kept']=dict(noSource=True,noModelRequest=True)
    _,row=scene('no-facts','你能讲一个故事吗？',question_only=True,expected='noChange')
    results['no-facts']=dict(noChangeSettlesRun=True)
    _,row=scene('empty-scene',[],expected='noChange')
    results['empty-scene']=dict(noOwnerSource=True,noChangeSettlesRun=True)
    from unittest.mock import patch
    with patch('app.services.owner_truth_live_recovery._MAX_SOURCE_TURN_CHARS', 14):
        cards,row=scene('split-check',['我在苏州上小学。','我在桂林学陶艺。'])
    with psycopg.connect(DSN) as c:
        meta=c.execute('SELECT metadata FROM owner_truth.sources WHERE id=%s',(row[2],)).fetchone()[0]
    assert 'conversationTurns' not in meta and len(meta['liveSegments'])==2
    assert row[1]['segments']==meta['liveSegments']
    from app.services.owner_truth_live_recovery import LiveRecoveryConflict, source_turns
    with psycopg.connect(DSN, row_factory=psycopg.rows.dict_row) as c, c.cursor() as cur:
        for broken in (meta['liveSegments'][:1], list(reversed(meta['liveSegments']))):
            try:
                source_turns(cur, dict(meta, liveSegments=broken), row[2])
            except LiveRecoveryConflict:
                pass
            else:
                raise AssertionError('accepted an incomplete or reordered segment manifest')
        assert [t['text'] for t in source_turns(cur, meta, row[2]) if t['role'] == 'user'] == [
            '我在苏州上小学。', '我在桂林学陶艺。']
    split_cards=[card for card in cards if any(str(b['sourceId'])==str(row[2]) for b in card['members'].values())]
    assert sum(len(card['memberDetails']) for card in split_cards)==2
    for card in split_cards: confirm(card)
    results['split-check']=dict(segments=2,confirmed=True)
    original = '我于2016年毕业于甲大学。'
    cards, row = scene('evidence-conflict', original)
    card = next(c for c in cards if any(str(b['sourceId']) == str(row[2]) for b in c['members'].values()))
    atom, detail = next(iter(card['memberDetails'].items()))
    assert detail['requiresIndividualReview'] and detail['evidenceText'] == original, detail
    path = f"/v2/vaults/{vault}/live-memory-themes/{card['topicId']}/preview"
    request = dict(commandId=str(uuid.uuid4()), version=card['version'], proposalHash=card['proposalHash'], action='accept')
    for reviews in ({}, {atom: 'stale'}):
        rejected = client.post(path, headers=headers, json=dict(request, reviewedAtoms=reviews))
        assert rejected.status_code == 409, rejected.text
    preview = client.post(path, headers=headers, json=dict(request, reviewedAtoms={atom:card['members'][atom]['proposalHash']}))
    assert preview.status_code == 200, preview.text
    confirm(card, action='reject')
    results['evidence-conflict'] = dict(bulkBlocked=True, explicitReview=True, rejectionAllowed=True)
    from app.async_effects.owner_truth_memory_projection_worker import OwnerTruthMemoryProjectionWorkerRuntime
    with psycopg.connect(DSN) as c:
        sid=c.execute("SELECT id FROM owner_truth.interview_sessions WHERE product_session_id='short-A'").fetchone()[0]
    path=f'/v2/vaults/{vault}/live-memory-themes'
    params=dict(sessionId=str(sid),generation=1,snapshotRevision=1)
    def review_status():
        response=client.get(path,params={**params,'statusOnly':'true'},headers=headers)
        assert response.status_code==200,response.text
        return response.json()
    assert review_status()['indexState']=='syncing'
    assert review_status()['pendingCount']==0
    assert not client.get(path,params=params,headers=headers).json()['themes']
    assert client.get(path,params={**params,'snapshotRevision':99},headers=headers).status_code==409
    projector=OwnerTruthMemoryProjectionWorkerRuntime(store=store,worker_id="local-index",
        settings=replace(settings,owner_truth_memory_projection_worker_enabled=True,
                         owner_truth_memory_search_projection_worker_enabled=True))
    for _ in range(45):
        step=projector.run_once()
        if review_status()['indexState']=='ready': break
    assert review_status()['indexState']=='ready',step
    results['review-status']=dict(scoped=True,confirmedIndexReady=True)
    scene('review-pair',['我在成都学木工。','我每周末练跑步。'])
    with psycopg.connect(DSN) as c:
        params['sessionId']=str(c.execute("SELECT id FROM owner_truth.interview_sessions WHERE product_session_id='review-pair'").fetchone()[0])
    first,second=sorted(client.get(path,params=params,headers=headers).json()['themes'],
                        key=lambda t: '成都学木工' not in next(iter(t['memberDetails'].values()))['statement'])
    assert review_status()['pendingCount']==2
    confirm(first)
    assert review_status()['pendingCount']==1
    confirm(second,'reject')
    assert review_status()['pendingCount']==0
    assert client.get(path,headers=headers).json()['themes']
    results['review-pair']=dict(pendingCounts=[2,1,0],otherSessionsPreserved=True)
    # Fail the outstanding projection work in this disposable vault. Only the
    # explicit rebuild request can advance the search checkpoint now.
    with psycopg.connect(DSN) as c:
        versions=c.execute("SELECT count(*) FROM owner_truth.memory_versions WHERE vault_id=%s",(vault,)).fetchone()
        c.execute("""UPDATE async_effects.jobs SET state='failed'
            WHERE vault_id=%s AND resource_type='memoryVersion' AND state IN ('pending','retryWait')""",(vault,))
    assert review_status()['indexState']=='failed'
    retry_path=path+'/retry-index'
    main.settings=replace(main.settings,owner_truth_memory_search_projection_worker_enabled=False)
    assert client.post(retry_path,json=params,headers=headers).status_code==503
    main.settings=replace(main.settings,owner_truth_memory_projection_worker_enabled=True,
                          owner_truth_memory_search_projection_worker_enabled=True)
    for _ in range(2):
        retried=client.post(retry_path,json=params,headers=headers)
        assert retried.status_code==200 and retried.json()['indexState']=='syncing',retried.text
    step=projector.run_once()
    assert review_status()['indexState']=='ready',step
    assert client.post(retry_path,json=params,headers=headers).status_code==409
    with psycopg.connect(DSN) as c:
        assert c.execute("""SELECT state FROM owner_truth.source_projection_rebuild_requests
            WHERE vault_id=%s AND reason_code='liveReviewIndexRetry'""",(vault,)).fetchall()==[('completed',)]
        assert c.execute("SELECT count(*) FROM owner_truth.memory_versions WHERE vault_id=%s",(vault,)).fetchone()==versions
    results['index-retry']=dict(doubleTap=True,oneRebuild=True,versionsUnchanged=True)
    from app.services.owner_truth_formal_memory import (
        OwnerTruthFormalMemoryService, OwnerTruthFormalMemoryCorrectionCommand, OwnerTruthFormalMemoryQuery)
    library=OwnerTruthFormalMemoryService(store)
    memory,=library.list(context=context,query=OwnerTruthFormalMemoryQuery(query='成都学木工')).items
    version=memory.current_version
    amendment=OwnerTruthFormalMemoryCorrectionCommand(
        command_id='live-review-correct',expected_version=version.version_number,
        expected_content_hash=version.content_hash,expected_content_schema_version=version.content_schema_version,
        content_schema_version=version.content_schema_version,corrected_content={'statement':'我在昆明学木工。'},
        second_confirmation=True)
    check=library.preview(context=context,memory_id=memory.memory_id,command=amendment)
    library.correct(context=context,memory_id=memory.memory_id,command=replace(amendment,
        expected_change_set_id=check['expectedChangeSetId'],expected_proposal_hash=check['expectedProposalHash'],
        expected_memory_revision=check['expectedMemoryRevision']))
    assert not library.list(context=context,query=OwnerTruthFormalMemoryQuery(query='成都学木工')).items
    assert library.list(context=context,query=OwnerTruthFormalMemoryQuery(query='昆明学木工')).items
    assert review_status()['indexState']=='syncing',review_status()
    step=projector.run_once()
    assert review_status()['indexState']=='ready',step
    results['corrected-index']=dict(oldVersionHidden=True,currentVersionReady=True)
    result=dict(database=DB,status='LOCAL_PG_PASS',scope='real local HTTP API + production Worker runtime + isolated PostgreSQL; controlled model HTTP; logical timestamps, not physical minutes',results=results,modelRequests=len(model_requests))
    (OUTPUT/'pg-result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(result,ensure_ascii=False,indent=2))
finally:
    client.close();server.should_exit=True;thread.join(timeout=10);model_server.shutdown();model_thread.join(timeout=5);store.close_pool()
