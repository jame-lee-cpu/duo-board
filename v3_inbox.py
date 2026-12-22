"""Pinned review-only stdio endpoint. No default scope or general-server fallback."""
import argparse
import os
from pathlib import Path
import sys

if __name__=='__main__':
    os.umask(0o077)
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from v3 import projects
    from v3.server import server
    parser=argparse.ArgumentParser()
    parser.add_argument('--role',required=True,choices=['astra','neon'])
    parser.add_argument('--project',required=True)
    args=parser.parse_args()
    home=Path.home()/'.local/share/astra-neon-board'
    projects.resolve(home,args.project,args.role)
    server(home=home,role=args.role,review_project=args.project).run(transport='stdio')
