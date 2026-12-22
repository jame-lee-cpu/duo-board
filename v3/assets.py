"""Versioned evidence. Only explicit, regular project files can enter the store."""
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from pathlib import Path
from contextlib import contextmanager

LARGE = 32 * 1024**2
TYPES = set('txt md diff patch py ts tsx js jsx mjs cjs yaml yml toml sh sql go xml rs cpp c h hpp java swift vue html css svg json csv png jpg jpeg webp gif avif wav mp3 flac m4a ogg mp4 mov webm pdf woff woff2'.split())
BLOCK = re.compile(r'(^|/)(\.|node_modules/|sessions/|data/|logs?/|private/|credentials|__pycache__/|venv/|dist-cache/)|secret|password|api[_-]?key|auth\.json|token\.json|id_rsa|id_ed25519',re.I)

BINARY_TYPES = {'png','jpg','jpeg','webp','gif','avif','wav','mp3','flac','m4a','ogg','mp4','mov','webm','pdf','woff','woff2'}
SECRET_RE = re.compile(rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk-|ghp_)[a-zA-Z0-9_-]{20,}|(?i:(?:auth[_-]?token|api[_-]?key|password|access[_-]?token|secret|authorization|(?<![A-Za-z0-9_])token|[A-Za-z0-9]+_token(?!\s*=\s*(?:fingerprint|digest|hexdigest)\s*(?:[,)]|$)))["\x27 ]*[:=]\s*["\x27]?[^\s,;]{4,}|<(?:password|token|secret)>[^<]+)',re.M)

def scan_secrets(raw,label=''):
    if SECRET_RE.search(raw):
        prefix=f'{label} ' if label else ''
        raise ValueError(f'{prefix}材料疑似含凭证，请先脱敏')

def canonical(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'))

def digest(data):
    return hashlib.sha256(data).hexdigest()

def filehash(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()

def relative(name):
    if not isinstance(name,str) or not name or len(name)>1024 or '\\' in name or any(ord(ch)<32 for ch in name):
        raise ValueError('路径无效')
    p=Path(name)
    if p.is_absolute() or str(p)!=name or name=='.' or '..' in p.parts or BLOCK.search(name) or p.name.casefold()=='board.json':
        raise ValueError('不接受此路径')
    return p

def path_key(name):
    return unicodedata.normalize('NFC',str(relative(name))).casefold()

@contextmanager
def acquire(root,rel):
    flags=os.O_RDONLY|os.O_NOFOLLOW
    fd=os.open(root,flags|os.O_DIRECTORY)
    try:
        for part in rel.parts[:-1]:
            child=os.open(part,flags|os.O_DIRECTORY,dir_fd=fd)
            os.close(fd)
            fd=child
        with os.fdopen(os.open(rel.name,flags|os.O_NONBLOCK,dir_fd=fd),'rb') as src:
            st=os.fstat(src.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
                raise ValueError('仅接受无硬链接的普通文件')
            yield src,st
    finally:
        os.close(fd)

def signature(st):
    return st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns

def base_hash(root,name):
    rel=relative(name)
    if (root/rel).resolve()!=root/rel:raise ValueError('不能认领链接')
    if not os.path.lexists(root/rel):return None
    if (root/rel).is_dir():return 'directory'
    with acquire(root,rel) as (src,st):
        h=hashlib.sha256()
        for block in iter(lambda:src.read(1024*1024),b''):h.update(block)
        if signature(os.fstat(src.fileno()))!=signature(st):raise ValueError('原件正在变化')
        return h.hexdigest()

def members(root,rel):
    path=root/rel
    if path.resolve()!=path:raise ValueError('拒绝软链接')
    if path.is_dir():
        files=[]
        for p in path.rglob('*'):
            if p.is_symlink():raise ValueError('目录含链接')
            if p.is_dir():continue
            files.append(p.relative_to(root))
            if len(files)>256:raise ValueError('单个目录最多 256 个文件')
        if not files:raise ValueError('空目录')
        return sorted(files)
    return [rel]

def clone(src,dest):
    if not hasattr(os,'uname') or os.uname().sysname!='Darwin':return False
    import ctypes
    api=ctypes.CDLL(None)
    if not hasattr(api,'fclonefileat'):return False
    fd=os.open(dest.parent,os.O_RDONLY|os.O_DIRECTORY)
    try:return api.fclonefileat(src.fileno(),fd,os.fsencode(dest.name),0)==0
    finally:os.close(fd)

def snapshot(root,store,name,pin):
    rel=relative(name)
    selected=members(root,rel)
    out=[]
    for p in selected:
        relative(str(p))
        ext=p.suffix.lower()[1:]
        if ext not in TYPES:raise ValueError(f'{p} 材料类型不受支持，请用独立产物目录')
        with acquire(root,p) as (src,st),tempfile.TemporaryDirectory(dir=store) as tmp:
            temp=Path(tmp)/'part'
            big=st.st_size>LARGE
            method='copy'
            if big and ext in ('yaml','yml','toml','sh','sql','go','xml'):
                raise ValueError('配置或脚本过大，请只提交脱敏片段')
            if big and clone(src,temp):
                method='clone'
            elif big and not pin:
                method='reference'
            else:
                if shutil.disk_usage(store).free<st.st_size+128*1024**2:raise ValueError('磁盘空间不足')
                with temp.open('xb') as f:shutil.copyfileobj(src,f)
            if method=='reference':
                h=hashlib.sha256()
                for b in iter(lambda:src.read(1024*1024),b''):h.update(b)
                sha=h.hexdigest()
            else:sha=filehash(temp)
            if signature(os.fstat(src.fileno()))!=signature(st) or signature((root/p).lstat())!=signature(st):
                raise ValueError('快照期间材料改变，请重试')
            entry=dict(path=str(p),bytes=st.st_size,sha256=sha,method=method)
            if method!='reference':
                if ext in ('html','css','svg','js','mjs'):
                    raw=temp.read_bytes()
                    if re.search(rb'(?:https?:|//|\.\./|localhost|fetch\s*\()',raw,re.I):
                        entry['warning']='可能有外部或动态依赖，快照仅覆盖清单内文件'
                if ext not in BINARY_TYPES:
                    scan_secrets(temp.read_bytes(),str(p))
                dest=store/sha
                temp.chmod(0o400)
                try:os.link(temp,dest)
                except FileExistsError:
                    if dest.is_symlink() or filehash(dest)!=sha:raise ValueError('现有快照损坏')
            out.append(entry)
    if members(root,rel)!=selected:raise ValueError('目录在归档时变化')
    version=digest(canonical([(e['path'],e['sha256']) for e in out]).encode())
    return dict(name=name,version=version,files=out,pinned=pin)

def verify(root,store,item,check):
    for f in item['files']:
        path=store/f['sha256']
        if f['method']=='reference':
            f['status']='未冻结'
            if check:
                try:f['status']='引用仍一致' if base_hash(root,f['path'])==f['sha256'] else '原件已变更'
                except (OSError,ValueError):f['status']='原件不可读'
        elif path.is_symlink() or not path.is_file():f['status']='快照缺失'
        else:
            f['snapshot']=str(path)
            if check:
                try:
                    if base_hash(root,f['path'])==f['sha256']:f['exchange_path']=f['path']
                    else:f['source_changed']=True
                except (OSError,ValueError):f['source_changed']=True
            f['status']='已固定' if item['pinned'] else '已留存'
            if check:
                f['verified']=filehash(path)==f['sha256']
                if not f['verified']:f['status']='快照损坏'
    return item
