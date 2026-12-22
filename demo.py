"""Create an isolated, synthetic board demonstrating V3 workflow and collaboration stats. No client, account, or network needed."""
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from v3.core import Board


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
        ch = b.post(board, 'b-challenge', 'challenge', '反例：若仅按全文包含匹配短行，可能把未采用改动误判为已采用。')
        baseline = root / 'baseline.txt'
        baseline.write_text('alpha\nbeta\n', encoding='utf-8')
        a.post(
            board, 'assign', 'task', '在独立候选文件中补充中文与特殊字符边界样本，不修改基线。',
            task='check', to='neon', refs=[2, 3, ch['seq']],
            paths=['baseline.txt'], outputs=['sample.txt', 'test-report.json'],
        )
        lease = b.claim(board, 'take', 'check', paths=['baseline.txt'], outputs=['sample.txt', 'test-report.json'])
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
        a.post(board, 'checked', 'verify', '已核对快照哈希、基线未漂移及测试回执。', task='check', epoch=lease['epoch'])
        u.decide(board, 'confirm', '采纳显式文件任务契约与 AST 作用域校验。', dissent='后续再评估大文件二进制差异策略。', owner='neon', version=0)

        output.mkdir()
        for suffix in ('.html', '.md'):
            copyfile(a.home / (board + suffix), output / (board + suffix))
        print((output / (board + '.html')).as_uri())


if __name__ == '__main__':
    main()
