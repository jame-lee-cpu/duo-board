"""Local snapshot checks. Reports cleanup candidates; never deletes artifacts."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import json
import os
import shutil
import tempfile

from . import assets
from .core import check

def report(board,keep=3):
    by_name=defaultdict(list)
    pinned=set()
    with closing(board.connect()) as db:
        for row in db.execute('SELECT board,seq,body FROM events ORDER BY seq DESC'):
            for a in json.loads(row['body']).get('artifacts',[]):
                version=a['version']
                if a['pinned']:pinned.add(version)
                group=by_name[(row['board'],a['name'])]
                if not any(v['version']==version for v in group):
                    group.append(dict(board=row['board'],event=row['seq'],**a))
        sealed={f['sha256'] for row in db.execute('SELECT body FROM sealed')
                for a in json.loads(row[0]).get('artifacts',[]) for f in a['files']}
    retained=set(sealed)
    old=set()
    refs=[]
    for entries in by_name.values():
        n=0
        for e in entries:
            fixed=e['version'] in pinned
            state='pinned' if fixed else 'recent' if n<keep else 'review'
            for f in e['files']:
                if f['method']=='reference':state='unfrozen'
                elif fixed or n<keep or f['bytes']<=assets.LARGE:retained.add(f['sha256'])
                else:old.add(f['sha256'])
            if not fixed:n+=1
            refs.append({k:e[k] for k in ('board','event','version','name')}|{'state':state})
    blobs={p.name:p.stat().st_size for p in board.store.iterdir() if not p.is_symlink() and p.is_file()}
    return dict(files=len(blobs),logical_bytes=sum(blobs.values()),disk_free=shutil.disk_usage(board.store).free,
                versions=refs,unreferenced=sorted(blobs.keys()-retained-old),review_only=sorted((old-retained)&blobs.keys()))

def restore(board,name,version,out):
    """Restore a verified package in a new directory only. Reject any incomplete reference."""
    found=None
    with closing(board.connect()) as db:
        for row in db.execute('SELECT body FROM events WHERE board=? ORDER BY seq DESC',(name,)):
            for a in json.loads(row[0]).get('artifacts',[]):
                if a['version']==version and all(f['method']!='reference' for f in a['files']):
                    found=a
                    break
            if found:break
    check(found,'无完整的已揭示版本，不能恢复')
    check(assets.digest(assets.canonical([(f['path'],f['sha256']) for f in found['files']]).encode())==version,'清单不一致')
    out=Path(out).resolve()
    check(not os.path.lexists(out),'恢复目标已存在')
    check(not out.is_relative_to(board.store),'目标不能位于快照库')
    out.mkdir(mode=0o700)
    try:
        for entry in found['files']:
            src=board.store/entry['sha256']
            check(src.is_file() and not src.is_symlink(),'快照缺失')
            dest=out/assets.relative(entry['path'])
            dest.parent.mkdir(parents=True,exist_ok=True)
            with dest.open('xb') as f,src.open('rb') as original:
                shutil.copyfileobj(original,f)
            check(assets.filehash(dest)==entry['sha256'],'哈希不一致')
    except Exception:
        shutil.rmtree(out)
        raise
    return str(out)
