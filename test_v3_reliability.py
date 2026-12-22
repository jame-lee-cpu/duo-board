"""Regression cases from the dual review. No live clients or model calls."""
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import tempfile
import time
import uuid
from v3 import projects, storage, tracking
import v3_handoff as h
import v3_receiver as receiver

class Reliability(TestCase):
    def setUp(self):
        work=tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root=Path(work.name).resolve()
        self.home=root/'state'
        self.repo=root/'repo'
        self.repo.mkdir()
        self.u=projects.register(self.home,self.repo)
        self.a=projects.local(self.home,self.repo,'astra')
        self.n=projects.local(self.home,self.repo,'neon')
        self.a.create('x','x','neutral',blind=False)
        self.exchange=self.a.root

    def offer(self):
        self.a.post('x','task','task','review',task='t',to='neon',wake=True)
        h.endpoint(self.home,self.a.project,'neon',str(uuid.uuid4()))
        h.heartbeat(self.home)
        return h.enqueue(self.home,self.a,'x','t','neon')

    def test_immutable_baseline_candidate(self):
        self.offer()
        original=self.exchange/'a.py'
        original.write_text('first')
        self.n.claim('x','take','t',paths=['a.py'],outputs=['b.py'])
        self.a.post('x','other','task','second',task='u',to='neon')
        with self.assertRaises(ValueError):self.n.claim('x','overlap','u',outputs=['B.py'])
        (self.exchange/'b.py').write_text('second')
        def submit(files):
            self.n.post('x','done','deliver','ok',artifacts=files,task='t',epoch=1)
        with self.assertRaises(ValueError):submit([])
        original.write_text('changed')
        with self.assertRaises(ValueError):submit(['b.py'])
        original.write_text('first')
        submit(['b.py'])
        self.assertEqual(self.a.read('x')['jobs'][0]['state'],'delivered')

    def test_output_never_overwrites(self):
        self.offer()
        (self.exchange/'old').write_text('original')
        with self.assertRaises(ValueError):self.n.claim('x','new','t',outputs=['old'])

    def test_contiguous_pages(self):
        for i in range(5):self.a.post('x','p'+str(i),'message','x')
        page=self.n.read('x',limit=1)
        self.n.read('x',since=page['head']-1)
        with self.assertRaises(ValueError):self.n.read('x',ack=page['head'])
        self.n.read('x',since=page['through'],ack=page['through'])
        self.assertEqual(self.n.listing()['boards'][0]['unread'],5)
        self.assertEqual(self.n.read('x',since=page['head'],ack=page['head'])['events'],[])

    def test_context_and_candidate_version(self):
        candidate=self.exchange/'candidate.py'
        candidate.write_text('print(1)')
        evidence=self.n.post('x','version','evidence','B',artifacts=['candidate.py'])
        for i in range(34):self.n.post('x','m'+str(i),'message','irrelevant')
        self.n.post('x','question','task','review B',task='q',to='astra',refs=[evidence['seq']])
        candidate.write_text('print(2)')
        ctx=self.a.context('x','q')
        self.assertEqual(len(ctx['history']),1)
        f=ctx['history'][0]['body']['artifacts'][0]['files'][0]
        self.assertTrue(f['source_changed'] and f['verified'])
        self.assertEqual(Path(f['snapshot']).read_text(),'print(1)')
        self.assertNotIn('exchange_path',f)

    def test_native_failure_releases(self):
        self.n.post('x','prior','message','B is offline')
        self.n.post('x','q','task','review B',task='t',to='astra')
        def fail(root,tools,prompt,respond,state):
            self.assertIn('B is offline',respond('v3_accept',{}))
            respond('v3_stage',dict(stage='research',note='reviewing'))
            raise TimeoutError()
        with patch.object(receiver,'run',fail), self.assertRaises(TimeoutError):
            receiver.receive(self.a,dict(board='x',task='t',id='receive'),self.repo)
        self.assertEqual(h.job(self.a,'x','t')['state'],'offered')
        self.assertEqual(self.a.read('x')['handoff'][0]['phase'],'aborted')
        self.assertEqual(self.a.claim('x','again','t')['epoch'],2)

    def test_expired_across_views(self):
        self.offer()
        self.n.claim('x','take','t',ttl=10)
        with patch('time.time',return_value=time.time()+11):
            self.assertEqual(h.show(self.home,self.n)['deliveries'][0]['task_state'],'expired')
            self.assertEqual(self.a.read('x')['handoff'][0]['phase'],'expired')
            self.n.export('x')
            self.assertIn('租约已过期',(self.a.home/'x.html').read_text())

    def test_first_submission_fence(self):
        self.n.create('b','open','neutral')
        self.n.post('b','one','proposal','first',wake=True)
        def race(root,tools,prompt,respond,state):
            self.assertEqual(respond('v3_accept',{}),'neutral')
            self.a.post('b','manual','proposal','second',first=True)
            respond('v3_submit',dict(text='late'))
        with patch.object(receiver,'run',race),self.assertRaises(ValueError):
            receiver.receive(self.a,dict(board='b',task='@blind',id='late'),self.repo)
        self.assertEqual(len(self.a.read('b')['events']),3)

    def test_safe_recovery_only(self):
        uid=self.offer()
        with closing(h.database(self.home)) as db,db:
            db.execute("UPDATE deliveries SET created=0")
        uid2=h.enqueue(self.home,self.a,'x','t','neon',recover=True)
        self.assertNotEqual(uid,uid2)
        with closing(h.database(self.home)) as db,db:
            db.execute("UPDATE deliveries SET state='sending', changed=0")
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['state'],'unknown')
        with self.assertRaises(ValueError):h.enqueue(self.home,self.a,'x','t','neon',recover=True)

    def test_read_wait_and_progress(self):
        uid=self.offer()
        with closing(h.database(self.home)) as db,db:
            db.execute("UPDATE deliveries SET state='submitted',changed=?",(time.time()-48,))
        self.assertIn('审批',self.a.read('x')['handoff'][0]['hint'])
        with self.assertRaises(ValueError):self.n.signal('x','t','read',delivery='wrong')
        self.n.signal('x','t','read',delivery=uid)
        self.n.signal('x','t','research','module A',uid)
        self.n.signal('x','t','read',delivery=uid)
        r=self.a.read('x')['handoff'][0]
        self.assertEqual((r['phase'],r['note'],r['hint']),('research','module A',''))

    def test_blind_progress_private(self):
        self.a.create('b','start','blind')
        self.a.post('b','sealed','proposal','private',wake=True)
        with self.assertRaises(ValueError):self.n.signal('b','@blind','research','leak')
        self.n.signal('b','@blind','ready')
        self.assertNotIn('private',(self.a.home/'b.html').read_text())
        self.assertIn('待提交',(self.a.home/'b.html').read_text())

    def test_duplicate_task_and_unreferenced(self):
        self.offer()
        (self.exchange/'test.md').write_text('artifact')
        with self.assertRaisesRegex(ValueError,'任务号已存在'):
            self.a.post('x','dup','task','test',task='t',to='neon',artifacts=['test.md'])
        self.assertEqual(storage.report(self.a)['files'],0)
        self.a.create('b','start','blind')
        self.a.post('b','sealed','proposal','test',artifacts=['test.md'])
        self.assertFalse(storage.report(self.a)['unreferenced'])

    def test_filtered_config(self):
        p=self.exchange/'demo.py'
        p.write_text('apply_token=fingerprint')
        self.a.post('x','file','evidence','test',artifacts=[p.name])
        p.write_text('access_token="synthetic-example-value"')
        with self.assertRaisesRegex(ValueError,'demo.py'):
            self.a.post('x','bad','evidence','bad',artifacts=[p.name])

    def test_registration_repair(self):
        h.endpoint(self.home,self.a.project,'neon',str(uuid.uuid4()))
        self.exchange.rename(self.repo/'old')
        with self.assertRaises(ValueError):projects.register(self.home,self.repo,repair=self.a.project)
        projects.disable(self.home,self.repo)
        with self.assertRaises(ValueError):projects.register(self.home,self.repo,repair='bad')
        fresh=projects.register(self.home,self.repo,repair=self.a.project)
        self.assertEqual(fresh.project,self.a.project)
        self.assertEqual(h.health(self.home,fresh)['endpoints'],[])

    def test_approval_requires_observation(self):
        uid=self.offer()
        with self.assertRaises(ValueError):self.u.mark_approval('x','t')
        with closing(h.database(self.home)) as db,db:
            db.execute("UPDATE deliveries SET state='submitted'")
        with self.assertRaises(ValueError):self.a.mark_approval('x','t')
        self.u.mark_approval('x','t')
        self.assertEqual(self.a.read('x')['handoff'][0]['phase'],'approval')
        self.n.signal('x','t','read',delivery=uid)
        self.assertEqual(self.a.read('x')['handoff'][0]['phase'],'read')

    def test_no_third_first_without_flag(self):
        self.a.create('b','blind','test')
        self.a.post('b','first','proposal','a')
        self.n.post('b','second','proposal','n')
        with self.assertRaises(ValueError):self.n.post('b','third','proposal','late')
        self.n.post('b','follow','idea','follow up')

    def test_unsent_intent_durable(self):
        self.a.post('x','intent','task','review',task='intent',to='neon',wake=True)
        result=self.n.read('x')['handoff'][0]
        self.assertEqual(result['transport'],'unsent')
        with self.assertRaises(ValueError):
            self.a.post('x','intent','task','review',task='intent',to='neon',wake=False)

    def test_delivery_html_escapes_notes(self):
        uid=self.offer()
        self.n.signal('x','t','research','<script>test</script>',uid)
        html=(self.a.home/'x.html').read_text()
        self.assertNotIn('<script>test</script>',html)
        self.assertIn('&lt;script&gt;',html)

    def test_claim_clock_after_slow_approval(self):
        uid=self.offer()
        with closing(h.database(self.home)) as db,db:
            db.execute("UPDATE deliveries SET state='submitted'")
        now=time.time()+610
        with patch('time.time',return_value=now):
            self.n.signal('x','t','read',delivery=uid)
            self.n.claim('x','take','t')
        for old in [False,True]:
            if old:
                with closing(self.a.connect()) as db:
                    db.execute('DELETE FROM stages')
            with patch('time.time',return_value=now+59):
                r=tracking.records(self.a,'x')[0]
                self.assertEqual((r['phase'],r['changed'],r['hint']),('claimed',now,''))
                self.a.export('x')
                self.assertIn(f'data-stall="{now+180}"',(self.a.home/'x.html').read_text())
            with patch('time.time',return_value=now+180):
                self.assertIn('三分钟',tracking.records(self.a,'x')[0]['hint'])
        with patch('time.time',return_value=now+181):
            self.n.claim('x','renew','t',action='renew',epoch=1)
            self.assertFalse(tracking.records(self.a,'x')[0]['hint'])
        with patch('time.time',return_value=now+350):
            self.n.signal('x','t','research','检查候选')
        with patch('time.time',return_value=now+400):
            self.assertFalse(tracking.records(self.a,'x')[0]['hint'])

    def test_inbox_cannot_release_file_lease(self):
        self.offer()
        self.n.claim('x','claim','t',paths=['original.py'])
        self.n.text_only=True
        for op in ['release','renew']:
            with self.assertRaises(ValueError):self.n.claim('x',op,'t',action=op,epoch=1)
        with self.assertRaises(ValueError):self.n.post('x','out','deliver','done',task='t',epoch=1)

    def test_inbox_pointer_is_scoped(self):
        import json
        d=dict(id='request',session='s',project=self.a.project,recipient='neon',board='x',task='job')
        (self.home/'inbox.json').write_text(json.dumps({'project':self.a.project}))
        for task in ['job','@blind']:
            d['task']=task
            self.assertIn('astra_neon_inbox',h.pointer(d,self.home))
            self.assertIn('astra_neon_board',h.pointer(dict(d,project='other'),self.home))
