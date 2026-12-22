import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import uuid
import time
import concurrent.futures
import subprocess
import v3_handoff as h
from v3 import projects,assets

class Registry(TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name).resolve()
        self.home=self.root/'local'
        self.p=self.root/'a'
        self.p.mkdir()
        self.u=projects.register(self.home,self.p)
        self.a=projects.resolve(self.home,self.u.project,'astra')
        self.n=projects.resolve(self.home,self.u.project,'neon')
        self.a.create('job','new','demo',blind=False)
        self.a.post('job','t','task','sensitive-topic-text',task='task1',to='neon')
        self.uid=str(uuid.uuid4())
        self.run_mock=Mock(return_value=SimpleNamespace(returncode=0,stderr=''))
    def offer(self):
        h.endpoint(self.home,self.a.project,'neon',self.uid)
        with closing(h.database(self.home)) as db,db:
            db.execute("INSERT INTO service VALUES('sidecar',?)",(time.time(),))
        return h.enqueue(self.home,self.a,'job','task1','neon')
    def test_new_formats(self):
        for ext in ['yaml','yml','toml','sh','sql','go','xml']:
            p=self.u.root/('demo.'+ext)
            p.write_text('ordinary example')
            self.a.post('job','file'+ext,'evidence','ok',artifacts=[p.name])
            p.write_text('password: VERYPRIVATEVALUE')
            with self.assertRaises(ValueError):self.a.post('job','bad'+ext,'evidence','refuse',artifacts=[p.name])
    def test_isolation(self):
        b=self.root/'b'
        b.mkdir()
        other=projects.register(self.home,b)
        (self.p/'src').mkdir()
        self.assertEqual(projects.local(self.home,self.p/'src').project,self.u.project)
        self.assertFalse(other.listing()['boards'])
        with self.assertRaises(ValueError):projects.local(self.home,self.root)
        with self.assertRaises(ValueError):assets.relative('BOARD.json')
        projects.disable(self.home,self.p)
        with self.assertRaises(ValueError):projects.resolve(self.home,self.u.project,'astra')
    def test_replaced_dir(self):
        self.u.root.rename(self.p/'old')
        self.u.root.mkdir()
        with self.assertRaises(ValueError):projects.resolve(self.home,self.u.project,'astra')
    def test_single_dispatch(self):
        delivery=self.offer()
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _:h.deliver(self.home,delivery,'neon',self.run_mock),range(8)))
        self.run_mock.assert_called_once()
        cmd=self.run_mock.call_args.args[0]
        self.assertEqual(cmd[:3],['agentapi','send-message',self.uid])
        self.assertNotIn('sensitive-topic-text',cmd[-1])
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['task_state'],'offered')
        self.assertIn('接口已提交 · 待认领',(self.a.home/'job.html').read_text())
        self.n.claim('job','take','task1')
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['task_state'],'claimed')
    def test_no_endpoint(self):
        with self.assertRaises(ValueError):h.enqueue(self.home,self.a,'job','task1','neon')
        h.endpoint(self.home,self.u.project,'neon',self.uid)
        with self.assertRaises(ValueError):h.enqueue(self.home,self.a,'job','task1','neon')
    def test_claimed(self):
        token=self.offer()
        self.n.claim('job','lease','task1')
        self.assertEqual(h.deliver(self.home,token,'neon',self.run_mock),'cancelled')
        self.run_mock.assert_not_called()
    def test_stale(self):
        delivery=self.offer()
        with closing(h.database(self.home)) as db,db:
            db.execute('UPDATE deliveries SET created=0')
        self.assertEqual(h.deliver(self.home,delivery,'neon',self.run_mock),'expired')
        self.run_mock.assert_not_called()
    def test_queue_warning(self):
        h.endpoint(self.home,self.u.project,'astra',self.uid)
        self.n.post('job','new','task','private',task='back',to='astra')
        delivery=h.enqueue(self.home,self.a,'job','back','astra')
        self.run_mock.return_value.stderr='resume failed'
        for _ in range(2):
            self.assertEqual(h.deliver(self.home,delivery,'astra',self.run_mock),'unconfirmed')
        self.run_mock.assert_called_once()
        self.assertIn('--resume',self.run_mock.call_args.args[0])
    def test_timeout(self):
        delivery=self.offer()
        self.run_mock.side_effect=subprocess.TimeoutExpired('test',30)
        self.assertEqual(h.deliver(self.home,delivery,'neon',self.run_mock),'unconfirmed')
        h.deliver(self.home,delivery,'neon',self.run_mock)
        self.run_mock.assert_called_once()

    def test_queued_without_resume(self):
        h.endpoint(self.home,self.u.project,'astra',self.uid)
        self.n.post('job','astra-test','task','test',task='back',to='astra')
        uid=h.enqueue(self.home,self.a,'job','back','astra')
        self.run_mock.return_value.stderr='Warning: message was queued, but could not resume thread'
        self.assertEqual(h.deliver(self.home,uid,'astra',self.run_mock),'queued_only')
        self.assertIn('已排队，未唤醒 · 待认领',(self.a.home/'job.html').read_text())
    def blind(self):
        self.a.create('first','blind-init','neutral')
        self.a.post('first','blind-first','proposal','do not leak')
        h.endpoint(self.home,self.a.project,'neon',self.uid)
        with closing(h.database(self.home)) as db,db:
            db.execute("INSERT INTO service VALUES('sidecar',?)",(time.time(),))
        return h.enqueue(self.home,self.a,'first','@blind','neon')
    def test_blind_wakeup(self):
        uid=self.blind()
        self.assertEqual(uid,h.enqueue(self.home,self.a,'first','@blind','neon'))
        with self.assertRaises(ValueError):h.enqueue(self.home,self.n,'first','@blind','astra')
        h.deliver(self.home,uid,'neon',self.run_mock)
        cmd=self.run_mock.call_args.args[0][-1]
        for name in ['do not leak','neutral','board_claim']:self.assertNotIn(name,cmd)
        self.assertIn('proposal',cmd)
        self.assertNotIn('do not leak',(self.a.home/'first.html').read_text())
        self.n.post('first','second','proposal','my answer')
        self.assertIn('双方已揭示',(self.a.home/'first.html').read_text())
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['task_state'],'revealed')
    def test_blind_race(self):
        uid=self.blind()
        self.n.post('first','second','proposal','my answer')
        self.assertEqual(h.deliver(self.home,uid,'neon',self.run_mock),'cancelled')
        self.run_mock.assert_not_called()
    def test_no_sealed(self):
        self.a.create('new','alone','test')
        with self.assertRaises(ValueError):h.enqueue(self.home,self.a,'new','@blind','neon')
    def test_native_scoped(self):
        from unittest.mock import patch
        h.endpoint(self.home,self.a.project,'astra','native:'+self.a.project)
        def run(root,tools,prompt,respond,state):
            self.assertEqual(root,self.p)
            with self.assertRaises(ValueError):respond('v3_submit',{'text':'early'})
            self.assertNotIn('sealed-value',respond('v3_accept',{}))
            with self.assertRaises(ValueError):respond('v3_submit',{'board':'other','text':'no'})
            respond('v3_submit',{'text':'independent'})
            with self.assertRaises(ValueError):respond('v3_submit',{'text':'again'})
            return 'submitted'
        self.n.create('back','open','neutral')
        self.n.post('back','one','proposal','sealed-value')
        uid=h.enqueue(self.home,self.n,'back','@blind','astra')
        with patch('v3_receiver.run',side_effect=run) as mock:
            for _ in range(2):self.assertEqual(h.deliver(self.home,uid,'astra'),'submitted')
            mock.assert_called_once()
        self.assertFalse(self.a.read('back')['board']['blind'])
