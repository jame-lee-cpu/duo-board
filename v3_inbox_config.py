"""Register a pinned, project-restricted inbox. Never grant the general server."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from v3 import projects
from v3.core import atomic,check
from v3_admin import HOME,install

NAME='astra_neon_inbox'
TOOLS=('board_list','board_read','board_claim','board_post')
def register(project):
    import tomllib
    projects.resolve(HOME,project,'user')
    entry=install().parent/'v3_inbox.py'
    codex=Path.home()/'.codex/config.toml'
    agy=Path.home()/'.gemini/config/mcp_config.json'
    original=codex.read_text()
    old=tomllib.loads(original)
    ant=json.loads(agy.read_text()).get('mcpServers',{})
    python=str(HOME/'venv/bin/python')
    def args(role):
        return ['-I','-B',str(entry),'--role',role,'--project',project]
    for role,cfg in [('astra',old.get('mcp_servers',{})),('neon',ant)]:
        if NAME in cfg:
            a=cfg[NAME].get('args',[])
            check(cfg[NAME].get('command')==python and len(a)==7 and a[3:]==args(role)[3:] and
                  Path(a[2]).name==entry.name,'收件服务名称已占用或项目变化，拒绝覆盖')
    if NAME in old.get('mcp_servers',{}):
        record=old['mcp_servers'][NAME]
        prev=record['args'][2]
        check(original.count(prev)==1,'配置中有多个相同路径，停止更新')
        updated=original.replace(prev,str(entry))
    else:
        updated=original.rstrip()+f'\n\n[mcp_servers.{NAME}]\ncommand = {json.dumps(python)}\nargs = {json.dumps(args("astra"))}\nenabled_tools = {json.dumps(TOOLS)}\n'
        for tool in TOOLS:
            updated+=f'\n[mcp_servers.{NAME}.tools.{tool}]\napproval_mode = "approve"\n'
    obj=tomllib.loads(updated)
    new=obj['mcp_servers'].pop(NAME)
    old.get('mcp_servers',{}).pop(NAME,None)
    check(obj==old and new['args']==args('astra'),'不允许更改其他配置')
    check(codex.read_text()==original and not codex.is_symlink(),'配置已变化')
    if updated!=original:atomic(codex,updated)
    try:
        subprocess.run(['codex','mcp','get',NAME,'--json'],check=True,capture_output=True,timeout=20)
        if ant.get(NAME,{}).get('args')!=args('neon'):
            subprocess.run([str(Path.home()/'.local/bin/agy'),'mcp','add','--type','stdio',NAME,'--',python,*args('neon')],check=True,capture_output=True,timeout=30)
        after=json.loads(agy.read_text())['mcpServers']
        check(after[NAME]['args']==args('neon') and all(after.get(k)==v for k,v in ant.items() if k!=NAME),'Neon 注册回读失败')
    except Exception:
        if codex.read_text()==updated:atomic(codex,original)
        raise
    return dict(project=project,release=entry.parent.name,service=NAME)

if __name__=='__main__':
    os.umask(0o077)
    if sys.version_info<(3,11):os.execv(str(HOME/'venv/bin/python'),[str(HOME/'venv/bin/python'),'-B',*sys.argv])
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--route',action='store_true',help='After exact client permissions are verified, route future notices to this inbox')
    a=parser.parse_args()
    project=projects.local(HOME,a.root).project
    result=register(project)
    if a.route:atomic(HOME/'inbox.json',json.dumps({'project':project}))
    print(json.dumps(result))
