"""Offline synthetic tests covering all four V3 capabilities and critical counterexamples."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest import TestCase
from unittest.mock import Mock, patch
import uuid

from v3 import assets, metrics, patch_verify, projects, sandbox
from v3.core import Board
import v3_handoff as h
import v3_receiver as receiver


def _make_git_patch(base_files, new_files):
    """Build a real git diff --binary patch offline in a temp repo."""
    with tempfile.TemporaryDirectory(prefix='v3-mkpatch-') as tmp:
        repo = Path(tmp)
        env = {'PATH': '/usr/bin:/bin', 'HOME': tmp, 'LC_ALL': 'C.UTF-8'}
        subprocess.run(['git', 'init', '-q'], cwd=repo, env=env, check=True)
        for rel, content in base_files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content if isinstance(content, bytes) else content.encode('utf-8'))
        subprocess.run(['git', 'add', '-A'], cwd=repo, env=env, check=True)
        subprocess.run(
            ['git', '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
             'commit', '-q', '-m', 'base'],
            cwd=repo, env=env, check=True,
        )
        for rel in set(base_files) - set(new_files):
            (repo / rel).unlink()
        for rel, content in new_files.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content if isinstance(content, bytes) else content.encode('utf-8'))
        subprocess.run(['git', 'add', '-N', '.'], cwd=repo, env=env, check=True)
        out = subprocess.check_output(['git', 'diff', '--binary', 'HEAD'], cwd=repo, env=env)
        return out.decode('utf-8')


class FileTaskHandoffTests(TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.home = self.root / 'home'
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.u = projects.register(self.home, self.repo)
        self.a = projects.local(self.home, self.repo, 'astra')
        self.n = projects.local(self.home, self.repo, 'neon')
        self.exchange = self.a.root
        self.a.create('b1', 'init', 'file task topic', mode='build', blind=False)
        (self.exchange / 'orig.py').write_text('x = 1\n', encoding='utf-8')
        self.uid = str(uuid.uuid4())
        h.endpoint(self.home, self.a.project, 'neon', self.uid)
        h.heartbeat(self.home)

    def test_file_task_routes_to_main_service_and_blocks_inbox(self):
        # Enable inbox.json for this project
        (self.home / 'inbox.json').write_text(json.dumps({'project': self.a.project}), encoding='utf-8')
        # Normal text task still routes to inbox
        self.a.post('b1', 't-text', 'task', 'plain text', task='text1', to='neon')
        uid_text = h.enqueue(self.home, self.a, 'b1', 'text1', 'neon')
        mock_text = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.assertEqual(h.deliver(self.home, uid_text, 'neon', mock_text), 'submitted')
        self.assertIn('astra_neon_inbox', mock_text.call_args.args[0][-1])

        # Explicit file task MUST route to approval-gated main service astra_neon_board
        self.a.post('b1', 't-file', 'task', 'produce candidate', task='file1', to='neon',
                    paths=['orig.py'], outputs=['cand.py'])
        uid_file = h.enqueue(self.home, self.a, 'b1', 'file1', 'neon')
        mock_file = Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        self.assertEqual(h.deliver(self.home, uid_file, 'neon', mock_file), 'submitted')
        msg = mock_file.call_args.args[0][-1]
        self.assertIn('主服务 astra_neon_board', msg)
        self.assertIn('文件任务交接', msg)

        # Text-only inbox cannot claim declared file task even without passing paths/outputs
        self.n.text_only = True
        with self.assertRaisesRegex(ValueError, '收件入口不能操作文件租约'):
            self.n.claim('b1', 'inbox-try', 'file1')
        self.n.text_only = False

        # Claiming with wrong contract paths fails
        with self.assertRaisesRegex(ValueError, '契约一致'):
            self.n.claim('b1', 'bad-contract', 'file1', paths=['orig.py'], outputs=['other.py'])

        # Claiming with matching contract succeeds and verifies context
        ctx = self.n.context('b1', 'file1')
        self.assertEqual(ctx['file_contract']['baseline_status']['orig.py'], 'unchanged')
        self.assertEqual(ctx['file_contract']['output_status']['cand.py'], 'available')
        lease = self.n.claim('b1', 'good-take', 'file1', paths=['orig.py'], outputs=['cand.py'])
        self.assertEqual(lease['epoch'], 1)

        # Delivering without output artifact fails; delivering with frozen output succeeds
        (self.exchange / 'cand.py').write_text('x = 2\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.n.post('b1', 'no-art', 'deliver', 'forgot file', task='file1', epoch=1)
        res1 = self.n.post('b1', 'ok-deliver', 'deliver', 'done', task='file1', epoch=1, artifacts=['cand.py'])
        res2 = self.n.post('b1', 'ok-deliver', 'deliver', 'done', task='file1', epoch=1, artifacts=['cand.py'])
        self.assertTrue(res2.get('duplicate'))
        self.assertEqual(res1['seq'], res2['seq'])

    def test_baseline_drift_preflight_and_delivery_cancel(self):
        self.a.post('b1', 't-drift', 'task', 'check drift', task='drift1', to='neon',
                    paths=['orig.py'], outputs=['cand.py'])
        # Drift before enqueue -> fail fast
        (self.exchange / 'orig.py').write_text('mutated\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '基线文件已变更'):
            h.enqueue(self.home, self.a, 'b1', 'drift1', 'neon')
        # Restore -> enqueue ok -> drift before deliver -> cancelled without calling agentapi
        (self.exchange / 'orig.py').write_text('x = 1\n', encoding='utf-8')
        uid = h.enqueue(self.home, self.a, 'b1', 'drift1', 'neon')
        (self.exchange / 'orig.py').write_text('mutated2\n', encoding='utf-8')
        mock_run = Mock()
        self.assertEqual(h.deliver(self.home, uid, 'neon', mock_run), 'cancelled')
        mock_run.assert_not_called()
        # Claiming while drifted also fails
        with self.assertRaisesRegex(ValueError, '派发后已变更'):
            self.n.claim('b1', 'claim-drift', 'drift1')

    def test_file_task_rejects_traversal_and_existing_output(self):
        (self.exchange / 'exists.py').write_text('taken\n', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.a.post('b1', 'bad1', 'task', 'x', task='bad1', to='neon', outputs=['../escape.py'])
        with self.assertRaises(ValueError):
            self.a.post('b1', 'bad2', 'task', 'x', task='bad2', to='neon', outputs=['exists.py'])
        with self.assertRaises(ValueError):
            self.a.post('b1', 'bad3', 'task', 'x', task='bad3', to='neon', paths=['missing.py'])

    def test_receiver_controlled_staging_and_abort_cleanup(self):
        self.n.post('b1', 'ft', 'task', 'stage candidate', task='ft1', to='astra',
                    paths=['orig.py'], outputs=['sub/cand.py'])

        # Attempt 1: rejects undeclared path & secret, stages valid file, then times out -> cleans up!
        def fail_run(root, tools, prompt, respond, state):
            self.assertIn('v3_stage_output', [t['name'] for t in tools])
            respond('v3_accept', {})
            with self.assertRaises(ValueError):
                respond('v3_stage_output', {'path': 'other.py', 'content': 'bad'})
            with self.assertRaises(ValueError):
                respond('v3_stage_output', {'path': 'sub/cand.py', 'content': 'api_' + 'key = "sk-' + '1234567890abcdefghij1234"'})
            respond('v3_stage_output', {'path': 'sub/cand.py', 'content': 'x = 42\n'})
            self.assertTrue((self.exchange / 'sub/cand.py').is_file())
            raise TimeoutError('simulated timeout')

        with patch.object(receiver, 'run', fail_run), self.assertRaises(TimeoutError):
            receiver.receive(self.a, {'board': 'b1', 'task': 'ft1', 'id': 'deliv1'}, self.repo)
        # Orphan file must be cleaned up and lease released so epoch 2 can re-claim cleanly
        self.assertFalse((self.exchange / 'sub/cand.py').exists())
        self.assertEqual(h.job(self.a, 'b1', 'ft1')['state'], 'offered')

        # Attempt 2: succeeds cleanly with frozen artifact delivery
        def ok_run(root, tools, prompt, respond, state):
            respond('v3_accept', {})
            with self.assertRaises(ValueError):
                respond('v3_submit', {'text': 'forgot stage'})
            respond('v3_stage_output', {'path': 'sub/cand.py', 'content': 'x = 99\n'})
            respond('v3_submit', {'text': 'delivered candidate'})
            return 'submitted'

        with patch.object(receiver, 'run', ok_run):
            self.assertEqual(receiver.receive(self.a, {'board': 'b1', 'task': 'ft1', 'id': 'deliv2'}, self.repo), 'submitted')
        self.assertEqual(h.job(self.a, 'b1', 'ft1')['state'], 'delivered')
        self.assertEqual((self.exchange / 'sub/cand.py').read_text(encoding='utf-8'), 'x = 99\n')

    def test_file_task_lease_expiry_and_candidate_replaced(self):
        self.a.post('b1', 'exp-t', 'task', 'lease test', task='exp1', to='neon',
                    paths=['orig.py'], outputs=['exp_cand.py'])
        with patch('v3.core.time.time', return_value=2000.0):
            lease1 = self.n.claim('b1', 'exp-take1', 'exp1', paths=['orig.py'], outputs=['exp_cand.py'], ttl=10)
            self.assertEqual(lease1['epoch'], 1)
            # Concurrent readers are allowed; the same output must remain exclusive.
            self.a.post('b1', 'ov-t', 'task', 'overlap', task='ov1', to='neon',
                        paths=['orig.py'], outputs=['exp_cand.py'])
            with self.assertRaisesRegex(ValueError, '其他任务占用'):
                h.enqueue(self.home, self.a, 'b1', 'ov1', 'neon')
        # After lease expiry, epoch 1 deliver is rejected, epoch 2 re-claim succeeds
        with patch('v3.core.time.time', return_value=2015.0):
            (self.exchange / 'exp_cand.py').write_text('stale\n', encoding='utf-8')
            with self.assertRaises(ValueError):
                self.n.post('b1', 'stale-del', 'deliver', 'late', task='exp1', epoch=1, artifacts=['exp_cand.py'])
            (self.exchange / 'exp_cand.py').unlink()
            lease2 = self.n.claim('b1', 'exp-take2', 'exp1', paths=['orig.py'], outputs=['exp_cand.py'], ttl=60)
            self.assertEqual(lease2['epoch'], 2)
            # Candidate created, delivered, then replaced on disk -> verify flags source_changed while snapshot intact
            (self.exchange / 'exp_cand.py').write_text('v2_frozen\n', encoding='utf-8')
            self.n.post('b1', 'ok-del2', 'deliver', 'fresh', task='exp1', epoch=2, artifacts=['exp_cand.py'])
            (self.exchange / 'exp_cand.py').write_text('replaced_after_deliver\n', encoding='utf-8')
            f = self.a.read('b1', verify=True)['events'][-1]['body']['artifacts'][0]['files'][0]
            self.assertTrue(f['verified'] and f['source_changed'])
            self.assertEqual(Path(f['snapshot']).read_text(encoding='utf-8'), 'v2_frozen\n')

    def test_legacy_schema_migrates_safely(self):
        old_root = self.root / 'legacy_proj'
        old_root.mkdir()
        home = self.root / 'legacy_home'
        proj = assets.digest(str(old_root.resolve()).encode())[:24]
        db_path = home / 'projects' / proj / 'board.sqlite'
        db_path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(db_path)) as db:
            db.executescript("""
                CREATE TABLE boards(id TEXT PRIMARY KEY,topic TEXT,mode TEXT,blind INT,created REAL);
                CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT,board TEXT,actor TEXT,kind TEXT,body TEXT,at REAL);
                CREATE TABLE sealed(board TEXT,actor TEXT,body TEXT,PRIMARY KEY(board,actor));
                CREATE TABLE calls(actor TEXT,request TEXT,hash TEXT,result TEXT,PRIMARY KEY(actor,request));
                CREATE TABLE cursors(board TEXT,role TEXT,seen INTEGER,PRIMARY KEY(board,role));
                CREATE TABLE jobs(board TEXT,task TEXT,recipient TEXT,state TEXT,holder TEXT,epoch INTEGER,expires REAL,paths TEXT,base TEXT,PRIMARY KEY(board,task));
                CREATE TABLE choices(board TEXT,version INT,PRIMARY KEY(board));
                INSERT INTO boards VALUES('old','legacy','build',0,100.0);
                INSERT INTO events VALUES(1,'old','astra','created','{"blind":false,"mode":"build"}',100.0);
                INSERT INTO jobs VALUES('old','t0','neon','offered',NULL,0,0,'[]','{}');
            """)
            db.commit()
        b = Board(home, old_root, 'neon')
        data = b.read('old')
        self.assertEqual(data['jobs'][0]['task'], 't0')
        self.assertEqual(data['jobs'][0]['spec'], {})

    def test_legacy_9col_insert_and_concurrent_startup(self):
        import concurrent.futures
        proj_root = self.root / 'compat_proj'
        proj_root.mkdir()
        home = self.root / 'compat_home'
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            boards = list(pool.map(lambda _: Board(home, proj_root, 'astra'), range(8)))
        b = boards[0]
        b.create('c1', 'init', 'compat', blind=False)
        # jobs table MUST remain exactly 9 columns so older/rollback V3 processes can INSERT INTO jobs VALUES(...)
        with closing(b.connect()) as db:
            cols = [row[1] for row in db.execute('PRAGMA table_info(jobs)')]
            self.assertEqual(len(cols), 9)
            self.assertNotIn('spec', cols)
            db.execute("INSERT INTO jobs VALUES(?,?,?,'offered',NULL,0,0,'[]','{}')", ('c1', 'legacy-job', 'neon'))
            db.commit()
        data = b.read('c1')
        self.assertEqual([j['task'] for j in data['jobs']], ['legacy-job'])
        self.assertFalse(data['jobs'][0]['file_task'])


class IsolatedSandboxTests(TestCase):
    def setUp(self):
        self.src_root = Path(__file__).resolve().parent

    def test_manifest_excludes_secrets_and_dirty_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_src = Path(tmp) / 'src'
            fake_src.mkdir()
            (fake_src / 'v3').mkdir()
            (fake_src / 'v3' / '__init__.py').write_text('', encoding='utf-8')
            (fake_src / 'v3' / 'assets.py').write_text('# ok\n', encoding='utf-8')
            (fake_src / '.env').write_text('SECRET=123\n', encoding='utf-8')
            (fake_src / 'dirty_untracked.py').write_text('boom\n', encoding='utf-8')
            dest = Path(tmp) / 'staged'
            info = sandbox.stage_workspace(fake_src, dest)
            self.assertEqual(info['manifest'], ['v3/__init__.py', 'v3/assets.py'])
            self.assertFalse((dest / '.env').exists())
            self.assertFalse((dest / 'dirty_untracked.py').exists())

    def test_isolated_home_and_network_guard_and_zero_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            t_file = Path(tmp) / 'test_iso_probe.py'
            real_home = str(Path.home())
            t_file.write_text(
                'import os, socket, unittest\n'
                'from pathlib import Path\n'
                'import v3\n'
                'class Probe(unittest.TestCase):\n'
                '    def test_env(self):\n'
                f'        self.assertNotEqual(str(Path.home()), {real_home!r})\n'
                '        self.assertEqual(os.environ.get("DUO_CHILD"), "1")\n'
                '        with self.assertRaises(OSError):\n'
                '            socket.create_connection(("1.1.1.1", 80), timeout=1)\n',
                encoding='utf-8',
            )
            rep = sandbox.run_isolated_tests(
                self.src_root,
                overlays={'test_iso_probe.py': t_file},
                unit_modules=['test_iso_probe'],
                include_doctor=False,
                python_exe=sys.executable,
            )
            self.assertEqual(rep['verdict'], 'PASS', rep)
            self.assertEqual(rep['total_tests'], 1)

            # Zero tests must FAIL
            zero = sandbox.run_isolated_tests(
                self.src_root, unit_modules=[], include_doctor=False, python_exe=sys.executable
            )
            self.assertEqual(zero['verdict'], 'FAIL')
            self.assertTrue(zero['zero_tests'])

    def test_missing_mcp_dependency_is_incomplete_not_pass(self):
        fake_diag = {
            'python': sys.executable, 'python_version': '3.12.0', 'prefix': '/tmp',
            'lockfile_sha256': 'abc', 'required_count': 1, 'present_count': 0,
            'missing': ['mcp'], 'version_mismatches': {}, 'mcp_ready': False,
            'can_run_unit': True, 'can_run_doctor': False, 'status': 'missing_deps',
            'offline_hint': 'use --wheelhouse',
        }
        with patch.object(sandbox, 'diagnose_env', return_value=fake_diag):
            rep = sandbox.run_isolated_tests(
                self.src_root, unit_modules=['test_board_v3'], include_doctor=True, python_exe=sys.executable
            )
        self.assertEqual(rep['verdict'], 'INCOMPLETE')
        self.assertEqual(rep['suites']['doctor']['status'], 'missing_dep')

    def test_prepare_offline_venv_no_network_without_wheelhouse(self):
        with tempfile.TemporaryDirectory() as tmp:
            venv_dir = Path(tmp) / 'empty_venv'
            res = sandbox.prepare_offline_venv(venv_dir, self.src_root / 'v3' / 'requirements.lock', base_python=sys.executable)
            self.assertIn(res['status'], ('missing_deps', 'reused'))
            self.assertFalse((venv_dir / 'bin' / 'python').exists())


class PatchVerifyTests(TestCase):
    def test_security_blocks_traversal_symlink_secrets_and_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'base'
            base.mkdir()
            (base / 'v3').mkdir()
            (base / 'v3' / 'core.py').write_text('a = 1\n', encoding='utf-8')

            bad_cases = [
                '--- a/../outside.py\n+++ b/../outside.py\n@@ -1 +1 @@\n-a\n+b\n',
                'diff --git a/link b/link\nnew file mode 120000\n--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+/etc/passwd\n',
                'diff --git a/.env b/.env\nnew file mode 100644\n--- /dev/null\n+++ b/.env\n@@ -0,0 +1 @@\n+X=1\n',
                'diff --git a/v3/core.py b/v3/core.py\n--- a/v3/core.py\n+++ b/v3/core.py\n@@ -1 +1 @@\n-a = 1\n+' + 'api_' + 'key = "sk-' + '1234567890abcdefghij1234"\n',
            ]
            for idx, txt in enumerate(bad_cases):
                p = Path(tmp) / f'bad_{idx}.patch'
                p.write_text(txt, encoding='utf-8')
                res = patch_verify.apply_patch_to_dir(base, p)
                self.assertEqual(res['apply_status'], 'security_blocked', (idx, res))

            # Scope violation
            ok_patch = _make_git_patch({'v3/core.py': 'a = 1\n'}, {'v3/core.py': 'a = 2\n'})
            p_ok = Path(tmp) / 'ok.patch'
            p_ok.write_text(ok_patch, encoding='utf-8')
            res_scope = patch_verify.apply_patch_to_dir(base, p_ok, allowed_scope=['v3/other.py'])
            self.assertEqual(res_scope['apply_status'], 'security_blocked')

    def test_isolated_apply_conflict_syntax_and_chinese_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'base'
            base.mkdir()
            (base / 'v3').mkdir()
            (base / 'V3验收').mkdir()
            (base / 'v3' / 'core.py').write_text('x = 1\n', encoding='utf-8')
            (base / 'V3验收' / '样本.txt').write_text('旧内容\n', encoding='utf-8')

            # Syntax error patch
            syn_p = Path(tmp) / 'syn.patch'
            syn_p.write_text(_make_git_patch({'v3/core.py': 'x = 1\n'}, {'v3/core.py': 'def broken(:\n'}), encoding='utf-8')
            res_syn = patch_verify.apply_patch_isolated(base, syn_p, manifest=['v3/core.py', 'V3验收/样本.txt'])
            self.assertEqual(res_syn['apply_status'], 'syntax_error')
            self.assertEqual((base / 'v3' / 'core.py').read_text(encoding='utf-8'), 'x = 1\n')

            # Chinese filename patch applies cleanly without modifying baseline
            cn_p = Path(tmp) / 'cn.patch'
            cn_p.write_text(_make_git_patch({'V3验收/样本.txt': '旧内容\n'}, {'V3验收/样本.txt': '新内容\n'}), encoding='utf-8')
            res_cn = patch_verify.apply_patch_isolated(base, cn_p, manifest=['v3/core.py', 'V3验收/样本.txt'])
            self.assertEqual(res_cn['apply_status'], 'clean', res_cn)
            self.assertEqual((base / 'V3验收' / '样本.txt').read_text(encoding='utf-8'), '旧内容\n')

    def test_adoption_ratios_ast_scope_and_unattributed_extra_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            base_map = {
                'a.py': 'def fa():\n    return 1\n',
                'b.py': 'def fb(x):\n    y = x + 1\n    return y\n',
                'c.py': 'def fc():\n    return "old"\n',
                'd.py': 'def f1():\n    return True\n\ndef f2():\n    return False\n',
                'e.py': 'EXTRA = 0\n',
            }
            cand_map = dict(base_map)
            cand_map['a.py'] = 'def fa():\n    return 2\n'  # will be adopted_exact
            cand_map['b.py'] = 'def fb(x):\n    y = x + 10\n    z = y * 2\n    return z\n'  # will be adopted_adapted
            cand_map['c.py'] = 'def fc():\n    return "cand"\n'  # will be superseded
            cand_map['d.py'] = 'def f1():\n    return True\n\ndef f2():\n    return True\n'  # will be not_adopted

            final_map = dict(base_map)
            final_map['a.py'] = cand_map['a.py']  # exact match
            final_map['b.py'] = '# shifted header\n\ndef fb(x):\n    # adapted comment\n    y = x + 10\n    z = y * 2\n    return z\n'
            final_map['c.py'] = 'def fc():\n    val = 999\n    return str(val)\n'
            final_map['d.py'] = base_map['d.py']  # NOT adopted even though f1 already has return True!
            final_map['e.py'] = 'EXTRA = 99\n'  # unattributed scope creep!

            base_dir = t / 'base'
            final_dir = t / 'final'
            for d, m in ((base_dir, base_map), (final_dir, final_map)):
                for rel, txt in m.items():
                    p = d / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(txt, encoding='utf-8')
            cand_patch = t / 'neon.patch'
            cand_patch.write_text(_make_git_patch(base_map, cand_map), encoding='utf-8')

            rep = patch_verify.verify_adoption(
                base_dir,
                [{'actor': 'neon', 'patch': cand_patch}],
                final_dir=final_dir,
                manifest=list(base_map.keys()),
            )
            c = rep['candidates'][0]
            self.assertEqual(c['denominator_files'], 4)
            self.assertEqual(c['counts'], {
                'adopted_exact': 1, 'adopted_adapted': 1, 'superseded': 1,
                'not_adopted': 1, 'unverifiable': 0,
            }, c['files'])
            self.assertEqual(c['exact_file_ratio'], 0.25)
            self.assertEqual(c['effective_file_ratio'], 0.5)
            self.assertEqual(rep['unattributed_changes']['extra_files'], ['e.py'])
            self.assertEqual(rep['overall_status'], 'NEEDS_REVIEW')

            # Zero-test receipt must FAIL acceptance
            rep_zero = patch_verify.verify_adoption(
                base_dir,
                [{'actor': 'neon', 'patch': cand_patch}],
                final_dir=final_dir,
                manifest=list(base_map.keys()),
                test_report={
                    'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 0, 'zero_tests': True,
                    'env_fingerprint': {'final_tree_sha256': rep['final_tree_sha256']},
                },
            )
            self.assertEqual(rep_zero['overall_status'], 'FAIL')
            self.assertIn('zero_tests', rep_zero['reasons'])

    def test_receipt_hash_mismatch_untested_and_bound_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            base_dir, final_dir = t / 'base', t / 'final'
            base_dir.mkdir()
            final_dir.mkdir()
            (base_dir / 'demo.py').write_text('a = 1\n', encoding='utf-8')
            (final_dir / 'demo.py').write_text('a = 2\n', encoding='utf-8')

            # 1. Mismatched test_report final_tree_sha256 MUST FAIL
            bad = patch_verify.verify_adoption(
                base_dir, [{'actor': 'neon', 'dir': final_dir}],
                final_dir=final_dir, manifest=['demo.py'],
                test_report={'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 1,
                             'env_fingerprint': {'final_tree_sha256': 'incorrect'}},
            )
            self.assertEqual(bad['overall_status'], 'FAIL')
            self.assertEqual(bad['test_status'], 'FAIL')
            self.assertIn('test_receipt_tree_mismatch', bad['reasons'])
            self.assertFalse(bad['test_receipt']['tree_hash_matched'])

            # 2. Untested (no receipt, run_tests=False) MUST NOT return full PASS
            untested = patch_verify.verify_adoption(
                base_dir, [{'actor': 'neon', 'dir': final_dir}],
                final_dir=final_dir, manifest=['demo.py'],
            )
            self.assertEqual(untested['diff_status'], 'PASS')
            self.assertEqual(untested['test_status'], 'UNTESTED')
            self.assertEqual(untested['overall_status'], 'DIFF_ONLY_PASS')
            self.assertIn('untested', untested['reasons'])

            # 3. Bound valid receipt matching exact final_tree_sha256 returns PASS
            good = patch_verify.verify_adoption(
                base_dir, [{'actor': 'neon', 'dir': final_dir}],
                final_dir=final_dir, manifest=['demo.py'],
                test_report={'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 1, 'zero_tests': False,
                             'env_fingerprint': {'final_tree_sha256': untested['final_tree_sha256']}},
            )
            self.assertEqual(good['overall_status'], 'PASS')
            self.assertEqual(good['test_status'], 'PASS')
            self.assertTrue(good['test_receipt']['tree_hash_matched'])

    def test_final_dir_never_reads_unlisted_private_files_and_flags_explicit_extra(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            base_dir, final_dir, cand_dir = t / 'base', t / 'final', t / 'cand'
            for d in (base_dir, final_dir, cand_dir):
                d.mkdir()
                (d / 'demo.py').write_text('x = 1\n', encoding='utf-8')
            (cand_dir / 'demo.py').write_text('x = 2\n', encoding='utf-8')
            (final_dir / 'demo.py').write_text('x = 2\n', encoding='utf-8')
            (final_dir / 'extra_change.py').write_text('y = 9\n', encoding='utf-8')

            rep_clean = patch_verify.verify_adoption(
                base_dir, [{'actor': 'neon', 'dir': cand_dir}],
                final_dir=final_dir, manifest=['demo.py'], extra_files=['extra_change.py'],
            )
            # Plant private/unlisted files inside final_dir and cand_dir
            for d in (final_dir, cand_dir):
                (d / '.env').write_text('PRIVATE_DATA=1\n', encoding='utf-8')
                (d / 'private').mkdir()
                (d / 'private' / 'notes.txt').write_text('do not read\n', encoding='utf-8')
                (d / 'demo-output').mkdir()
                (d / 'demo-output' / 'out.html').write_text('<p>demo</p>', encoding='utf-8')
                (d / '.collab_exchange').mkdir()
                (d / '.collab_exchange' / 'BOARD.json').write_text('{}', encoding='utf-8')
                (d / 'unlisted_unrelated.txt').write_text('ignore me\n', encoding='utf-8')

            rep_dirty = patch_verify.verify_adoption(
                base_dir, [{'actor': 'neon', 'dir': cand_dir}],
                final_dir=final_dir, manifest=['demo.py'], extra_files=['extra_change.py'],
            )
            self.assertEqual(rep_clean['final_tree_sha256'], rep_dirty['final_tree_sha256'])
            self.assertEqual(rep_dirty['unattributed_changes']['extra_files'], ['extra_change.py'])
            self.assertEqual(rep_dirty['diff_status'], 'NEEDS_REVIEW')
            # tree_hashes also consistently excludes demo-output, .collab_exchange, private, .env
            hashed, _ = sandbox.tree_hashes(final_dir)
            self.assertNotIn('.env', hashed)
            self.assertNotIn('private/notes.txt', hashed)
            self.assertNotIn('demo-output/out.html', hashed)
            self.assertNotIn('.collab_exchange/BOARD.json', hashed)

    def test_newly_added_unlisted_files_run_in_isolated_acceptance(self):
        src_root = Path(__file__).resolve().parent
        mini_manifest = [
            'v3/__init__.py', 'v3/assets.py', 'v3/core.py', 'v3/storage.py', 'v3/tracking.py',
            'v3/sessions.py','v3/listener.py','v3/receipts.py','v3/paging.py','v3/decisions.py', 'v3/memory.py', 'v3/metrics.py', 'v3/sandbox.py', 'v3/patch_verify.py', 'test_board_v3.py',
        ]
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            base_dir = t / 'base'
            sandbox.stage_workspace(src_root, base_dir, manifest=mini_manifest)
            base_map = {rel: (base_dir / rel).read_bytes() for rel in mini_manifest}
            new_map = dict(base_map)
            new_map['v3/custom_extra_mod.py'] = b'VALUE = 777\n'
            new_map['test_custom_extra_mod.py'] = (
                b'import unittest\nfrom v3 import custom_extra_mod\n'
                b'class ExtraTest(unittest.TestCase):\n'
                b'    def test_val(self):\n        self.assertEqual(custom_extra_mod.VALUE, 777)\n'
            )
            p = t / 'add_new.patch'
            p.write_text(_make_git_patch(base_map, new_map), encoding='utf-8')
            rep = patch_verify.verify_adoption(
                base_dir, [{'actor': 'neon', 'patch': p}],
                final_patch=p, manifest=mini_manifest,
                run_tests=True, include_doctor=False, python_exe=sys.executable,
            )
            self.assertEqual(rep['overall_status'], 'PASS', rep)
            self.assertTrue(rep['test_receipt']['tree_hash_matched'])
            # Must include both test_board_v3 (13) and the newly added test_custom_extra_mod (1) = 14
            self.assertEqual(rep['test_receipt']['total_tests'], 14)


class CollaborationMetricsTests(TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.home = self.root / 'home'
        self.p1 = self.root / 'p1'
        self.p2 = self.root / 'p2'
        self.p1.mkdir()
        self.p2.mkdir()
        self.u = projects.register(self.home, self.p1)
        self.a = projects.local(self.home, self.p1, 'astra')
        self.n = projects.local(self.home, self.p1, 'neon')
        self.other = projects.register(self.home, self.p2)

    def test_blind_metrics_zero_leakage(self):
        self.a.create('blind1', 'c1', 'neutral topic', blind=True)
        (self.a.root / 'hidden_doc.txt').write_text('hidden content', encoding='utf-8')
        self.a.post('blind1', 'p1', 'proposal', 'HIDDEN-PROPOSAL-MARKER',
                    artifacts=['hidden_doc.txt'], first=True,
                    usage={'input_tokens': 500, 'output_tokens': 200, 'source': 'client_reported'})
        st = metrics.board_metrics(self.n, 'blind1')
        self.assertTrue(st['blind'])
        self.assertEqual(st['blind_round']['status'], 'blind_in_progress')
        self.assertEqual(st['participants']['astra']['events_by_kind'].get('proposal', 0), 0)
        self.assertEqual(st['participants']['astra']['usage']['status'], 'unknown')
        html = (self.a.home / 'blind1.html').read_text(encoding='utf-8')
        md = (self.a.home / 'blind1.md').read_text(encoding='utf-8')
        for view in (html, md, json.dumps(st, ensure_ascii=False)):
            self.assertNotIn('HIDDEN-PROPOSAL-MARKER', view)
            self.assertNotIn('hidden_doc.txt', view)
            # A random project hash can itself contain the substring 500.
            self.assertNotIn('500', view.replace(self.a.project, 'PROJECT'))
            self.assertNotIn('client_reported', view)
        self.assertIn('盲投进行中', html)

        # Reveal populates stats cleanly
        self.n.post('blind1', 'p2', 'proposal', 'neon independent', first=True)
        st2 = metrics.board_metrics(self.a, 'blind1')
        self.assertFalse(st2['blind'])
        self.assertEqual(st2['participants']['astra']['events_by_kind']['proposal'], 1)
        self.assertEqual(st2['participants']['astra']['usage']['total_tokens'], 700)
        self.assertEqual(st2['participants']['neon']['usage']['status'], 'unknown')

    def test_stage_log_durations_falsification_dedup_and_project_isolation(self):
        with patch('time.time', return_value=1000.0):
            self.a.create('b2', 'init', 'collab', mode='build', blind=False)
            ch = self.n.post('b2', 'ch1', 'challenge', 'found edge case')
            # Duplicate retry must not double count
            self.n.post('b2', 'ch1', 'challenge', 'found edge case')
            (self.a.root / 'base.py').write_text('v = 1\n', encoding='utf-8')
            self.a.post('b2', 't1', 'task', 'fix edge case', task='fix1', to='neon',
                        refs=[ch['seq']], paths=['base.py'], outputs=['fix.py'])
        with patch('time.time', return_value=1030.0):
            self.n.signal('b2', 'fix1', 'read')
            self.n.claim('b2', 'take1', 'fix1', paths=['base.py'], outputs=['fix.py'])
        with patch('time.time', return_value=1090.0):
            (self.a.root / 'fix.py').write_text('v = 2\n', encoding='utf-8')
            report_file = self.a.root / 'test-rep.json'
            report_file.write_text(json.dumps({
                'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 12, 'zero_tests': False,
            }), encoding='utf-8')
            self.n.post('b2', 'del1', 'deliver', 'fixed', task='fix1', epoch=1,
                        artifacts=['fix.py', 'test-rep.json'])
            # Re-attaching the same report in another event must not double count
            self.n.post('b2', 'ev1', 'evidence', 'same report', artifacts=['test-rep.json'])
        with patch('time.time', return_value=1120.0):
            self.a.post('b2', 'ver1', 'verify', 'verified', task='fix1', epoch=1)
            self.u.decide('b2', 'dec1', 'adopt fix', dissent='watch perf', owner='neon', version=0)

        # Add an unfrozen reference report to confirm it is excluded from verified metrics
        unfrozen = self.a.root / 'unfrozen.json'
        unfrozen.write_text(json.dumps({
            'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 99, 'zero_tests': False,
        }), encoding='utf-8')
        with patch.object(assets, 'LARGE', 1), patch.object(assets, 'clone', return_value=False):
            self.n.post('b2', 'ev-ref', 'evidence', 'unfrozen ref', artifacts=['unfrozen.json'])

        # Add a handoff delivery in project 2 to verify project isolation in metrics
        self.other.create('o1', 'oc1', 'other', blind=False)
        o_a = projects.local(self.home, self.p2, 'astra')
        o_a.post('o1', 'ot1', 'task', 'other work', task='otask', to='neon')
        h.endpoint(self.home, o_a.project, 'neon', str(uuid.uuid4()))
        h.heartbeat(self.home)
        h.enqueue(self.home, o_a, 'o1', 'otask', 'neon')

        st = metrics.board_metrics(self.a, 'b2')
        neon = st['participants']['neon']
        self.assertEqual(neon['challenges_raised'], 1)
        self.assertEqual(neon['falsifications_effective'], 0)
        self.assertEqual(neon['issues_resolved'], 0)
        self.assertEqual(neon['wait']['median_s'], 30.0)
        self.assertEqual(neon['work']['median_s'], 60.0)
        self.assertEqual(st['participants']['astra']['verify']['median_s'], 30.0)
        self.assertEqual(st['participants']['user']['decisions_with_dissent'], 1)
        # Deduped frozen report counted once (12), unfrozen reference excluded (not 111!)
        self.assertEqual(neon['verified_test_reports']['pass'], 1)
        self.assertEqual(neon['verified_test_reports']['total_cases'], 12)
        self.assertEqual(st['data_quality']['unverified_reports_excluded'], 1)
        self.assertEqual(neon['usage']['status'], 'unknown')

        # Project 1 metrics must NOT include project 2 handoff deliveries
        proj_st = metrics.project_metrics(self.a)
        self.assertEqual(proj_st['boards_count'], 1)
        self.assertEqual(proj_st['boards'][0]['handoff']['transport_counts'], {})

        # HTML observer page renders collaboration stats table safely
        html = (self.a.home / 'b2.html').read_text(encoding='utf-8')
        self.assertIn('<section class="stats">', html)
        self.assertIn('不按产量打分，保留证伪贡献', html)
        self.assertIn('未知', html)

    def test_contradictory_zero_test_report_and_partial_project_usage(self):
        self.a.create('u1', 'c1', 'board1', blind=False)
        self.a.post('u1', 'm1', 'idea', 'with usage', usage={'input_tokens': 100, 'output_tokens': 50, 'source': 'cli'})
        forged = self.a.root / 'forged.json'
        forged.write_text(json.dumps({
            'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 0, 'zero_tests': True,
        }), encoding='utf-8')
        self.a.post('u1', 'ev1', 'evidence', 'forged zero test', artifacts=['forged.json'],
                    usage={'input_tokens': 10, 'output_tokens': 5, 'source': 'cli'})

        self.a.create('u2', 'c2', 'board2', blind=False)
        self.a.post('u2', 'm2', 'idea', 'without usage')

        st1 = metrics.board_metrics(self.a, 'u1')
        self.assertEqual(st1['participants']['astra']['verified_test_reports']['pass'], 0)
        self.assertEqual(st1['data_quality']['unverified_reports_excluded'], 1)
        self.assertEqual(st1['participants']['astra']['usage']['status'], 'reported')

        proj = metrics.project_metrics(self.a)
        self.assertEqual(proj['participants']['astra']['usage']['status'], 'partial')
        self.assertEqual(proj['participants']['astra']['usage']['total_tokens'], 165)
