"""Local-only, one-way commitments to reviewer tests. Never execute through MCP."""
import fcntl
import hashlib
import json
from contextlib import closing
from pathlib import Path
import secrets
import tempfile

from . import assets, sandbox
from .core import check, key

def digest(salt, data):
    return hashlib.sha256(bytes.fromhex(salt) + data).hexdigest()

def job(db,bid,task):
    row=db.execute('SELECT * FROM jobs WHERE board=? AND task=?',(bid,key(task))).fetchone()
    check(row,'任务不存在')
    return row

def vault(board):
    return board.home / 'reviewer'

def commitment(db,bid,task):
    row=db.execute("SELECT body FROM events WHERE board=? AND kind='holdout' AND json_extract(body,'$.task')=?",(bid,task)).fetchone()
    check(row,'没有预先封存的测试')
    return json.loads(row[0])

def seal(board,bid,request,task,suite):
    check(not board.text_only,'只允许独立评审端')
    src=Path(suite)
    check(src.is_file() and not src.is_symlink() and src.stat().st_size<=1024**2,'需要小于 1 MiB 的独立 unittest 源文件')
    check(not src.resolve().is_relative_to(board.root),'原始测试请放在交换区之外')
    data=src.read_bytes()
    compile(data,'review_suite.py','exec')
    def apply(db):
        row=job(db,bid,task)
        check(row['recipient']!=board.actor and row['state'] in ('offered','claimed','working'),'仅可在对方交付前封存')
        check(board._spec(db,bid,task).get('outputs') or
              set(json.loads(row['paths']))-set(json.loads(row['base'])),
              '仅支持已声明独占输出的文件任务')
        check(not db.execute("SELECT 1 FROM events WHERE board=? AND kind='holdout' AND json_extract(body,'$.task')=?",(bid,task)).fetchone(),'本任务已封存')
        salt=secrets.token_hex(32)
        fp=digest(salt,data)
        dest=vault(board)
        dest.mkdir(exist_ok=True,mode=0o700)
        check(not dest.is_symlink(),'拒绝链接')
        with (dest/fp).open('xb') as f:
            f.write(bytes.fromhex(salt)+data)
        body=dict(task=task,commitment=fp,reviewer=board.actor)
        return dict(seq=board.log(db,bid,'holdout',body),**body)
    return board.write(bid,request,'holdout',[task,assets.digest(data)],apply)

def run(board,bid,request,task,source,targets):
    """targets maps each frozen exchange path to a safe repo path or '@patch'."""
    check(not board.text_only,'只允许独立评审端')
    lock=assets.digest(assets.canonical([bid,task]).encode())
    with (board.home/('.review-'+lock)).open('a') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        return _run(board,bid,request,task,source,targets)


def _run(board,bid,request,task,source,targets):
    key(request)
    check(isinstance(targets,dict) and targets,'需要文件映射')
    signature=assets.digest(assets.canonical([bid,task,str(Path(source).resolve()),targets]).encode())
    with closing(board.connect()) as db:
        db.execute('BEGIN')
        previous=db.execute('SELECT result FROM calls WHERE actor=? AND request=?',(board.actor,request)).fetchone()
        if previous:
            result=json.loads(previous[0])
            check(result.get('run_key')==signature,'请求号已使用')
            return dict(result,duplicate=True)
        row=job(db,bid,task)
        info=commitment(db,bid,task)
        check(row['state']=='delivered' and info['reviewer']==board.actor,'等待被冻结的交付，且只能由封存人执行')
        delivery=db.execute("SELECT seq,body FROM events WHERE board=? AND kind='deliver' AND json_extract(body,'$.task')=? AND json_extract(body,'$.epoch')=?",(bid,task,row['epoch'])).fetchone()
        check(delivery,'交付版本不符')
    fp=info['commitment']
    with assets.acquire(vault(board),Path(fp)) as (f,_):
        raw=f.read()
    check(digest(raw[:32].hex(),raw[32:])==fp,'封存内容已改变')
    files={f['path']:f for a in json.loads(delivery['body']).get('artifacts',[]) for f in a['files']}
    check(files and set(files)==set(targets),'需显式映射全部交付文件，不允许跳过')
    with tempfile.TemporaryDirectory() as temp:
        work=Path(temp)
        module='review_'+fp[:20]
        suite=work/(module+'.py')
        suite.write_bytes(raw[32:])
        overlays={suite.name:suite}
        patches=[]
        for i,(name,f) in enumerate(files.items()):
            check(f['method']!='reference' and f['bytes']<=32*1024**2,'只接受单份不超过32 MiB的冻结文件')
            with assets.acquire(board.store,Path(f['sha256'])) as (handle,_):
                data=handle.read()
            check(assets.digest(data)==f['sha256'],'产物哈希错误')
            path=work/str(i)
            path.write_bytes(data)
            target=targets[name]
            if target=='@patch':
                check(name.endswith(('.patch','.diff')),'仅允许补丁')
                from .patch_verify import parse_patch,validate_patch
                meta=validate_patch(parse_patch(data.decode('utf-8')))
                check(not any(x.casefold().startswith(module) for x in meta['changed_files']),'拒绝变更验收模块')
                patches.append(path)
            else:
                sandbox.safe_relpath(target)
                check(not target.casefold().startswith(module) and assets.path_key(target) not in {assets.path_key(n) for n in overlays},'目标冲突')
                overlays[target]=path
        check(not patches or (len(patches)==1 and len(overlays)==1),'补丁单独验收')
        report=sandbox.run_isolated_tests(source,overlays=overlays,patches=patches,unit_modules=[module],include_doctor=False)
    unit=report['suites'].get('unit',{})
    passed=report['verdict']=='PASS' and unit.get('tests_run',0)>0 and not unit.get('skipped')
    result=dict(baseline=report['env_fingerprint']['baseline_tree_sha256'],task=task,epoch=row['epoch'],delivery=delivery['seq'],commitment=fp,
                tree=report['env_fingerprint']['final_tree_sha256'],tests=unit.get('tests_run',0),
                verdict='pass' if passed else 'fail',targets=targets)
    def apply(db):
        current=job(db,bid,task)
        check(current['state']=='delivered' and current['epoch']==row['epoch'],'任务已变化')
        return dict(seq=board.log(db,bid,'holdout_result',result),run_key=signature,**result)
    return board.write(bid,request,'holdout_result',result,apply)
