"""Sidecar lifecycle. A heartbeat is valid only for the elected, live app generation."""
import fcntl
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor

SCHEMA = """
CREATE TABLE IF NOT EXISTS listener_owner(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), pid INTEGER, parent INTEGER,
 version TEXT, stamp REAL, capabilities TEXT);
CREATE TABLE IF NOT EXISTS listener_target(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version TEXT);
"""
VERSION = Path(__file__).resolve().parents[1].name


def alive(pid):
    if pid<=1:return False
    try:
        os.kill(pid,0)
        return True
    except OSError:
        return False


def status(db):
    heartbeat=db.execute("SELECT heartbeat FROM service WHERE name='sidecar'").fetchone()
    owner=db.execute("SELECT * FROM listener_owner WHERE singleton=1").fetchone()
    target=db.execute('SELECT version FROM listener_target WHERE singleton=1').fetchone()
    expected=target[0] if target else None
    result=dict(live=False,expected=expected,version=None,pid=None)
    if owner:
        result.update(version=owner['version'],pid=owner['pid'],parent=owner['parent'],
                      capabilities=owner['capabilities'].split())
    if not owner:reason='no_owner'
    elif not alive(owner['pid']) or not alive(owner['parent']):reason='orphaned'
    elif expected and owner['version']!=expected:reason='old_version'
    elif not heartbeat or heartbeat[0]!=owner['stamp'] or not 0<=time.time()-owner['stamp']<12:reason='stale'
    else:reason='ready'
    return dict(result,live=reason=='ready',reason=reason)


def pulse(db,parent,version,capabilities=''):
    stamp=time.time()
    db.execute("INSERT OR REPLACE INTO service VALUES('sidecar',?)",(stamp,))
    db.execute('INSERT OR REPLACE INTO listener_owner VALUES(1,?,?,?,?,?)',
               (os.getpid(),parent,version,stamp,capabilities))


def run(home,database,deliver):
    api=shutil.which('agentapi')
    if not api:raise ValueError('必须由官方 Antigravity Sidecar 启动')
    parent=os.getppid()
    if parent<=1:raise ValueError('缺少有效的 Sidecar 父进程')
    def current(db):
        target=db.execute('SELECT version FROM listener_target WHERE singleton=1').fetchone()
        return os.getppid()==parent and (not target or target[0]==VERSION)

    with (Path(home)/'listener.lock').open('a') as lock:
        deadline=time.monotonic()+40
        while True:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if os.getppid()!=parent:return
                if time.monotonic()>deadline:raise RuntimeError('旧监听未释放，请核查状态')
                time.sleep(.3)
        caps=''
        try:
            probe=subprocess.run([api,'--help'],capture_output=True,text=True,timeout=5)
            caps=' '.join(x for x in ('new-conversation','send-message','list-conversations','--project','--workspace') if x in probe.stdout)
        except (OSError,subprocess.TimeoutExpired):pass
        stop=threading.Event()
        def update():
            while not stop.is_set():
                try:
                    with closing(database(home)) as db,db:
                        if not current(db):stop.set();return
                        pulse(db,parent,VERSION,caps)
                except (OSError,sqlite3.Error):pass
                stop.wait(2)
        thread=threading.Thread(target=update,daemon=True)
        thread.start()
        # A missing conversation may require a long CLI turn. Do not block other projects.
        pool=ThreadPoolExecutor(max_workers=3)
        running={}
        try:
            while not stop.is_set():
                try:
                    with closing(database(home)) as db:
                        if not current(db):return
                        rows=db.execute("SELECT id,project FROM deliveries WHERE recipient='neon' AND state='pending' ORDER BY created").fetchall()
                    running={k:v for k,v in running.items() if not v.done()}
                    for uid,project in rows:
                        if len(running)>=3 or os.getppid()!=parent:break
                        if project not in running:
                            running[project]=pool.submit(deliver,home,uid,'neon',via='desktop')
                except (OSError,sqlite3.Error,ValueError,KeyError):
                    pass
                stop.wait(1)
        finally:
            stop.set()
            thread.join(timeout=10)
            pool.shutdown(wait=False)
            with closing(database(home)) as db,db:
                if db.execute('DELETE FROM listener_owner WHERE pid=?',(os.getpid(),)).rowcount:
                    db.execute("DELETE FROM service WHERE name='sidecar'")
