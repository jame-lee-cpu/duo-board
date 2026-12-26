"""Run fixed MCP smoke checks via an ephemeral local Codex app-server thread, without a model turn."""
import argparse
import sys
import subprocess
import json
from pathlib import Path
import signal
import time
from contextlib import contextmanager

ROOT=Path(__file__).resolve().parents[1]/'V3验收'
sys.path.insert(0,str(ROOT.parent))
from v3 import paging
NAME='astra_neon_board'

@contextmanager
def client(name=NAME):
    count={'astra_neon_board':6,'astra_neon_inbox':4}[name]
    proc=subprocess.Popen(['codex','app-server'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,cwd=ROOT,start_new_session=True)
    counter=0
    def send(data):
        proc.stdin.write(json.dumps(data,ensure_ascii=False)+'\n')
        proc.stdin.flush()
    def rpc(method,**params):
        nonlocal counter
        counter+=1
        send(dict(method=method,id=counter,params=params))
        for line in proc.stdout:
            msg=json.loads(line)
            if msg.get('method') and 'id' in msg:
                raise RuntimeError('请在客户端检查待批准请求：'+msg['method'])
            if msg.get('id')==counter:
                if 'error' in msg:raise RuntimeError(str(msg['error'])[:350])
                return msg['result']
        raise RuntimeError('app-server 退出')
    previous=signal.signal(signal.SIGALRM,lambda *_: (_ for _ in ()).throw(TimeoutError('本机服务超时')))
    signal.alarm(50)
    try:
        rpc('initialize',clientInfo=dict(name='duo_doctor',title='Duo doctor',version='0.1'),capabilities={'experimentalApi':True})
        send(dict(method='initialized',params={}))
        tid=rpc('thread/start',ephemeral=True,cwd=str(ROOT),sandbox='read-only',approvalPolicy='never')['thread']['id']
        for _ in range(12):
            servers=rpc('mcpServerStatus/list',threadId=tid,serverName=name)['data']
            if servers and len(servers[0].get('tools',{}))==count:break
            time.sleep(.5)
        else:raise RuntimeError('未发现该服务的全部工具')
        print('Codex MCP tools',sorted(servers[0]['tools']))
        def call(tool,**kwargs):
            if 'project_id' not in kwargs:
                kwargs['project_id']=json.loads((ROOT/'BOARD.json').read_text())['project_id']
            obj=rpc('mcpServer/tool/call',threadId=tid,server=name,tool=tool,arguments=kwargs)
            if obj.get('isError'):raise ValueError(obj['content'][0]['text'][:200])
            value=json.loads(obj['content'][0]['text'])
            if 'page_id' not in value:return value
            parts=[value]
            while not parts[-1]['complete']:
                args=dict(project_id=kwargs['project_id'],board_id=kwargs['board_id'],**paging.cursor(parts[-1]))
                out=rpc('mcpServer/tool/call',threadId=tid,server=name,tool='board_read',arguments=args)
                if out.get('isError'):raise ValueError(out['content'][0]['text'][:200])
                parts.append(json.loads(out['content'][0]['text']))
            return paging.combine(parts)
        call.thread_id=tid
        yield call
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM,previous)
        proc.stdin.close()
        try:proc.wait(timeout=4)
        except subprocess.TimeoutExpired:proc.terminate()
        proc.stdout.close()

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('step',choices=['list','start','finish'])
    args=p.parse_args()
    with client() as call:
        print(call('board_list'))
        if args.step=='start':
            print(call('board_create',board_id='v3-hello',request_id='doctor-create',topic='双端验收：只读合成测试卡，各自提出一种验证白板的办法。',blind=True))
            print(call('board_post',board_id='v3-hello',request_id='doctor-a',kind='proposal',text='Astra 独立建议：覆盖同名文件后验证旧版本。核验词 雪松-817。',artifacts=['样本.txt']))
        elif args.step=='finish':
            result=call('board_read',board_id='v3-hello',verify=True)
            assert not result['board']['blind']
            print(result)
            call('board_read',board_id='v3-hello',ack=result['through'])
            print(call('board_post',board_id='v3-reverse',request_id='reply-to-neon',kind='message',text='Astra 已收到反向建板，核验完成。'))
