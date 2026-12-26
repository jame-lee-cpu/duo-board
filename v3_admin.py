"""Local user operations, never exposed on the MCP surface."""
from pathlib import Path
import argparse
import json
import os
import shutil
import sys
from v3.core import Board
from v3 import assets, metrics, patch_verify, sandbox, storage

HOME=Path.home()/'.local/share/astra-neon-board'
HERE=Path(__file__).resolve().parent

def install():
    files=['v3/sessions.py','v3/listener.py','v3/receipts.py','v3/paging.py','v3/decisions.py','v3/memory.py','v3/holdout.py','v3_inbox.py','v3/tracking.py','v3_entry.py','v3_handoff.py','v3_receiver.py','v3/__init__.py','v3/core.py','v3/assets.py','v3/server.py','v3/projects.py','v3/sandbox.py','v3/patch_verify.py','v3/metrics.py']
    version=assets.digest(assets.canonical([(n,assets.filehash(HERE/n)) for n in files]).encode())[:16]
    release=HOME/'releases'/version
    release.mkdir(parents=True,exist_ok=True)
    for name in files:
        target=release/name
        target.parent.mkdir(exist_ok=True)
        if not target.exists():shutil.copyfile(HERE/name,target)
        if assets.filehash(target)!=assets.filehash(HERE/name):
            raise ValueError('安装副本与源文件不同')
    return release/'v3_entry.py'

