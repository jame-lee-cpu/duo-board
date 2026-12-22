import concurrent.futures
import json
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch
from v3.core import Board
from v3 import assets

class Boards(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.p=self.root/'p'
        self.p.mkdir()
        self.a,self.n,self.u=[Board(self.root/'home',self.p,r) for r in ['astra','neon','user']]
        self.a.create('x','start','synthetic',blind=False)
        self.file=self.p/'a.txt'
        self.file.write_text('first')
    def test_idempotency(self):
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            results=list(pool.map(lambda i:self.n.post('x','one','message','one'),range(12)))
        self.assertEqual(len({r['seq'] for r in results}),1)
        with self.assertRaises(ValueError):self.n.post('x','one','message','other')
        self.assertEqual(len(self.a.read('x')['events']),2)
    def test_claim_race(self):
        self.a.post('x','job','task','fix',to='neon',task='job')
        def contend(i):
            try:return self.n.claim('x',str(i),'job')['epoch']
            except ValueError:return None
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(contend,range(8))).count(1),1)
    def test_overlap_and_fencing(self):
        self.n.create('y','start','new',blind=False)
        self.a.post('x','job','task','fix',to='neon',task='a')
        self.n.post('y','job','task','fix',to='astra',task='b')
        with patch('v3.core.time.time',return_value=1000):
            self.n.claim('x','lock','a',paths=['a.txt'],ttl=10)
            with self.assertRaises(ValueError):self.a.claim('y','race','b',paths=['A.txt'])
        with patch('v3.core.time.time',return_value=1011):
            c=self.n.claim('x','again','a',paths=['a.txt'])
            self.assertEqual(c['epoch'],2)
            with self.assertRaises(ValueError):self.n.post('x','late','deliver','late',task='a',epoch=1)
            self.file.write_text('outside')
            with self.assertRaises(ValueError):self.n.post('x','conflict','deliver','late',task='a',epoch=2)
            self.n.claim('x','release','a',action='release',epoch=2)
            self.a.claim('y','free','b',paths=['a.txt'])
    def test_ack(self):
        last=self.n.post('x','m','message','hi')['seq']
        with self.assertRaises(ValueError):self.a.read('x',ack=last)
        self.a.read('x')
        self.a.read('x',ack=last)
        self.assertEqual(self.a.read('x',ack=1)['seen']['astra'],last)
        self.assertEqual(self.n.listing()['boards'][0]['unread'],1)
        with self.assertRaises(ValueError):self.a.read('x',ack=last+1)
    def test_blind(self):
        self.n.create('b','b','neutral')
        self.n.post('b','first','proposal','unrevealed-secret-98',artifacts=['a.txt'])
        for out in [self.a.read('b'),self.a.listing(),(self.a.home/'b.md').read_text(),(self.a.home/'b.html').read_text()]:
            self.assertNotIn('unrevealed-secret-98',str(out))
            self.assertNotIn('a.txt',str(out))
        with self.assertRaises(ValueError):self.n.post('b','repost','proposal','other')
        self.a.post('b','second','proposal','done')
        self.assertEqual(len(self.n.read('b')['events']),3)
    def test_isolation(self):
        other=self.root/'other'
        other.mkdir()
        b=Board(self.root/'home',other,'neon')
        self.assertEqual(b.listing()['boards'],[])
        with self.assertRaises(ValueError):b.read('x')
        (self.p/'link').symlink_to(other)
        (other/'private.txt').write_text('external')
        for name in ['../other/private.txt','link/private.txt','.env','/etc/passwd','credentials.json']:
            with self.assertRaises((ValueError,OSError)):self.a.post('x','p','message','e',artifacts=[name])
    def test_directory_changes(self):
        site=self.p/'site';site.mkdir()
        (site/'index.html').write_text('<script src="https://example.org/t.js"></script>')
        (site/'a.js').write_text('1')
        v1=self.a.post('x','v1','evidence','a',artifacts=['site'])
        (site/'a.js').write_text('2')
        v2=self.a.post('x','v2','evidence','b',artifacts=['site'])
        self.assertNotEqual(v1['versions'],v2['versions'])
        files=self.n.read('x',verify=True)['events'][1]['body']['artifacts'][0]['files']
        self.assertTrue(files[1]['warning'])
        self.assertEqual(Path(files[0]['snapshot']).read_text(),'1')
    def test_large_fallback(self):
        with patch.object(assets,'LARGE',1),patch.object(assets,'clone',return_value=False):
            self.a.post('x','big','message','e',artifacts=['a.txt'])
            self.file.write_text('new')
            f=self.n.read('x',verify=True)['events'][1]['body']['artifacts'][0]['files'][0]
            self.assertEqual(f['status'],'原件已变更')
            self.assertNotIn('snapshot',f)
    def test_decision(self):
        self.a.decide('x','vote','A','B')
        with self.assertRaises(ValueError):self.n.decide('x','other','C')
        self.assertEqual(self.u.decide('x','decision','go','B',version=1)['kind'],'confirmed')
        self.assertIn('confirmed',(self.a.home/'DECISIONS.md').read_text())
    def test_injection(self):
        self.a.post('x','q','idea','<script>alert(1)</script>')
        self.assertNotIn('<script>alert(1)',(self.a.home/'x.html').read_text())
        self.assertEqual(sqlite3.connect(self.a.database).execute('pragma journal_mode').fetchone()[0],'wal')

    def test_restore(self):
        from v3.storage import restore
        result=self.a.post('x','backup','evidence','register',artifacts=['a.txt'])
        self.file.write_text('new')
        dest=self.root/'out'
        restore(self.n,'x',result['versions'][0],dest)
        self.assertEqual((dest/'a.txt').read_text(),'first')
        with self.assertRaises(ValueError):restore(self.n,'x',result['versions'][0],dest)
        self.assertEqual(self.file.read_text(),'new')

    def test_rolling(self):
        from v3.storage import report
        with patch.object(assets,'LARGE',1),patch.object(assets,'clone',return_value=False):
            self.a.post('x','ref','evidence','ref',artifacts=['a.txt'])
            self.assertEqual(report(self.a)['versions'][0]['state'],'unfrozen')
        for i in range(5):
            self.file.write_text(str(i)*4)
            self.a.post('x','k'+str(i),'evidence','sample',artifacts=['a.txt'],pin=i==0)
        with patch.object(assets,'LARGE',1):
            r=report(self.n)
            self.assertEqual(len(r['review_only']),1)
            self.assertEqual(r['files'],5)

    def test_actual_clone_path(self):
        with patch.object(assets,'LARGE',1):
            self.a.post('x','clone','evidence','sample',artifacts=['a.txt'],pin=True)
            self.file.write_text('changed')
            f=self.n.read('x',verify=True)['events'][-1]['body']['artifacts'][0]['files'][0]
            self.assertTrue(f['verified'])
            self.assertEqual(Path(f['snapshot']).read_text(),'first')
