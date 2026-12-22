"""Register an explicitly approved project, or resolve the current directory locally."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from v3 import projects
from v3_admin import HOME,HERE

def ignore(root):
    if subprocess.run(['git','-C',str(root),'rev-parse','--show-toplevel'],capture_output=True).returncode:return
    target=root/'.gitignore'
    if target.is_symlink():raise ValueError('不能编辑指向其他文件的 .gitignore')
    tracked=subprocess.check_output(['git','-C',str(root),'ls-files','--','.collab_exchange/'])
    if tracked:raise ValueError('交换目录已有已跟踪文件，停止登记')
    cmd=['git','-C',str(root),'check-ignore','-q','.collab_exchange/BOARD.json']
    if subprocess.run(cmd).returncode!=0:
        with target.open('ab') as f:f.write(b'\n# Local V3 board handoff\n/.collab_exchange/\n')
    subprocess.run(cmd,check=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['register','resolve','disable','demo','repair'])
    p.add_argument('--confirm-project')
    p.add_argument('--root',type=Path,default=Path.cwd())
    a=p.parse_args()
    root=a.root.resolve(strict=True)
    if a.action in ('register','repair'):
        if root==HERE.parent or (root/'.collab_exchange').is_symlink():p.error('请指定独立项目目录')
        ignore(root)
        if a.action=='repair' and not a.confirm_project:p.error('停用后用 --confirm-project 旧项目编号重新核对')
        b=projects.register(HOME,root,repair=a.confirm_project if a.action=='repair' else None)
    elif a.action=='demo':
        b=projects.register(HOME,HERE/'V3验收',demo=True)
    elif a.action=='disable':
        projects.disable(HOME,root)
        print('项目已停用，原记录保留')
        return
    else:b=projects.local(HOME,root)
    print(json.dumps(dict(project_id=b.project,exchange=str(b.root),board_dir=str(b.home)),ensure_ascii=False,indent=2))

if __name__=='__main__':
    os.umask(0o077)
    main()
