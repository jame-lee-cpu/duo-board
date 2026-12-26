from pathlib import Path
import json
import tempfile
from unittest import TestCase
from v3.core import Board
from v3 import holdout,metrics


class Workflow(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.ex=self.root/'exchange'
        self.ex.mkdir()
        self.a,self.n,self.u=[Board(self.root/'data',self.ex,r) for r in ('astra','neon','user')]
        self.a.create('run','start','QA',blind=False)
        self.a.post('run','t','task','write',task='dev',to='neon',outputs=['solution.py'])
        self.n.claim('run','take','dev',outputs=['solution.py'])
        self.suite=self.root/'private.py'
        self.suite.write_text('import unittest,answer\nclass PrivateExample(unittest.TestCase):\n def test_edge(self): self.assertEqual(answer.f(),42)\n')

    def deliver(self):
        (self.ex/'solution.py').write_text('def f():return 42')
        return self.n.post('run','done','deliver','candidate',task='dev',epoch=1,artifacts=['solution.py'])

    def test_sealed_parallel(self):
        r=holdout.seal(self.a,'run','seal','dev',self.suite)
        self.assertTrue(holdout.seal(self.a,'run','seal','dev',self.suite)['duplicate'])
        for data in (self.n.read('run'),self.n.listing(),(self.n.home/'run.html').read_text()):
            self.assertNotIn('PrivateExample',str(data))
            self.assertNotIn('private.py',str(data))
        targets={'solution.py':'answer.py'}
        with self.assertRaises(ValueError):holdout.run(self.a,'run','run','dev',Path.cwd(),targets)
        self.deliver()
        (self.ex/'solution.py').write_text('changed')
        with self.assertRaises(ValueError):holdout.seal(self.a,'run','late','dev',self.suite)
        result=holdout.run(self.a,'run','run','dev',Path.cwd(),targets)
        self.assertEqual(result['verdict'],'pass')
        self.assertEqual(r['commitment'],result['commitment'])
        self.assertNotIn('PrivateExample',str(self.n.read('run')))

    def test_text_job_cannot_be_sealed(self):
        self.a.post('run','text','task','text',task='chat',to='neon')
        with self.assertRaises(ValueError):
            holdout.seal(self.a,'run','bad','chat',self.suite)

    def test_tampering(self):
        with self.assertRaises(ValueError):holdout.seal(self.n,'run','wrong','dev',self.suite)
        r=holdout.seal(self.a,'run','seal','dev',self.suite)
        self.deliver()
        (holdout.vault(self.a)/r['commitment']).write_bytes(b'fake')
        with self.assertRaises(ValueError):holdout.run(self.a,'run','run','dev',Path.cwd(),{'solution.py':'answer.py'})

    def test_unrelated_decision(self):
        self.a.post('run','c','challenge','counterexample')
        self.u.decide('run','unrelated','unrelated')
        self.deliver()
        self.a.post('run','ver','verify','request changes',task='dev',epoch=1,verdict='changes_requested')
        st=metrics.board_metrics(self.a,'run')
        self.assertEqual(st['participants']['astra']['falsifications_effective'],0)
        self.assertEqual(st['task_details'][0]['verdict'],'changes_requested')

    def test_shared_input_distinct_outputs(self):
        (self.ex/'base.py').write_text('x=1')
        for i in ['a','b','c']:
            self.a.post('run','offer'+i,'task','parallel',task=i,to='neon',paths=['base.py'],
                        outputs=['out'+('a' if i=='c' else i)+'.py'])
        for i in ['a','b']:
            self.n.claim('run','take'+i,i)
        with self.assertRaises(ValueError):self.n.claim('run','collision','c')
        (self.ex/'base.py').write_text('x=2')
        with self.assertRaises(ValueError):self.n.post('run','drift','deliver','x',task='b',epoch=1)

    def test_issue_history(self):
        from v3.decisions import issue
        detail=dict(id='I1',version=0)
        i=issue(self.a,'run','open','bug',detail)['seq']
        e=self.n.post('run','ev','evidence','reproduced')['seq']
        update=dict(detail,state='confirmed',refs=[e],version=1)
        with self.assertRaises(ValueError):issue(self.a,'run','self','own',update)
        issue(self.n,'run','confirm','reproduced',update)
        with self.assertRaises(ValueError):issue(self.n,'run','stale','stale',update)
        self.a.post('run','bug','task','fix',task='fix',to='neon',refs=[i])
        self.n.claim('run','repair','fix')
        self.n.post('run','patched','deliver','ok',task='fix',epoch=1)
        v=self.a.post('run','verify','verify','tested',task='fix',epoch=1,verdict='accepted')['seq']
        issue(self.a,'run','fixed','resolved',dict(detail,version=2,state='fixed',refs=[v]))
        st=metrics.board_metrics(self.a,'run')
        self.assertEqual(st['participants']['neon']['issues_resolved'],1)
        self.assertEqual(st['participants']['astra']['falsifications_effective'],1)
        self.assertEqual(st['reviews']['accepted'],1)
        self.assertEqual(len(st['issues']['I1']['history']),3)
        issue(self.a,'run','again','regression',dict(detail,version=3,state='open'))
        self.assertEqual(metrics.board_metrics(self.a,'run')['participants']['neon']['issues_resolved'],0)

    def test_reject_without_holdout_pass(self):
        self.suite.write_text('import unittest\nclass Red(unittest.TestCase):\n def test_fail(self):self.fail("secret example")')
        holdout.seal(self.a,'run','seal','dev',self.suite)
        self.deliver()
        args=dict(task='dev',epoch=1,verdict='accepted')
        with self.assertRaises(ValueError):self.a.post('run','v','verify','wrong',**args)
        r=holdout.run(self.a,'run','red','dev',Path.cwd(),{'solution.py':'answer.py'})
        self.assertEqual(r['verdict'],'fail')
        self.assertNotIn('secret example',str(self.n.read('run')))
        with self.assertRaises(ValueError):self.a.post('run','v','verify','wrong',**args)

    def test_measurements_do_not_stack(self):
        for i,stage in enumerate(('candidate','release','candidate')):
            obj=dict(schema='v3.acceptance_report.v1',final_tree_sha256=str(i)*64,
                     candidates=[dict(actor='neon',counts=dict(adopted_exact=i+1))])
            (self.ex/'receipt.json').write_text(json.dumps(obj))
            self.a.post('run','r'+str(i),'evidence','ok',artifacts=['receipt.json'],edition=stage)
        s=metrics.board_metrics(self.a,'run')
        self.assertEqual(s['adoption_basis'],'release')
        self.assertEqual(s['participants']['neon']['adoption']['adopted_exact'],2)
