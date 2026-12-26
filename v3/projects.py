"""Project registry for the two stdio endpoints. CLI-only registration."""
import os
from pathlib import Path
import re
import json
import sqlite3
from contextlib import closing
from .core import Board,check,atomic

EXCHANGE='.collab_exchange'
MARKER='BOARD.json'
def location(home):
    return Path(home).resolve()/'registry.sqlite'

def connect(home):
    db=sqlite3.connect(location(home),timeout=8)
    db.execute('''CREATE TABLE IF NOT EXISTS roots(id TEXT PRIMARY KEY,project TEXT UNIQUE,
        exchange TEXT UNIQUE,dev INTEGER,inode INTEGER,active INTEGER)''')
    return db

def register(home,project,*,demo=False,repair=None):
    home=Path(home).resolve()
    project=Path(project).resolve(strict=True)
    check(project.is_dir() and project not in (Path('/'),Path.home(),Path.home()/'Desktop',Path.home()/'Documents')
          and not project.is_relative_to(home) and not home.is_relative_to(project),'项目根不合适')
    directory=project if demo else project/EXCHANGE
    check(directory.resolve()==directory and not directory.is_symlink(),'交换区不能是链接')
    directory.mkdir(exist_ok=True,mode=0o700)
    marker=directory/MARKER
    check(not marker.is_symlink(),'登记文件不能为链接')
    board=Board(home,directory,'user')
    st=directory.stat()
    row=(board.project,str(project),str(directory),st.st_dev,st.st_ino)
    with closing(connect(home)) as db,db:
        db.execute('BEGIN IMMEDIATE')
        old=db.execute('SELECT id,project,exchange,dev,inode FROM roots WHERE project=?',(str(project),)).fetchone()
        if marker.exists():
            check(old and marker.is_file() and json.loads(marker.read_text()).get('project_id')==board.project,'已有非本项目登记文件')

        if repair:
            check(old and old[:3]==row[:3] and repair==board.project and
                  not db.execute('SELECT active FROM roots WHERE project=?',(str(project),)).fetchone()[0],
                  '只允许原路径、同编号、已停用的项目修复')
            if (Path(home)/'handoff.sqlite').exists():
                with closing(sqlite3.connect(Path(home)/'handoff.sqlite')) as transport,transport:
                    check(not transport.execute("SELECT 1 FROM deliveries WHERE project=? AND state IN ('pending','cli_pending','sending')",(repair,)).fetchone(),'有未结束派发，不能修复')
                    transport.execute('DELETE FROM endpoints WHERE project=?',(repair,))
                    for table in ('cli_optin','auto_sessions'):
                        if transport.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
                            transport.execute(f'DELETE FROM {table} WHERE project=?',(repair,))
        else:check(not old or old==row,'已注册目录被替换，请先核对旧目录')
        if not marker.exists():
            atomic(marker,json.dumps(dict(project_id=board.project,service='astra_neon_board',version=3),indent=2))
        db.execute('INSERT OR REPLACE INTO roots VALUES(?,?,?,?,?,1)',row)
    return board

def resolve(home,project_id,role):
    check(isinstance(project_id,str) and re.fullmatch('[0-9a-f]{24}',project_id),'请从本项目 BOARD.json 读取 project_id')
    with closing(connect(home)) as db:
        row=db.execute('SELECT exchange,dev,inode FROM roots WHERE id=? AND active=1',(project_id,)).fetchone()
    check(row,'项目未登记或已停用，不回退其他项目')
    root=Path(row[0])
    check(root.resolve()==root and root.is_dir(),'登记目录已移动')
    st=root.stat()
    check((st.st_dev,st.st_ino)==row[1:],'交换目录已被替换')
    marker=root/MARKER
    check(marker.is_file() and not marker.is_symlink() and marker.stat().st_size<2048 and
          json.loads(marker.read_text())['project_id']==project_id,'项目标识不一致')
    board=Board(home,root,role)
    check(board.project==project_id,'项目已变化')
    return board

def local(home,cwd,role='user'):
    path=Path(cwd).resolve(strict=True)
    with closing(connect(home)) as db:
        for candidate in (path,*path.parents):
            row=db.execute('SELECT id,active FROM roots WHERE project=?',(str(candidate),)).fetchone()
            if row:
                check(row[1],'当前项目已停用')
                return resolve(home,row[0],role)
            if (candidate/'.git').exists() or (candidate/EXCHANGE).exists():break
    raise ValueError('当前项目没有 V3 入口，不得改用验收板或 V2')

def disable(home,project):
    with closing(connect(home)) as db,db:
        cur=db.execute('UPDATE roots SET active=0 WHERE project=?',(str(Path(project).resolve(strict=True)),))
        check(cur.rowcount==1,'项目未登记')
