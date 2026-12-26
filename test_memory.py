"""Offline unit tests for project-scoped curated memory (v3/memory.py)."""
from __future__ import annotations

import concurrent.futures
from contextlib import closing
import os
from pathlib import Path
import tempfile
from unittest import TestCase

from v3 import assets, core, memory, projects, tracking
from v3.core import Board


def _build_cred_samples() -> list[str]:
    return [
        'sk-' + '1234567890' + 'abcdefghij1234',
        'ghp_' + '1234567890' + 'abcdefghij1234',
        'api_' + 'key' + ' = "demo_val_9999"',
        'tok' + 'en' + '=' + 'abcd1234',
        'pass' + 'word' + ':' + 'hunter22',
        '-----BEGIN ' + 'RSA PRIVATE KEY-----\nMIIEowIBAAK',
        'Bea' + 'rer ' + 'eyJhbGciOiJIUzI1NiJ9.payload123456',
    ]


class MemoryModuleTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / 'home'
        self.repo1 = self.base / 'repo1'
        self.repo2 = self.base / 'repo2'
        self.repo1.mkdir()
        self.repo2.mkdir()
        self.user = projects.register(self.home, self.repo1)
        self.astra = projects.local(self.home, self.repo1, 'astra')
        self.neon = projects.local(self.home, self.repo1, 'neon')
        self.other_user = projects.register(self.home, self.repo2)
        self.other_astra = projects.local(self.home, self.repo2, 'astra')
        self.exchange = self.astra.root

        with closing(self.user.connect()) as db:
            db.executescript(memory.SCHEMA)
        with closing(self.other_user.connect()) as db:
            db.executescript(memory.SCHEMA)

        self.astra.create('b1', 'init-b1', 'memory test board 1', mode='build', blind=False)
        self.ev1 = self.astra.post('b1', 'm1', 'idea', 'keep jobs table at 9 columns for rollback compatibility')
        self.ev2 = self.neon.post('b1', 'm2', 'evidence', 'verified 9-column jobs insert works')
        self.astra.create('b2', 'init-b2', 'memory test board 2', mode='build', blind=False)
        self.ev_b2 = self.astra.post('b2', 'm-b2', 'idea', 'board 2 discussion')

        (self.exchange / 'guide.md').write_text('# Project Guide\nKeep jobs at 9 columns.\n', encoding='utf-8')
        (self.exchange / 'rules.py').write_text('JOBS_COLUMNS = 9\n', encoding='utf-8')

    def test_schema_idempotent_and_core_concat_compatible(self):
        proj = self.base / 'fresh_proj'
        proj.mkdir()
        b = Board(self.home, proj, 'user')
        with closing(b.connect()) as db:
            db.executescript(core.SCHEMA + tracking.SCHEMA + memory.SCHEMA)
            db.executescript(memory.SCHEMA)
            cols = [row[1] for row in db.execute('PRAGMA table_info(jobs)')]
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(len(cols), 9)
        self.assertIn('memory_entries', tables)
        self.assertIn('memory_reuses', tables)

    def test_full_lifecycle_propose_approve_recall_reuse_retire(self):
        p = memory.write(self.neon, 'b1', 'mem-p1', {
            'action': 'propose',
            'id': 'jobs-9col',
            'version': 0,
            'scope': 'v3/core.py',
            'text': 'jobs 表必须保持 9 列以兼容旧版本 V3 进程回滚。',
            'refs': [self.ev1['seq'], self.ev2['seq']],
            'anchors': ['guide.md', 'rules.py'],
        })
        self.assertEqual(p['version'], 1)
        self.assertEqual(p['status'], 'proposed')
        self.assertEqual(p['anchors'], ['guide.md', 'rules.py'])
        self.assertFalse(p['stale'])
        self.assertNotIn('warning', p)

        # Unapproved proposal must not appear in default recall or allow reuse
        self.assertEqual(memory.recall(self.astra, 'b1', '9 列'), [])
        with self.assertRaisesRegex(ValueError, '已批准'):
            memory.write(self.astra, 'b1', 'mem-reuse-early', {
                'action': 'reuse',
                'id': 'jobs-9col',
                'version': 1,
                'text': 'too early',
            })

        # User approves
        a = memory.write(self.user, 'b1', 'mem-a1', {
            'action': 'approve',
            'id': 'jobs-9col',
            'version': 1,
            'text': '已确认作为项目长期红线',
        })
        self.assertEqual(a['version'], 2)
        self.assertEqual(a['status'], 'approved')
        self.assertEqual(a['approver'], 'user')

        # Recalled on another board in the same project
        recalled = memory.recall(self.astra, 'b2', 'jobs')
        self.assertEqual(len(recalled), 1)
        item = recalled[0]
        self.assertEqual(item['id'], 'jobs-9col')
        self.assertEqual(item['source_board'], 'b1')
        self.assertEqual(item['refs'], [self.ev1['seq'], self.ev2['seq']])
        self.assertEqual(item['anchors'], ['guide.md', 'rules.py'])
        self.assertFalse(item['stale'])
        self.assertEqual(item['freshness'], 'current')
        self.assertEqual(item['trust'], 'project_memory_data_only')

        # Model records reuse on board b2
        r = memory.write(self.astra, 'b2', 'mem-r1', {
            'action': 'reuse',
            'id': 'jobs-9col',
            'version': 2,
            'text': '在 b2 中沿用 9 列约束，新增独立表',
        })
        self.assertEqual(r['version'], 3)
        self.assertEqual(r['status'], 'approved')
        self.assertEqual(r['reuse_count'], 1)
        recalled2 = memory.recall(self.neon, 'b2', 'jobs-9col')
        self.assertEqual(recalled2[0]['reuse_count'], 1)
        self.assertEqual(len(recalled2[0]['reuses']), 1)
        self.assertEqual(recalled2[0]['reuses'][0]['board'], 'b2')
        self.assertEqual(recalled2[0]['reuses'][0]['actor'], 'astra')

        # User retires entry
        ret = memory.write(self.user, 'b2', 'mem-ret1', {
            'action': 'retire',
            'id': 'jobs-9col',
            'version': 3,
            'text': '架构升级后已废弃旧限制',
        })
        self.assertEqual(ret['version'], 4)
        self.assertEqual(ret['status'], 'retired')

        # Retired entry must not appear in default recall or allow reuse/retire/approve
        self.assertEqual(memory.recall(self.astra, 'b1', 'jobs'), [])
        self.assertEqual(memory.recall(self.astra, 'b2', ''), [])
        with self.assertRaisesRegex(ValueError, '已批准'):
            memory.write(self.neon, 'b2', 'mem-r-after-retire', {
                'action': 'reuse',
                'id': 'jobs-9col',
                'version': 4,
                'text': 'cannot reuse retired',
            })
        with self.assertRaisesRegex(ValueError, '已停用'):
            memory.write(self.user, 'b2', 'mem-ret-twice', {
                'action': 'retire',
                'id': 'jobs-9col',
                'version': 4,
                'text': 'already retired',
            })
        with self.assertRaisesRegex(ValueError, '待审提议'):
            memory.write(self.user, 'b2', 'mem-app-retired', {
                'action': 'approve',
                'id': 'jobs-9col',
                'version': 4,
                'text': 'cannot re-approve',
            })

        # Verify events were logged via board.log
        kinds = [e['kind'] for e in self.astra.read('b1')['events']] + [e['kind'] for e in self.astra.read('b2')['events']]
        for expected_kind in ('memory_propose', 'memory_approve', 'memory_reuse', 'memory_retire'):
            self.assertIn(expected_kind, kinds)

    def test_role_permissions_only_user_approves_and_retires(self):
        memory.write(self.astra, 'b1', 'perm-p1', {
            'action': 'propose',
            'id': 'perm-rule',
            'version': 0,
            'scope': 'v3/server.py',
            'text': 'Inbox endpoint keeps minimal tool surface.',
            'refs': [self.ev1['seq']],
        })
        for model_board, req in ((self.astra, 'perm-a-a'), (self.neon, 'perm-a-n')):
            with self.assertRaisesRegex(ValueError, '仅用户'):
                memory.write(model_board, 'b1', req, {
                    'action': 'approve',
                    'id': 'perm-rule',
                    'version': 1,
                    'text': 'unauthorized approve',
                })
        memory.write(self.user, 'b1', 'perm-a-u', {
            'action': 'approve',
            'id': 'perm-rule',
            'version': 1,
            'text': 'approved by user',
        })
        for model_board, req in ((self.astra, 'perm-r-a'), (self.neon, 'perm-r-n')):
            with self.assertRaisesRegex(ValueError, '仅用户'):
                memory.write(model_board, 'b1', req, {
                    'action': 'retire',
                    'id': 'perm-rule',
                    'version': 2,
                    'text': 'unauthorized retire',
                })

    def test_blind_and_text_only_rejected(self):
        # Seed an approved memory on b1
        memory.write(self.neon, 'b1', 'seed-p', {
            'action': 'propose',
            'id': 'seed-1',
            'version': 0,
            'scope': 'global',
            'text': 'always keep snapshots immutable',
            'refs': [self.ev1['seq']],
        })
        memory.write(self.user, 'b1', 'seed-a', {
            'action': 'approve',
            'id': 'seed-1',
            'version': 1,
            'text': 'confirmed',
        })

        # Create a blind board
        self.astra.create('blind1', 'init-blind', 'independent round', mode='brainstorm', blind=True)
        with self.assertRaisesRegex(ValueError, '盲投'):
            memory.recall(self.neon, 'blind1', 'immutable')
        with self.assertRaisesRegex(ValueError, '盲投'):
            memory.write(self.neon, 'blind1', 'blind-w', {
                'action': 'propose',
                'id': 'blind-mem',
                'version': 0,
                'scope': 'global',
                'text': 'should fail during blind',
                'refs': [1],
            })
        with self.assertRaisesRegex(ValueError, '盲投'):
            memory.write(self.neon, 'blind1', 'blind-reuse', {
                'action': 'reuse',
                'id': 'seed-1',
                'version': 2,
                'text': 'should fail during blind',
            })

        # Reveal blind1 -> recall works again
        self.astra.post('blind1', 'bp1', 'proposal', 'astra view', first=True)
        self.neon.post('blind1', 'bp2', 'proposal', 'neon view', first=True)
        self.assertEqual([x['id'] for x in memory.recall(self.neon, 'blind1', 'immutable')], ['seed-1'])

        # text_only inbox must reject both recall and write (even idempotent replay)
        self.neon.text_only = True
        try:
            with self.assertRaisesRegex(ValueError, '收件入口'):
                memory.recall(self.neon, 'b1', 'immutable')
            with self.assertRaisesRegex(ValueError, '收件入口'):
                memory.write(self.neon, 'b1', 'seed-p', {
                    'action': 'propose',
                    'id': 'seed-1',
                    'version': 0,
                    'scope': 'global',
                    'text': 'always keep snapshots immutable',
                    'refs': [self.ev1['seq']],
                })
        finally:
            self.neon.text_only = False

    def test_secrets_rejected_in_text_scope_reason_and_anchors(self):
        for idx, sample in enumerate(_build_cred_samples()):
            with self.assertRaisesRegex(ValueError, '凭证'):
                memory.write(self.neon, 'b1', f'sec-text-{idx}', {
                    'action': 'propose',
                    'id': f'sec-t-{idx}',
                    'version': 0,
                    'scope': 'v3/core.py',
                    'text': f'note with {sample}',
                    'refs': [self.ev1['seq']],
                })
            with self.assertRaisesRegex(ValueError, '凭证'):
                memory.write(self.neon, 'b1', f'sec-scope-{idx}', {
                    'action': 'propose',
                    'id': f'sec-s-{idx}',
                    'version': 0,
                    'scope': sample,
                    'text': 'clean text',
                    'refs': [self.ev1['seq']],
                })

        # Secret inside anchor file must also be rejected
        leak_file = self.exchange / 'leak_note.txt'
        leak_file.write_text('config ' + _build_cred_samples()[0] + '\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '凭证'):
            memory.write(self.neon, 'b1', 'sec-anchor', {
                'action': 'propose',
                'id': 'sec-a-1',
                'version': 0,
                'scope': 'docs',
                'text': 'clean text',
                'refs': [self.ev1['seq']],
                'anchors': ['leak_note.txt'],
            })

        # Secret in approve reason rejected
        memory.write(self.neon, 'b1', 'sec-clean-p', {
            'action': 'propose',
            'id': 'sec-clean',
            'version': 0,
            'scope': 'docs',
            'text': 'clean entry',
            'refs': [self.ev1['seq']],
        })
        with self.assertRaisesRegex(ValueError, '凭证'):
            memory.write(self.user, 'b1', 'sec-clean-a', {
                'action': 'approve',
                'id': 'sec-clean',
                'version': 1,
                'text': 'approved with ' + _build_cred_samples()[2],
            })

        # Source files themselves must pass assets.scan_secrets cleanly
        root_dir = Path(__file__).resolve().parent
        assets.scan_secrets((root_dir / 'v3' / 'memory.py').read_bytes(), 'v3/memory.py')
        assets.scan_secrets((root_dir / 'test_memory.py').read_bytes(), 'test_memory.py')

    def test_invalid_anchors_and_staleness_hint(self):
        (self.exchange / 'subdir').mkdir()
        (self.exchange / 'subdir' / 'inner.txt').write_text('ok\n', encoding='utf-8')
        (self.exchange / 'link.py').symlink_to(self.exchange / 'rules.py')
        os.link(self.exchange / 'rules.py', self.exchange / 'hardlink.py')
        (self.exchange / '.env').write_text('MODE=dev\n', encoding='utf-8')
        (self.exchange / 'private').mkdir()
        (self.exchange / 'private' / 'p.txt').write_text('private\n', encoding='utf-8')
        (self.exchange / 'clean_anchor.py').write_text('VAL = 1\n', encoding='utf-8')

        bad_anchors = [
            ['missing.py'],
            ['../outside.py'],
            ['/etc/hosts'],
            ['subdir'],
            ['link.py'],
            ['hardlink.py'],
            ['.env'],
            ['private/p.txt'],
            ['BOARD.json'],
            ['clean_anchor.py', 'clean_anchor.py'],
        ]
        for idx, bad in enumerate(bad_anchors):
            with self.assertRaises(ValueError, msg=f'should reject {bad}'):
                memory.write(self.neon, 'b1', f'bad-anc-{idx}', {
                    'action': 'propose',
                    'id': f'bad-a-{idx}',
                    'version': 0,
                    'scope': 'v3',
                    'text': 'test bad anchor',
                    'refs': [self.ev1['seq']],
                    'anchors': bad,
                })

        # Anchor changes before approval -> approve rejected; revising draft allows approval
        memory.write(self.neon, 'b1', 'drift-p1', {
            'action': 'propose',
            'id': 'drift-item',
            'version': 0,
            'scope': 'v3',
            'text': 'VAL must stay positive',
            'refs': [self.ev1['seq']],
            'anchors': ['clean_anchor.py'],
        })
        (self.exchange / 'clean_anchor.py').write_text('VAL = 2\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '锚点已变更或失效'):
            memory.write(self.user, 'b1', 'drift-a-fail', {
                'action': 'approve',
                'id': 'drift-item',
                'version': 1,
                'text': 'approve drifted draft',
            })
        p2 = memory.write(self.neon, 'b1', 'drift-p2', {
            'action': 'propose',
            'id': 'drift-item',
            'version': 1,
            'scope': 'v3',
            'text': 'VAL must stay positive (updated for VAL=2)',
            'refs': [self.ev1['seq']],
            'anchors': ['clean_anchor.py'],
        })
        self.assertEqual(p2['version'], 2)
        a = memory.write(self.user, 'b1', 'drift-a-ok', {
            'action': 'approve',
            'id': 'drift-item',
            'version': 2,
            'text': 'approved on updated anchor',
        })
        self.assertEqual(a['version'], 3)

        # Anchor modified AFTER approval -> recall returns entry with staleness hint
        (self.exchange / 'clean_anchor.py').write_text('VAL = 3\n', encoding='utf-8')
        items = memory.recall(self.astra, 'b1', 'VAL', include_stale=True)
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]['stale'])
        self.assertEqual(items[0]['freshness'], 'drifted')
        self.assertEqual(items[0]['stale_anchors'], ['clean_anchor.py'])
        self.assertEqual(items[0]['anchor_details'][0]['status'], 'drifted')
        self.assertIn('clean_anchor.py', items[0]['hint'])
        self.assertEqual(items[0]['hint'], items[0]['warning'])

        self.assertFalse(memory.recall(self.astra, 'b1', 'VAL'))
        with self.assertRaisesRegex(ValueError, '锚点已变化'):
            memory.write(self.neon,'b1','stale-reuse',dict(action='reuse',id=items[0]['id'],
                         version=items[0]['version'],text='stale reuse'))
        # Optional include_stale=False excludes drifted items
        self.assertEqual(memory.recall(self.astra, 'b1', 'VAL', include_stale=False), [])

        # Anchor deleted AFTER approval -> status='missing'
        (self.exchange / 'clean_anchor.py').unlink()
        items_missing = memory.recall(self.astra, 'b1', 'VAL', include_stale=True)
        self.assertTrue(items_missing[0]['stale'])
        self.assertEqual(items_missing[0]['anchor_details'][0]['status'], 'missing')

    def test_refs_validation_same_board_only(self):
        invalid_refs = [[], '1', [0], [-1], [True], [99999], [self.ev_b2['seq']]]
        for idx, bad in enumerate(invalid_refs):
            with self.assertRaises(ValueError, msg=f'should reject refs={bad!r}'):
                memory.write(self.neon, 'b1', f'bad-ref-{idx}', {
                    'action': 'propose',
                    'id': f'bad-r-{idx}',
                    'version': 0,
                    'scope': 'v3',
                    'text': 'bad refs',
                    'refs': bad,
                })

    def test_idempotency_and_concurrency_conflicts(self):
        entry = {
            'action': 'propose',
            'id': 'idem-1',
            'version': 0,
            'scope': 'v3/core.py',
            'text': 'use BEGIN IMMEDIATE for serialized writes',
            'refs': [self.ev1['seq']],
        }
        r1 = memory.write(self.astra, 'b1', 'req-idem-1', entry)
        r2 = memory.write(self.astra, 'b1', 'req-idem-1', entry)
        self.assertTrue(r2.get('duplicate'))
        self.assertEqual(r1['seq'], r2['seq'])
        self.assertEqual(r1['version'], r2['version'])

        # Same request_id with modified payload must fail
        diff_entry = dict(entry, text='different text')
        with self.assertRaisesRegex(ValueError, '不同操作'):
            memory.write(self.astra, 'b1', 'req-idem-1', diff_entry)

        # Stale version conflict
        with self.assertRaisesRegex(ValueError, '版本冲突'):
            memory.write(self.neon, 'b1', 'req-stale-0', dict(entry, version=0))

        # Multi-threaded race on initial propose (same id, version=0, distinct request_ids)
        def do_propose(idx):
            actor_board = projects.local(self.home, self.repo1, 'astra' if idx % 2 == 0 else 'neon')
            return memory.write(actor_board, 'b1', f'race-p-{idx}', {
                'action': 'propose',
                'id': 'race-id',
                'version': 0,
                'scope': 'concurrency',
                'text': f'proposal {idx}',
                'refs': [self.ev1['seq']],
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(do_propose, i) for i in range(4)]
            ok, errs = [], []
            for f in futs:
                try:
                    ok.append(f.result())
                except ValueError as exc:
                    errs.append(str(exc))
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(errs), 3)

        # Approve race-id, then race reuse vs retire at version=2
        memory.write(self.user, 'b1', 'race-approve', {
            'action': 'approve',
            'id': 'race-id',
            'version': 1,
            'text': 'approve race-id',
        })

        def do_reuse():
            b = projects.local(self.home, self.repo1, 'neon')
            return memory.write(b, 'b1', 'race-reuse', {
                'action': 'reuse',
                'id': 'race-id',
                'version': 2,
                'text': 'reused concurrently',
            })

        def do_retire():
            b = projects.local(self.home, self.repo1, 'user')
            return memory.write(b, 'b1', 'race-retire', {
                'action': 'retire',
                'id': 'race-id',
                'version': 2,
                'text': 'retired concurrently',
            })

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(do_reuse)
            f2 = pool.submit(do_retire)
            results, conflicts = [], []
            for f in (f1, f2):
                try:
                    results.append(f.result())
                except ValueError as exc:
                    conflicts.append(str(exc))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(conflicts), 1)

    def test_project_isolation_query_ranking_and_limits(self):
        self.other_astra.create('ob1', 'init-ob1', 'other project', mode='build', blind=False)
        for i, (mid, scope, txt) in enumerate([
            ('m-alpha', 'v3/core.py', 'SQLite WAL mode prevents reader stalls'),
            ('m-beta', 'v3/assets.py', 'Snapshots must verify SHA-256 hashes'),
            ('m-gamma', 'v3/memory.py', '中文经验：共享读锁允许开发与验收并行'),
        ]):
            memory.write(self.neon, 'b1', f'rank-p-{i}', {
                'action': 'propose',
                'id': mid,
                'version': 0,
                'scope': scope,
                'text': txt,
                'refs': [self.ev1['seq']],
            })
            memory.write(self.user, 'b1', f'rank-a-{i}', {
                'action': 'approve',
                'id': mid,
                'version': 1,
                'text': 'ok',
            })

        # Project 2 must see zero entries from project 1
        self.assertEqual(memory.recall(self.other_astra, 'ob1', ''), [])
        self.assertEqual(memory.recall(self.other_astra, 'ob1', 'SQLite'), [])

        # Query matching (English, Chinese, unmatched, limit)
        self.assertEqual([x['id'] for x in memory.recall(self.astra, 'b1', 'sqlite wal')], ['m-alpha'])
        self.assertEqual([x['id'] for x in memory.recall(self.astra, 'b1', '共享读锁')], ['m-gamma'])
        self.assertEqual(memory.recall(self.astra, 'b1', 'nonexistent_xyz_999'), [])
        self.assertEqual(len(memory.recall(self.astra, 'b1', '', limit=2)), 2)

        for bad_limit in (0, -1, True, 101, '2'):
            with self.assertRaises(ValueError):
                memory.recall(self.astra, 'b1', '', limit=bad_limit)

    def test_no_auto_execution_html_escaping_and_uninitialized_recall(self):
        payload_text = '<script>alert(1)</script>; __import__("os").system("false")'
        memory.write(self.neon, 'b1', 'safe-p', {
            'action': 'propose',
            'id': 'safe-data',
            'version': 0,
            'scope': 'security',
            'text': payload_text,
            'refs': [self.ev1['seq']],
        })
        memory.write(self.user, 'b1', 'safe-a', {
            'action': 'approve',
            'id': 'safe-data',
            'version': 1,
            'text': 'verified as plain data',
        })
        items = memory.recall(self.astra, 'b1', 'security')
        self.assertEqual(items[0]['text'], payload_text)
        self.assertEqual(items[0]['trust'], 'project_memory_data_only')
        html = (self.astra.home / 'b1.html').read_text(encoding='utf-8')
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', html)

        # Fresh project DB where memory.SCHEMA has not been run yet -> recall safely returns []
        proj3 = self.base / 'repo3'
        proj3.mkdir()
        u3 = projects.register(self.home, proj3)
        u3.create('b3', 'init-b3', 'uninitialized memory table', blind=False)
        self.assertEqual(memory.recall(u3, 'b3', ''), [])

    def test_supersedes_relation_and_py39_annotations(self):
        import typing
        hints_w = typing.get_type_hints(memory.write)
        hints_r = typing.get_type_hints(memory.recall)
        self.assertIn('return', hints_w)
        self.assertIn('return', hints_r)

        memory.write(self.neon, 'b1', 'sup-p1', {
            'action': 'propose',
            'id': 'rule-v1',
            'version': 0,
            'scope': 'v3/core.py',
            'text': 'old rule v1',
            'refs': [self.ev1['seq']],
        })
        memory.write(self.user, 'b1', 'sup-a1', {
            'action': 'approve',
            'id': 'rule-v1',
            'version': 1,
            'text': 'approve v1',
        })
        # Reject self-supersede or missing target
        with self.assertRaises(ValueError):
            memory.write(self.neon, 'b1', 'sup-bad-self', {
                'action': 'propose',
                'id': 'rule-v2',
                'version': 0,
                'scope': 'v3/core.py',
                'text': 'bad self',
                'refs': [self.ev1['seq']],
                'supersedes': 'rule-v2',
            })
        with self.assertRaises(ValueError):
            memory.write(self.neon, 'b1', 'sup-bad-missing', {
                'action': 'propose',
                'id': 'rule-v2',
                'version': 0,
                'scope': 'v3/core.py',
                'text': 'bad missing',
                'refs': [self.ev1['seq']],
                'supersedes': 'does-not-exist',
            })
        p2 = memory.write(self.neon, 'b1', 'sup-p2', {
            'action': 'propose',
            'id': 'rule-v2',
            'version': 0,
            'scope': 'v3/core.py',
            'text': 'updated rule v2',
            'refs': [self.ev1['seq']],
            'supersedes': 'rule-v1',
        })
        self.assertEqual(p2['supersedes'], 'rule-v1')
        memory.write(self.user, 'b2', 'sup-a2', {
            'action': 'approve',
            'id': 'rule-v2',
            'version': 1,
            'text': 'approve v2 on b2',
        })
        ret = memory.write(self.user, 'b2', 'sup-ret1', {
            'action': 'retire',
            'id': 'rule-v1',
            'version': 2,
            'text': 'replaced by rule-v2',
            'superseded_by': 'rule-v2',
        })
        self.assertEqual(ret['superseded_by'], 'rule-v2')
        recalled = memory.recall(self.astra, 'b2', 'rule')
        self.assertEqual([x['id'] for x in recalled], ['rule-v2'])
        self.assertEqual(recalled[0]['supersedes'], 'rule-v1')
