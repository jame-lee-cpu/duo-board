"""Offline acceptance for resumable documents, routing, and measured usage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import uuid
from unittest import TestCase
from unittest.mock import Mock,patch

from v3 import assets,metrics,paging,projects,receipts,tracking
import v3_handoff as h
import v3_receiver


class Relay(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.home=self.root/'state'
        self.work=self.root/'project'
        self.work.mkdir()
        projects.register(self.home,self.work)
        self.a=projects.local(self.home,self.work,'astra')
        self.n=projects.local(self.home,self.work,'neon')
        self.a.create('b','start','relay',blind=False)
        self.long='曲谱 🎼\n漢字 A\u0301👩🏽‍💻"\\\t\r\n'*1200
        self.a.post('b','offer','task',self.long,to='neon',task='t')
        h.endpoint(self.home,self.a.project,'neon',str(uuid.uuid4()))
        h.heartbeat(self.home)

    def test_unicode_pause_restart_and_ack(self):
        obj=self.n.read('b',track=False)
        first=paging.send(self.n,'b',obj,0,obj['through'],focus='t')
        self.assertEqual(tracking.records(self.n,'b')[0]['phase'],'reading')
        with self.assertRaises(ValueError):self.n.read('b',ack=2)
        for key,wrong in [('offset',first['next_offset']+1),('sha256','wrong')]:
            args=dict(paging.cursor(first));args[key]=wrong
            with self.assertRaises(ValueError):paging.resume(self.n,'b',**args,length=512)
        self.a.post('b','after','message','later')
        fresh=projects.local(self.home,self.work,'neon')
        parts=[first]
        while not parts[-1]['complete']:
            parts.append(paging.resume(fresh,'b',**paging.cursor(parts[-1]),length=1024))
        self.assertEqual(paging.combine(parts),obj)
        self.assertEqual(tracking.records(self.n,'b')[0]['phase'],'read')
        self.assertTrue(all(len(json.dumps(p,ensure_ascii=False).encode())<paging.BUDGET for p in parts))
        self.assertEqual(fresh.read('b',ack=2,since=2)['events'][0]['body']['text'],'later')
        with self.assertRaises(ValueError):paging.combine(parts[:-1])
        with self.assertRaises(ValueError):paging.combine([parts[0],*parts[2:]])

    def test_direct_and_scope(self):
        first=paging.event(self.n,'b',2,300)
        self.assertEqual(first['sha256'],assets.digest(self.long.encode()))
        self.assertEqual(first['text'],self.long[:300])
        args=paging.cursor(first)
        for b,bid in [(self.a,'b'),(self.n,'other')]:
            with self.assertRaises(ValueError):paging.resume(b,bid,**args,length=512)
        self.n.text_only=True
        with self.assertRaises(ValueError):paging.resume(self.n,'b',**args,length=512)
        self.n.text_only=False
        again=paging.resume(self.n,'b',**args,length=512)
        self.assertEqual(again,paging.resume(self.n,'b',**args,length=512))
        with patch('time.time',return_value=time.time()+paging.TTL+5):
            with self.assertRaises(ValueError):paging.resume(self.n,'b',**args,length=512)

    def test_blind_never_in_pages(self):
        self.a.create('hidden','blind','topic')
        self.a.post('hidden','one','proposal',self.long)
        with self.assertRaises(ValueError):paging.event(self.n,'hidden',2,300)
        self.assertEqual(paging.event(self.n,'hidden',0,10)['text'],'topic')

    def test_codex_must_finish_context(self):
        def fake(root,tools,prompt,respond,state):
            page=json.loads(respond('v3_accept',{}))
            with self.assertRaises(ValueError):respond('v3_submit',dict(text='early'))
            text=page['text']
            while not page['complete']:
                page=json.loads(respond('v3_read',dict(sha256=page['sha256'],offset=page['next_offset'])))
                text+=page['text']
            self.assertEqual(json.loads(text)['task']['text'],self.long)
            respond('v3_submit',dict(text='ok'))
            return 'submitted'
        self.n.post('b','reverse','task',self.long,task='back',to='astra')
        with patch.object(v3_receiver,'run',fake):
            v3_receiver.receive(self.a,dict(board='b',id='qa',task='back'),self.work)

    def test_competing_routes(self):
        launch=Mock(return_value=SimpleNamespace(returncode=0,stderr='',stdout=''))
        def attempt(via):
            try:uid=h.enqueue(self.home,self.a,'b','t','neon',via=via)
            except ValueError:return
            h.deliver(self.home,uid,'neon',launch,via=via)
        with ThreadPoolExecutor(6) as pool:list(pool.map(attempt,['desktop','agy']*5))
        launch.assert_called_once()
        self.assertEqual(len(h.show(self.home,self.a)['deliveries']),1)

    def test_uncertain_never_recovered(self):
        uid=h.enqueue(self.home,self.a,'b','t','neon')
        mock=Mock(side_effect=TimeoutError('private error text'))
        self.assertEqual(h.deliver(self.home,uid,'neon',mock),'unconfirmed')
        with self.assertRaises(ValueError):h.enqueue(self.home,self.a,'b','t','neon',recover=True,via='agy')
        self.assertNotIn('private error',str(h.show(self.home,self.a)))
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['reason'],'timeout')

    def test_empty_failure_to_desktop(self):
        uid=h.enqueue(self.home,self.a,'b','t','neon',via='agy')
        raw=dict(status='ERROR',num_turns=0,error='connection EOF',usage=dict(total_tokens=0))
        mock=Mock(return_value=SimpleNamespace(returncode=1,stderr='',stdout=json.dumps(dict(event='result',result=raw))))
        self.assertEqual(h.deliver(self.home,uid,'neon',mock,via='desktop'),'other_route')
        mock.assert_not_called()
        self.assertEqual(h.deliver(self.home,uid,'neon',mock,via='agy'),'failed')
        new=h.enqueue(self.home,self.a,'b','t','neon',True,via='desktop')
        self.assertNotEqual(uid,new)
        self.assertEqual(h.deliver(self.home,new,'neon',Mock(return_value=SimpleNamespace(returncode=0,stderr=''))),'submitted')
        stats=metrics.board_metrics(self.a,'b')
        self.assertEqual(stats['observed_usage']['agy']['totals']['total_tokens'],0)
        self.assertEqual(stats['observed_usage']['desktop']['receipts'],0)
        self.assertEqual(stats['handoff']['recoveries'],1)

    def test_quoted_output_not_a_receipt(self):
        self.assertEqual(receipts.parse_agy('garbage','EOF',1)[0],'unconfirmed')
        self.assertEqual(receipts.parse_agy(json.dumps({'event':'result','result':{'status':'SUCCESS','denied_actions':['blocked']}}),'',0)[:2],('unconfirmed','permission'))

    def test_usage_captured_once(self):
        uid=h.enqueue(self.home,self.a,'b','t','neon',via='agy')
        def fake(cmd,**kw):
            self.assertIn('gemini-4-neon-high',cmd)
            self.assertNotIn(self.long,cmd[-1])
            self.n.claim('b','claim','t')
            self.n.post('b','reply','deliver','ok',task='t',epoch=1,usage={'total_tokens':9})
            result=dict(status='SUCCESS',response='do not retain',usage=dict(total_tokens=9,input_tokens=5,output_tokens=4,cache_read_tokens=20))
            return SimpleNamespace(returncode=0,stderr='',stdout=json.dumps(dict(event='result',result=result)))
        for _ in range(2):self.assertEqual(h.deliver(self.home,uid,'neon',fake),'submitted')
        stats=metrics.board_metrics(self.a,'b')
        self.assertEqual(stats['observed_usage']['agy']['totals']['total_tokens'],9)
        self.assertEqual(stats['observed_usage']['agy']['totals']['cached_tokens'],20)
        self.assertEqual(stats['participants']['neon']['usage']['total_tokens'],9)
        self.assertNotIn(b'do not retain',(self.home/'handoff.sqlite').read_bytes())

    def test_blind_billing_hidden(self):
        self.a.create('blind','new','topic')
        self.a.post('blind','first','proposal','answer')
        uid=h.enqueue(self.home,self.a,'blind','@blind','neon',via='agy')
        with closing(h.database(self.home)) as db,db:
            db.execute('UPDATE attempts SET usage=? WHERE id=?',(json.dumps(dict(total_tokens=45)),uid))
        self.assertFalse(metrics.board_metrics(self.a,'blind')['observed_usage'])
        self.assertIsNone(tracking.records(self.n,'blind')[0]['usage'])
        self.n.post('blind','second','proposal','answer2')
        self.assertEqual(metrics.board_metrics(self.a,'blind')['observed_usage']['agy']['receipts'],1)

    def test_switch_requires_current_pending_id(self):
        uid=h.enqueue(self.home,self.a,'b','t','neon')
        with self.assertRaises(ValueError):
            h.enqueue(self.home,self.a,'b','t','neon',via='agy',replace_uid='bad')
        second=h.enqueue(self.home,self.a,'b','t','neon',via='agy',replace_uid=uid)
        stale=Mock()
        self.assertEqual(h.deliver(self.home,uid,'neon',stale),'superseded')
        stale.assert_not_called()
        with self.assertRaises(ValueError):
            h.enqueue(self.home,self.a,'b','t','neon',via='desktop',replace_uid=uid)
        self.assertNotEqual(uid,second)
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['route'],'agy')

    def test_receipt_eligibility_and_redaction(self):
        line=json.dumps(dict(event='result',result=dict(status='ERROR',error='User location is not supported for the API use.',usage={'total_tokens':0})))
        self.assertEqual(receipts.parse_agy(line,'',1)[:2],('unconfirmed','location_unsupported'))
        self.assertIsNone(receipts.usage(dict(totalTokens=-9,authorization='example'),'codex'))
        data=receipts.usage(dict(inputTokens=4,outputTokens=3,totalTokens=7,reasoningOutputTokens=2,cachedInputTokens=3),'codex')
        self.assertEqual(data['total_tokens'],7)
        self.assertEqual(data['reasoning_tokens'],2)

    def test_codex_cumulative_usage_last_total_once(self):
        import io
        def update(tid,n):
            return dict(method='thread/tokenUsage/updated',params=dict(threadId=tid,tokenUsage=dict(total=dict(
                inputTokens=n-5,outputTokens=5,cachedInputTokens=1,reasoningOutputTokens=3,totalTokens=n))))
        transcript=[dict(id=1,result={}),dict(id=2,result={'thread':{'id':'one'}}),
                    update('one',10),update('one',30),update('wrong',60),dict(method='turn/completed')]
        child=Mock()
        child.stdin=io.StringIO()
        child.stdout=io.StringIO(''.join(json.dumps(m)+'\n' for m in transcript))
        state={}
        with patch.object(v3_receiver.subprocess,'Popen',return_value=child):
            v3_receiver.run(self.work,[],'test',Mock(),state)
        self.assertEqual(state['usage']['total_tokens'],30)
        self.assertEqual(state['usage']['reasoning_tokens'],3)

    def test_realistic_previous_cli_format(self):
        result={'event':'result','result':dict(status='SUCCESS',usage=dict(input_tokens=114398,
                output_tokens=15663,thinking_tokens=9343,cache_read_tokens=327747,total_tokens=130061))}
        stdout='\n'.join(json.dumps(x) for x in [dict(event='init'),result,result])
        state,_,u=receipts.parse_agy(stdout,'',0)
        self.assertEqual((state,u['total_tokens'],u['cached_tokens']),('submitted',130061,327747))

    def test_cutoff_and_whole_message(self):
        original=('你好🚀\n'*50000)
        seq=self.a.post('b','max','message',original)['seq']
        pieces=[paging.event(self.n,'b',seq,4096)]
        while not pieces[-1]['complete']:
            pieces.append(paging.resume(self.n,'b',**paging.cursor(pieces[-1]),length=4096))
        self.assertEqual(paging.combine(pieces),original)
        self.assertTrue(all(len(json.dumps(p,ensure_ascii=False).encode())<paging.BUDGET for p in pieces))

    def test_native_inbox_route_refused_for_files(self):
        import os
        from unittest.mock import patch
        self.a.post('b','files','task','candidate',task='file',to='neon',outputs=['a.py'])
        with self.assertRaises(ValueError):h.enqueue(self.home,self.a,'b','file','neon',via='agy')
        with patch.dict(os.environ,DUO_CHILD='1'),self.assertRaises(ValueError):
            h.wake(self.home,self.a,'b','t','neon',via='agy')
        with self.assertRaises(ValueError):h.wake(self.home,self.a,'b','t','neon',via='agy')

    def test_late_socket_error_does_not_unlock(self):
        raw=dict(event='result',result=dict(status='ERROR',num_turns=0,error='EOF',usage=dict(total_tokens=0)))
        stream=json.dumps(dict(event='step_update'))+'\n'+json.dumps(raw)
        self.assertEqual(receipts.parse_agy(stream,'',1)[0],'unconfirmed')

    def test_reconcile_requires_bound_read_and_exactly_one_result(self):
        uid=h.enqueue(self.home,self.a,'b','t','neon',via='agy')
        denied=dict(event='result',result=dict(status='SUCCESS',denied_actions=[dict(action='command')],usage=dict(total_tokens=17)))
        proc=Mock(return_value=SimpleNamespace(stdout=json.dumps(denied),stderr='',returncode=0))
        self.assertEqual(h.deliver(self.home,uid,'neon',proc),'unconfirmed')
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['reason'],'permission_command')
        args=dict(project_id=self.a.project,board_id='b',focus='t',delivery=uid)
        read=dict(event='step_update',step_update=dict(state='DONE',tool_name='call_mcp_tool',
            tool_info=dict(parameters=dict(ServerName='astra_neon_board',ToolName='board_read',Arguments=args))))
        result=dict(event='result',result=dict(status='SUCCESS',usage=dict(total_tokens=24)))
        f=self.root/'receipt'
        def write(*rows):f.write_text('\n'.join(map(json.dumps,rows)))
        write(read,result)
        with self.assertRaises(ValueError):h.reconcile(self.home,self.a,uid,f)
        self.n.claim('b','a','t')
        self.n.post('b','b','deliver','ok',task='t',epoch=1)
        args['delivery']='wrong'
        write(read,result)
        with self.assertRaises(ValueError):h.reconcile(self.home,self.a,uid,f)
        args['delivery']=uid
        write(read,result,result)
        with self.assertRaises(ValueError):h.reconcile(self.home,self.a,uid,f)
        write(read,result)
        for _ in range(2):h.reconcile(self.home,self.a,uid,f)
        stats=metrics.board_metrics(self.a,'b')['observed_usage']
        self.assertEqual(stats['agy_resume']['totals']['total_tokens'],24)
        self.assertEqual(stats['agy']['totals']['total_tokens'],17)
        proc.assert_called_once()

    def test_repeated_context_and_empty_pages(self):
        obj=self.n.read('b',track=False)
        paging.link_context(obj,self.n.context('b','t'))
        self.assertEqual(obj['events'][-1]['body']['text_ref']['context_seq'],obj['context']['task_seq'])
        self.assertEqual(obj['context']['task']['text'],self.long)
        self.assertNotIn('text',obj['events'][-1]['body'])
        with self.assertRaises(ValueError):paging.combine([])
        with self.assertRaises(ValueError):paging.event(self.n,'b',False,512)
        with self.assertRaises(ValueError):paging.send(self.n,'b',obj,length=0,focus='t')
        self.assertEqual(tracking.records(self.n,'b')[0]['phase'],'offered')
        empty=paging.send(self.n,'b','',codec='text')
        self.assertEqual(paging.combine([empty]),'')
        again=paging.resume(self.n,'b',empty['page_id'],None,empty['sha256'],100)
        self.assertTrue(again['complete'])

    def test_cli_file_task_host_preflight_and_ttl(self):
        dest=self.a.root/'work'
        dest.mkdir()
        self.a.post('b','file-job','task','write',task='f',to='neon',outputs=['work/result.md'])
        uid=h.enqueue(self.home,self.a,'b','f','neon',via='agy')
        def runner(args,**kw):
            self.assertEqual(kw['cwd'],dest)
            self.assertIn('ttl=1800',args[-1])
            self.assertIn('astra_neon_board/board_claim',str(args))
            lease=self.n.claim('b','take-f','f')
            (dest/'result.md').write_text('done')
            self.n.post('b','done-f','deliver','done',task='f',epoch=lease['epoch'],artifacts=['work/result.md'])
            res=dict(status='SUCCESS',denied_actions=[dict(action='command')],usage=dict(total_tokens=111))
            return SimpleNamespace(returncode=0,stdout=json.dumps(dict(event='result',result=res)),stderr='')
        self.assertEqual(h.deliver(self.home,uid,'neon',runner),'submitted')
        r=h.show(self.home,self.a)['deliveries'][0]
        self.assertEqual((r['reason'],r['task_state']),('delivered_after_denial','delivered'))

    def test_workspace_removed_before_start(self):
        dest=self.a.root/'scratch'
        dest.mkdir()
        self.a.post('b','file-job','task','write',task='f',to='neon',outputs=['scratch/result.md'])
        uid=h.enqueue(self.home,self.a,'b','f','neon',via='agy')
        dest.rmdir()
        fn=Mock()
        self.assertEqual(h.deliver(self.home,uid,'neon',fn),'cancelled')
        fn.assert_not_called()
        self.assertNotEqual(receipts.category('thereof'),'network')
