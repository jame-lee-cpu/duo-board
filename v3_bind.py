"""Preview or explicitly upgrade the registry service for both desktop clients."""
from pathlib import Path
import argparse
import fcntl
import json
import os
import subprocess
import shutil
import tempfile
import sys
from v3_admin import HOME,install
from v3 import assets

NAME='astra_neon_board'
AGY=str(Path.home()/'.local/bin/agy')
CONFIG=(Path.home()/'.codex/config.toml',Path.home()/'.gemini/config/mcp_config.json')

def current():
    codex=json.loads(subprocess.check_output(['codex','mcp','get',NAME,'--json']))['transport']
    neon=json.loads(CONFIG[1].read_text())['mcpServers'][NAME]
    for cfg in (codex,neon):
        if '--review-project' in cfg['args']:raise ValueError('保留项目级权限，请使用限评审配置升级')
        if cfg['command']!=str(HOME/'venv/bin/python') or not ('--root' in cfg['args'] or '--registry' in cfg['args']):
            raise ValueError('原注册不匹配，不修改')
    return [dict(command=cfg['command'],args=cfg['args']) for cfg in (codex,neon)]

def apply_one(idx,config):
    base=['codex','mcp','add',NAME,'--'] if idx==0 else [AGY,'mcp','add','--type','stdio',NAME,'--']
    subprocess.run(base+[config['command'],*config['args']],check=True,capture_output=True,timeout=30)

def upgrade(expected=None):
    from v3_handoff import stage
    HOME.mkdir(mode=0o700,parents=True,exist_ok=True)
    (HOME/'backups').mkdir(mode=0o700,exist_ok=True)
    side=Path.home()/'.gemini/config/sidecars/astra-neon-handoff/sidecar.json'
    with (HOME/'.bind.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        old=current()
        entry=install()
        new=[dict(command=str(HOME/'venv/bin/python'),args=['-I','-B',str(entry),'--role',role,'--registry']) for role in ('astra','neon')]
        plan={'previous':[x['args'][-1] for x in old],'next':'project registry','release':entry.parent.name,
              'scope':'每次请求需使用已登记项目编号，禁止路径参数动态授权'}
        fingerprint=assets.digest(assets.canonical([old,new]).encode())
        if not expected:return dict(plan,apply_token=fingerprint)
        if expected!=fingerprint:raise ValueError('配置或目标已变化，请重新预览')
        if old==new:
            if side.is_file():stage(HOME)
            return dict(plan,changed=False)
        directory=Path(tempfile.mkdtemp(dir=HOME/'backups'))
        for path in CONFIG:shutil.copy2(path,directory/path.name)
        if side.is_file():shutil.copy2(side,directory/side.name)
        tried=[]
        try:
            for i in range(2):
                tried.append(i)
                apply_one(i,new[i])
            if current()!=new:raise ValueError('配置回读不一致')
            if side.is_file():stage(HOME)
        except Exception:
            for i in reversed(tried):
                try:apply_one(i,old[i])
                except Exception:print('请核对注册，备份目录',directory,file=sys.stderr)
            raise
        return dict(plan,changed=True,backup=str(directory))

if __name__=='__main__':
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--upgrade',action='store_true',required=True,help='升级两端 MCP；新增项目请用 v3_project.py register')
    p.add_argument('--apply')
    args=p.parse_args()
    print(json.dumps(upgrade(args.apply),ensure_ascii=False,indent=2))
