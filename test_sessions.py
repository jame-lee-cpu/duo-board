"""Exercise the dispatcher without contacting a model or an existing desktop conversation."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock,patch
import uuid

import v3_handoff as h
from v3 import sessions,projects,listener,tracking


class Sessions(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        self.repo=root/'工作 区'
        self.home=root/'local'
        self.config=root/'config'
        self.repo.mkdir()
        self.config.mkdir()
        projects.register(self.home,self.repo)
        self.a=projects.local(self.home,self.repo,'astra')
        self.n=projects.local(self.home,self.repo,'neon')
        self.a.create('demo','start','neutral',blind=False)
        self.a.post('demo','send','task','question',task='one',to='neon')
        self.sid=str(uuid.uuid4())
        self.created=str(uuid.uuid4())

    def bind(self):
        h.endpoint(self.home,self.a.project,'neon',self.sid)
        h.heartbeat(self.home)

    def queue(self,task='one'):
        return h.enqueue(self.home,self.a,'demo',task,'neon',auto=True)

    def project_file(self,path,git=False):
        uid=str(uuid.uuid4())
        ref={'folderUri':path.as_uri()}
        if git:ref={'gitFolder':ref}
        (self.config/(uid+'.json')).write_text(json.dumps(
            dict(id=uid,name=self.repo.name,projectResources=dict(resources=[ref]))))
        return uid

    def finish(self,task):
        lease=self.n.claim('demo',task+'-take',task)
        self.n.post('demo',task+'-deliver','deliver','ok',task=task,epoch=lease['epoch'])
        result=dict(status='SUCCESS',conversation_id=self.created,usage={'total_tokens':5})
        return SimpleNamespace(returncode=0,stderr='',stdout=json.dumps(dict(event='result',result=result)))

    def test_same_name_is_not_identity(self):
        other=self.home/self.repo.name
        other.mkdir()
        self.project_file(other)
        self.assertEqual(sessions.project_args(self.repo,self.config),['--new-project'])
        uid=self.project_file(self.repo,True)
        self.assertEqual(sessions.project_args(self.repo,self.config),['--project',uid])
        self.project_file(self.repo)
        self.assertEqual(sessions.project_args(self.repo,self.config),['--new-project'])

    def test_missing_binding_and_reuse(self):
        uid=self.queue()
        def first(args,**opts):
            self.assertEqual(opts['cwd'],self.repo)
            self.assertIn('--new-project',args)
            self.assertIn('--sandbox',args)
            self.assertNotIn('--conversation',args)
            return self.finish('one')
        with patch.object(sessions,'project_args',return_value=['--new-project']):
            self.assertEqual(h.deliver(self.home,uid,'neon',first),'submitted')
        self.assertEqual(h.show(self.home,self.a)['created_sessions'][0]['conversation'],self.created)
        self.a.post('demo','next','task','next',task='two',to='neon')
        def second(args,**opts):
            self.assertEqual(args[args.index('--conversation')+1],self.created)
            self.assertEqual(opts['cwd'],self.repo)
            return self.finish('two')
        self.assertEqual(h.deliver(self.home,self.queue('two'),'neon',second),'submitted')

    def test_missing_desktop_single_fallback(self):
        self.bind()
        uid=self.queue()
        calls=[]
        def execute(args,**opts):
            calls.append(args)
            if args[0]=='agentapi':return SimpleNamespace(returncode=1,stderr='Conversation not found')
            self.assertEqual(opts['cwd'],self.repo)
            return self.finish('one')
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(lambda _:h.deliver(self.home,uid,'neon',execute),range(8)))
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0][2],self.sid)
        record=h.show(self.home,self.a)['deliveries'][0]
        self.assertEqual((record['route'],record['session_reason'],record['receipt']),
                         ('agy','conversation_missing','complete'))

    def test_explicit_unbind(self):
        with closing(h.database(self.home)) as db,db:
            db.execute("INSERT INTO auto_blocked VALUES(?,'neon')",(self.a.project,))
        with self.assertRaises(ValueError):self.queue()

    def test_missing_astra(self):
        self.n.post('demo','back','task','ask',task='test',to='astra')
        uid=h.enqueue(self.home,self.a,'demo','test','astra',auto=True)
        def answer(board,d,root):
            self.assertTrue(board.save_session)
            self.assertEqual(root,self.repo)
            board.created_session=self.created
            return 'submitted'
        with patch('v3_receiver.receive',side_effect=answer):
            self.assertEqual(h.deliver(self.home,uid,'astra'),'submitted')
        self.assertEqual(h.show(self.home,self.a)['created_sessions'][0]['conversation'],self.created)

    def test_bare_heartbeat_and_orphan_cannot_send(self):
        self.bind()
        for parent in (1,):
            with closing(h.database(self.home)) as db,db:db.execute('UPDATE listener_owner SET parent=?',(parent,))
            self.assertFalse(h.health(self.home,self.a)['sidecar_live'])
            with self.assertRaises(ValueError):self.queue()
        with closing(h.database(self.home)) as db,db:db.execute('DELETE FROM listener_owner')
        self.assertEqual(h.health(self.home,self.a)['listener']['reason'],'no_owner')
        with self.assertRaises(ValueError):self.queue()

    def test_release_mismatch(self):
        self.bind()
        with closing(h.database(self.home)) as db,db:
            db.execute("INSERT INTO listener_target VALUES(1,'other')")
        self.assertEqual(h.health(self.home,self.a)['listener']['reason'],'old_version')
        with self.assertRaises(ValueError):self.queue()

    def test_uncertain_no_model_retry(self):
        self.bind()
        uid=self.queue()
        execute=Mock(return_value=SimpleNamespace(returncode=1,stderr='connection EOF'))
        self.assertEqual(h.deliver(self.home,uid,'neon',execute),'unconfirmed')
        execute.assert_called_once()
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['receipt'],'awaiting')
        self.n.signal('demo','one','read',delivery=uid)
        r=tracking.records(self.a,'demo')[0]
        self.assertEqual((r['transport'],r['receipt'],r['hint']),('unconfirmed','received',''))

    def test_no_guessing(self):
        for error in ('conversation not found: permission denied','404','connection not found',
                      'session failed','network timeout', 'failed to read file: no such file'):
            self.assertFalse(sessions.missing(SimpleNamespace(returncode=1,stderr=error),'desktop'))
        self.assertFalse(sessions.missing(SimpleNamespace(returncode=0,stderr='conversation not found'),'desktop'))

    def test_warning_is_not_delivery_failure(self):
        self.bind()
        fn=Mock(return_value=SimpleNamespace(returncode=0,stderr='warning: update available'))
        self.assertEqual(h.deliver(self.home,self.queue(),'neon',fn),'submitted')
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['receipt'],'awaiting')

    def test_missing_file_session_uses_project_and_declared_candidate(self):
        self.a.post('demo','file','task','draft',task='f',to='neon',outputs=['candidate.md'])
        def run(args,**options):
            self.assertEqual(options['cwd'],self.repo)
            self.assertNotIn('accept-edits',args)
            rules=json.loads(args[args.index('--settings')+1])['permissions']['allow']
            self.assertEqual([r for r in rules if r.startswith('write_file(')],
                             ['write_file('+str(self.a.root/'candidate.md')+')'])
            return SimpleNamespace(returncode=1,stderr='EOF',stdout='')
        self.assertEqual(h.deliver(self.home,self.queue('f'),'neon',run),'unconfirmed')

    def test_missing_binding_duplicate(self):
        first=self.queue()
        self.assertEqual(self.queue(),first)
        self.bind()
        fn=Mock()
        self.assertEqual(h.deliver(self.home,first,'neon',fn),'cancelled')
        fn.assert_not_called()

    def test_public_root_ping_selects_exact_project_id(self):
        target=self.project_file(self.repo)
        original=sessions.project_args
        def run(args,**options):
            self.assertEqual(args[args.index('--project')+1],target)
            self.assertNotIn('--new-project',args)
            return self.finish('one')
        with patch.object(sessions,'project_args',side_effect=lambda p:original(p,self.config)):
            self.assertEqual(h.deliver(self.home,self.queue(),'neon',run),'submitted')

    def test_auto_wake_starts_one_worker_and_requires_no_initial_turn(self):
        with patch.dict(os.environ,DUO_CHILD=''),patch.object(h,'HOME',self.home),patch.object(h.subprocess,'Popen') as launch:
            receipt=h.wake(self.home,self.a,'demo','one','neon')
        self.assertTrue(receipt['auto_create'])
        self.assertEqual(receipt['route'],'agy')
        launch.assert_called_once()
        self.assertIn(receipt['id'],launch.call_args.args[0])
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['state'],'cli_pending')

    def test_deleted_queue_routes_to_project(self):
        h.endpoint(self.home,self.a.project,'astra',self.sid)
        self.n.post('demo','new-task','task','check',task='back',to='astra')
        uid=h.enqueue(self.home,self.n,'demo','back','astra')
        proc=Mock(return_value=SimpleNamespace(returncode=1,stderr='no rollout found for thread id'))
        with patch('v3_receiver.receive',return_value='submitted') as receiver:
            h.deliver(self.home,uid,'astra',proc)
            receiver.assert_called_once()
            self.assertEqual(receiver.call_args.args[-1],self.repo)
        self.assertEqual(h.show(self.home,self.a)['deliveries'][0]['route'],'codex')
