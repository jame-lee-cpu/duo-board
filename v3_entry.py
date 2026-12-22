from pathlib import Path
import sys, runpy
sys.path.insert(0,str(Path(__file__).resolve().parent))
runpy.run_module('v3.server',run_name='__main__')