if __name__=='__main__':
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['install','list','confirm','export','inspect','storage','restore','config','review-config','mark-approval','init-env','test','accept','stats','seal','run-holdout','issue','memory','recall'])
    p.add_argument('--root',type=Path,default=HERE/'V3验收')
    p.add_argument('--board')
    p.add_argument('--task')
    p.add_argument('--suite',type=Path)
    p.add_argument('--reviewer',choices=['neon','astra'])
    p.add_argument('--request')
    p.add_argument('--map',action='append',default=[],help='frozen/path=repo/path or frozen/path=@patch')
    p.add_argument('--query',default='')
    p.add_argument('--history',action='store_true',help='检索也包括待批、停用和锚点漂移的记录')
    p.add_argument('--since',type=int,default=0)
    p.add_argument('--version')
    p.add_argument('--out',type=Path)
    p.add_argument('--source',type=Path,default=HERE)
    p.add_argument('--venv',type=Path)
    p.add_argument('--wheelhouse',type=Path)
    p.add_argument('--python')
    p.add_argument('--patch',action='append',default=[])
    p.add_argument('--overlay',action='append',default=[])
    p.add_argument('--extra',action='append',default=[],help='显式纳入清单的额外相对文件路径')
    p.add_argument('--candidate',action='append',default=[],help='actor=patch_path')
    p.add_argument('--final-dir',type=Path)
    p.add_argument('--final-patch',type=Path)
    p.add_argument('--no-doctor',action='store_true')
    p.add_argument('--include-demo',action='store_true')
    p.add_argument('--run-tests',action='store_true')
    p.add_argument('--format',choices=['json','md'],default='json')
    a=p.parse_args()
    if a.action=='install':
        print(install())
        sys.exit()
    if a.action=='init-env':
        lock=a.source/'v3'/'requirements.lock'
        if a.venv:
            result=sandbox.prepare_offline_venv(a.venv,lock,wheelhouse=a.wheelhouse,base_python=a.python)
        else:
            result=sandbox.diagnose_env(a.python,lock if lock.is_file() else None,wheelhouse=a.wheelhouse)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        sys.exit()
    if a.action=='test':
        overlays={}
        for item in a.overlay:
            if '=' not in item:p.error('--overlay 需要 dest=src 格式')
            k,v=item.split('=',1)
            overlays[k]=Path(v)
        result=sandbox.run_isolated_tests(
            a.source,extra_files=a.extra or None,overlays=overlays or None,patches=[Path(x) for x in a.patch] or None,
            include_doctor=not a.no_doctor,include_demo=a.include_demo,
            python_exe=a.python,venv_dir=a.venv,report_out=a.out,
        )
        print(sandbox.format_report_md(result) if a.format=='md' else json.dumps(result,ensure_ascii=False,indent=2))
        sys.exit(0 if result['verdict']=='PASS' else 1)
    if a.action=='accept':
        cands=[]
        for item in a.candidate:
            if '=' not in item:p.error('--candidate 需要 actor=patch_path 格式')
            actor,pp=item.split('=',1)
            cands.append(dict(actor=actor,patch=Path(pp)))
        if not cands and a.patch:
            cands=[dict(actor=f'candidate-{i+1}',patch=Path(pp)) for i,pp in enumerate(a.patch)]
        if not cands:p.error('请至少提供一个 --candidate actor=patch 或 --patch')
        if not a.final_dir and not a.final_patch:
            if len(cands)==1 and 'patch' in cands[0]:a.final_patch=cands[0]['patch']
            else:p.error('多候选请指定 --final-dir 或 --final-patch')
        result=patch_verify.verify_adoption(
            a.source,cands,final_dir=a.final_dir,final_patch=a.final_patch,
            extra_files=a.extra or None,run_tests=a.run_tests,python_exe=a.python,venv_dir=a.venv,
            include_doctor=not a.no_doctor,report_out=a.out,
        )
        print(json.dumps(result,ensure_ascii=False,indent=2))
        sys.exit(0 if result['overall_status']=='PASS' else 1)
    from v3.projects import local
    if a.action!='config':board=local(HOME,a.root)
    if a.action=='list':result=board.listing()
    elif a.action=='stats':
        result=metrics.board_metrics(board,a.board) if a.board else metrics.project_metrics(board)
        if a.format=='md' and a.board:
            print(metrics.render_md(result))
            sys.exit()
    elif a.action in ('config','review-config'):
        entry=install()
        result={role:dict(command=str(HOME/'venv/bin/python'),args=['-I','-B',str(entry),'--role',role,'--registry']) for role in ['astra','neon']}
        if a.action=='review-config':
            for config in result.values():config['args']+=['--review-project',board.project]
    elif a.action=='storage':
        result=storage.report(board)
    elif a.action=='restore':
        if not a.out or not a.version or not a.board:p.error('请指定 --version --board --out')
        result=storage.restore(board,a.board,a.version,a.out)
    elif not a.board:p.error('请指定 --board')
    elif a.action in ('seal','run-holdout','issue','memory','recall'):
        from v3 import decisions,holdout,memory
        if a.action!='recall' and not a.request:p.error('需要 --request')
        if a.reviewer:board=local(HOME,a.root,a.reviewer)
        if a.action in ('seal','run-holdout'):
            if not a.task or not a.reviewer:p.error('明确指定 --task 和 --reviewer')
            if a.action=='seal':
                if not a.suite:p.error('请指定 --suite')
                result=holdout.seal(board,a.board,a.request,a.task,a.suite)
            else:
                if not a.map or any('=' not in x for x in a.map):p.error('需要 --map 交付路径=目标路径')
                targets=dict(x.split('=',1) for x in a.map)
                if len(targets)!=len(a.map):p.error('重复交付路径')
                result=holdout.run(board,a.board,a.request,a.task,a.source,targets)
            if result.get('verdict')=='fail':
                print(json.dumps(result,ensure_ascii=False,indent=2))
                sys.exit(1)
        elif a.action=='issue':
            entry=json.load(sys.stdin)
            result=decisions.issue(board,a.board,a.request,entry.pop('text'),entry)
        elif a.action=='memory':
            result=memory.write(board,a.board,a.request,json.load(sys.stdin))
        else:result=memory.recall(board,a.board,a.query,status='all' if a.history else None,include_stale=a.history)
    elif a.action=='mark-approval':
        if not a.task:p.error('需要 --task 或 --task @blind')
        board.mark_approval(a.board,a.task)
        result={'approval':'observed'}
    elif a.action=='confirm':result=board.decide(a.board,**json.load(sys.stdin))
    elif a.action=='export':
        board.export(a.board)
        result={'page':str(board.home/(a.board+'.html'))}
    elif a.action=='inspect':result=board.read(a.board,since=a.since,verify=True,limit=100)
    print(json.dumps(result,ensure_ascii=False,indent=2))
