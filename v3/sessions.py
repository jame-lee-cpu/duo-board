"""Resolve a receiver by registered directory, never by a display name."""
from contextlib import closing
import json
from pathlib import Path
import re
from urllib.parse import urlparse, unquote
import uuid

from . import projects
from .core import check

SCHEMA="""
CREATE TABLE IF NOT EXISTS auto_sessions(
 project TEXT,role TEXT,folder TEXT,conversation TEXT,PRIMARY KEY(project,role));
CREATE TABLE IF NOT EXISTS auto_blocked(project TEXT,role TEXT,PRIMARY KEY(project,role));
CREATE TABLE IF NOT EXISTS routing(id TEXT PRIMARY KEY, cause TEXT);
"""


def root(home,board):
    with closing(projects.connect(home)) as db:
        row=db.execute('SELECT project,exchange FROM roots WHERE id=? AND active=1',(board.project,)).fetchone()
    check(row and Path(row[1])==board.root,'项目未登记或已停用')
    folder=Path(row[0])
    check(folder.is_dir() and folder.resolve()==folder and
          board.root in (folder,folder/projects.EXCHANGE),'工作区与登记目录不符')
    return folder


def project_args(folder,config=None):
    """Ignore multi-root, remote, ambiguous and unrecognised definitions."""
    folder=Path(folder).resolve(strict=True)
    registry=config if config is not None else Path.home()/'.gemini/config/projects'
    matches=[]
    for path in registry.glob('*.json'):
        try:
            if path.is_symlink() or path.stat().st_size>1024*1024:continue
            data=json.loads(path.read_text())
            pid=str(uuid.UUID(data['id']))
            if pid!=path.stem:continue
            entries=data['projectResources']['resources']
            if len(entries)!=1:continue
            item=entries[0]
            uri=urlparse(item.get('gitFolder',item)['folderUri'])
            if uri.scheme!='file' or uri.netloc not in ('','localhost') or uri.query or uri.fragment:continue
            candidate=Path(unquote(uri.path))
            if candidate.is_absolute() and candidate.samefile(folder):matches.append(pid)
        except (OSError,KeyError,IndexError,TypeError,ValueError,AttributeError):
            continue
    return ['--project',matches[0]] if len(matches)==1 else ['--new-project']


def missing(proc,channel):
    """Never guess from EOF, generic 404, quota, permission or resume warnings."""
    if proc.returncode==0:return False
    error=(proc.stderr or '').strip().lower()
    if any(x in error for x in ('permission','unauthorized','connection','timed out','queued','forbidden')):return False
    if channel=='desktop':
        return bool(re.search(r'\bconversation(?: (?:id )?[0-9a-f-]{36})? (?:was )?(?:not found|does not exist)\b',error))
    if channel=='queue':
        return 'no rollout found for thread id' in error or 'thread not found' in error
    return False


def identity(stdout):
    for line in reversed(stdout.splitlines()):
        try:
            event=json.loads(line)
            if event.get('event')=='result':return str(uuid.UUID(event['result']['conversation_id']))
        except (AttributeError,ValueError,KeyError,TypeError):continue
    return None
