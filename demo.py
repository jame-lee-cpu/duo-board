"""Create an isolated, synthetic board demonstrating V3 workflow and collaboration stats. No client, account, or network needed."""
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from v3.core import Board
from v3 import decisions, holdout, memory


def main():
    output = Path(__file__).resolve().parent / 'demo-output'
    if output.exists() or output.is_symlink():
        raise SystemExit('demo-output 已存在，请先移走它。示例不会覆盖旧文件。')
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / 'exchange'
        root.mkdir()
        a, b, u = (Board(Path(tmp) / 'local', root, role) for role in ('astra', 'neon', 'user'))
        board = 'offline-demo'
        a.create(board, 'create', '离线示例 · 怎样验证导出与补丁验收？以下参与者均由脚本模拟。', 'build')
        a.post(board, 'a-first', 'proposal', '导出后逐行比对原文和顺序，并校验基线哈希。', first=True)
        assert not any(e['kind'] == 'proposal' for e in b.read(board)['events'])
        b.post(board, 'b-first', 'proposal', '加入中文、空行、HTML 特殊字符，并把未声明改动标红。', first=True)

        # Raise a counterexample (challenge) before assigning an explicit file task
        ch = b.post(board, 'b-challenge', 'challenge', '反例：过滤空行会改变导出行号。')
        finding = decisions.issue(b, board, 'issue-open', '空行丢失导致样本不完整', dict(id='C1',refs=[ch['seq']]))
        proof_id = a.post(board, 'proof', 'evidence', '逐行过滤空字符串会丢失第二行。')
        confirmed = decisions.issue(a, board, 'issue-check', '已独立核实', dict(
            id='C1', version=1, state='confirmed', refs=[proof_id['seq']]))
        baseline = root / 'baseline.txt'
        baseline.write_text('alpha\nbeta\n', encoding='utf-8')
        a.post(
            board, 'assign', 'task', '在独立候选文件中补充中文与特殊字符边界样本，不修改基线。',
            task='check', to='neon', refs=[2, 3, ch['seq'], confirmed['seq']],
            paths=['baseline.txt'], outputs=['sample.txt', 'test-report.json'],
        )
        lease = b.claim(board, 'take', 'check', paths=['baseline.txt'], outputs=['sample.txt', 'test-report.json'])
        suite = Path(tmp) / 'private.py'
        suite.write_text('import unittest, pathlib\nclass Check(unittest.TestCase):\n'
                         ' def test_lines(self): self.assertEqual(pathlib.Path("sample.txt").read_text().splitlines(), ["中文","","<a> & <b>"])\n')
        holdout.seal(a, board, 'seal', 'check', suite)
        sample = root / 'sample.txt'
        sample.write_text('中文\n\n<a> & <b>\n', encoding='utf-8')
        report = root / 'test-report.json'
        report.write_text(json.dumps({
            'schema': 'v3.test_report.v1', 'verdict': 'PASS', 'total_tests': 3, 'zero_tests': False,
        }, ensure_ascii=False, indent=2), encoding='utf-8')
        b.post(
            board, 'done', 'deliver', '已生成边界样本及脱敏测试报告。',
            task='check', epoch=lease['epoch'], artifacts=[sample.name, report.name],
        )
        proof = a.read(board, verify=True)['events'][-1]['body']['artifacts'][0]['files'][0]
        assert proof['verified'] and sample.read_bytes() == Path(proof['snapshot']).read_bytes()
        receipt=holdout.run(a,board,'run','check',Path(__file__).parent,
                            {sample.name:sample.name,report.name:report.name})
        assert receipt['verdict']=='pass'
        checked=a.post(board, 'checked', 'verify', '已核对快照哈希、基线未漂移及测试回执。', task='check', epoch=lease['epoch'],verdict='accepted')
        decisions.issue(a,board,'close','验收通过',dict(
            id='C1',version=2,state='fixed',refs=[checked['seq']]))
        u.decide(board, 'confirm', '采用保留空行的边界样本。', dissent='后续再评估大文件二进制差异策略。', owner='neon', version=0)

        memory.write(a,board,'lesson',dict(action='propose',id='blank-lines',version=0,
                     text='导出时保留空行，逐行校验。',scope='导出',refs=[checked['seq']]))
        memory.write(u,board,'approve',dict(action='approve',id='blank-lines',version=1,text='模拟用户确认'))
        b.create('next','new-board','下一轮导出验证',blind=False)
        lesson=memory.recall(b,'next','空行')[0]
        memory.write(b,'next','apply',dict(action='reuse',id=lesson['id'],version=lesson['version'],text='覆盖下一轮导出边界'))
        output.mkdir()
        copyfile(a.home/'next.md',output/'next.md')
        for suffix in ('.html', '.md'):
            copyfile(a.home / (board + suffix), output / (board + suffix))
        print((output / (board + '.html')).as_uri())


if __name__ == '__main__':
    main()
