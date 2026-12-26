"""Use two real MCP subprocesses, no model calls and no application credentials."""
from contextlib import AsyncExitStack
from pathlib import Path
import asyncio
import json
import sys
import tempfile
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from v3 import projects,paging
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ENTRY=Path(__file__).resolve().parents[1]/'v3_entry.py'
TOOLS={'board_read','board_list','board_post','board_create','board_claim','board_decide'}

async def connect(stack,root,role,home,scope=None):
    command=StdioServerParameters(command=sys.executable,args=['-I','-B',str(ENTRY),'--registry','--role',role,'--home',str(home)]+(['--review-project',scope] if scope else []))
    streams=await stack.enter_async_context(stdio_client(command))
    client=await stack.enter_async_context(ClientSession(*streams))
    await client.initialize()
    assert {x.name for x in (await client.list_tools()).tools}==(TOOLS-{'board_create','board_decide'} if scope else TOOLS)
    return client

async def call(client,name,expect=False,**args):
    args.setdefault('project_id',client.project_id)
    result=await client.call_tool(name,args)
    assert bool(result.isError)==expect, str(result.content)[:400]
    if expect:return
    first=json.loads(result.content[0].text)
    if 'page_id' not in first:return first
    parts=[first]
    while not parts[-1]['complete']:
        item=await client.call_tool('board_read',dict(project_id=args['project_id'],board_id=args['board_id'],**paging.cursor(parts[-1])))
        assert not item.isError
        parts.append(json.loads(item.content[0].text))
    return paging.combine(parts)

async def main():
    with tempfile.TemporaryDirectory() as temp:
        home=Path(temp)/'store'
        root=Path(temp)/'demo'
        root.mkdir()
        first_project=projects.register(home,root)
        (first_project.root/'sample.txt').write_text('version one')
        async with AsyncExitStack() as stack:
            a=await connect(stack,root,'astra',home)
            n=await connect(stack,root,'neon',home)
            a.project_id=n.project_id=first_project.project
            another=Path(temp)/'second'
            another.mkdir()
            second=projects.register(home,another)
            assert not (await call(n,'board_list',project_id=second.project))['boards']
            await call(n,'board_list',True,project_id='0'*24)
            import v3_handoff as h
            import time, uuid
            from contextlib import closing
            h.endpoint(home,a.project_id,'neon',str(uuid.uuid4()))
            with closing(h.database(home)) as db,db:
                db.execute("INSERT INTO service VALUES('sidecar',?)",(time.time(),))
            await call(a,'board_create',board_id='test-wake',request_id='test-wake',topic='synthetic',blind=True)
            post=dict(board_id='test-wake',request_id='test-notify',kind='proposal',text='hidden',wake=True)
            assert (await call(a,'board_post',**post))['handoff']['status']=='scheduled'
            assert (await call(a,'board_post',**post))['duplicate']
            assert len(h.show(home,first_project)['deliveries'])==1
            with closing(h.database(home)) as db,db:db.execute('DELETE FROM service')
            bid=dict(board_id='round')
            await call(a,'board_create',**bid,request_id='start',topic='Check',blind=True)
            first_args=dict(**bid,request_id='one',kind='proposal',text='ALPHA-hidden',artifacts=['sample.txt'],wake=True)
            assert (await call(a,'board_post',**first_args))['handoff']['status']=='check_required'
            retry=await call(a,'board_post',**first_args)
            assert retry['duplicate'] and retry['handoff']['transport']=='unsent'
            h.heartbeat(home)
            recovered=await call(a,'board_post',**first_args,recover=True)
            uid=recovered['handoff']['id']
            assert (await call(a,'board_post',**first_args,recover=True))['handoff']['status']=='check_required'
            scoped=await connect(stack,root,'neon',home,a.project_id)
            scoped.project_id=a.project_id
            await call(scoped,'board_list',True,project_id=second.project)
            await call(scoped,'board_claim',True,**bid,request_id='file-lock',task='any',paths=['sample.txt'])
            await call(scoped,'board_post',True,**bid,request_id='no-upload',kind='proposal',text='no',artifacts=['sample.txt'])
            await call(scoped,'board_post',True,**bid,request_id='no-task',kind='task',task='other',to='astra',text='no')
            await call(scoped,'board_post',True,**bid,request_id='wake-scope',kind='proposal',text='no',wake=True)
            view=await call(scoped,'board_read',**bid,focus='@blind',delivery=uid)
            assert view['handoff'][0]['phase']=='read'
            await call(scoped,'board_read',**bid,focus='@blind',stage='research',delivery=uid)
            brief=await call(a,'board_read',**bid,status_only=True)
            assert 'events' not in brief and brief['handoff'][0]['phase']=='research'
            await call(a,'board_post',True,**bid,request_id='reject',kind='message',text='no',wake=True)
            first=await call(n,'board_read',**bid)
            assert 'ALPHA-hidden' not in str(first) and 'sample.txt' not in str(first)
            await call(scoped,'board_post',**bid,request_id='two',kind='proposal',text='BETA',first=True)
            (first_project.root/'sample.txt').write_text('version two')
            visible=await call(n,'board_read',**bid,since=first['through'],verify=True)
            assert [x['body']['text'] for x in visible['events']]==['ALPHA-hidden','BETA']
            f=visible['events'][0]['body']['artifacts'][0]['files'][0]
            assert f['verified'] and Path(f['snapshot']).read_text()=='version one'
            await call(n,'board_read',**bid,ack=visible['through'])
            await call(n,'board_post',**bid,request_id='offer',kind='task',text='work',task='job',to='astra')
            assert (await call(a,'board_list'))['boards'][0]['inbox']==['job']
            ctx=await call(a,'board_read',**bid,focus='job')
            assert ctx['context']['history'][-1]['body']['text']=='BETA'
            lease=await call(a,'board_claim',**bid,request_id='take',task='job',paths=['sample.txt'],outputs=['candidate.py'])
            (first_project.root/'candidate.py').write_text('print(123)')
            await call(a,'board_post',**bid,request_id='deliver',kind='deliver',text='ok',artifacts=['candidate.py'],task='job',epoch=lease['epoch'])
            await call(n,'board_post',**bid,request_id='check',kind='verify',text='verified',task='job',epoch=lease['epoch'])
            assert (await call(a,'board_decide',**bid,request_id='vote',decision='choose B',dissent='keep A'))['kind']=='suggested'
            await call(n,'board_create',board_id='other',request_id='second',topic='reverse',blind=False)
            await call(a,'board_post',board_id='other',request_id='reverse',kind='message',text='ok')
            assert (await call(n,'board_read',board_id='other'))['events'][-1]['body']['text']=='ok'
            await call(n,'board_create',project_id=second.project,board_id='round',request_id='start',topic='other',blind=False)
            assert (await call(a,'board_read',project_id=second.project,**bid))['board']['topic']=='other'
            assert (await call(a,'board_read',**bid))['board']['topic']=='Check'
            # No live dispatch. Exercise both positive and negative scoped operations.
            await call(a,'board_post',**bid,request_id='scope-offer',kind='task',text='text only',task='reply',to='neon')
            await call(scoped,'board_list')
            context=await call(scoped,'board_read',**bid,focus='reply')
            assert context['context']['task']['text']=='text only'
            await call(scoped,'board_claim',True,**bid,request_id='scope-lock',task='reply',paths=['sample.txt'])
            lease=await call(scoped,'board_claim',**bid,request_id='scope-take',task='reply')
            delivery=dict(**bid,kind='deliver',task='reply',epoch=lease['epoch'],text='done')
            await call(scoped,'board_post',True,**delivery,request_id='scope-upload',artifacts=['sample.txt'])
            await call(scoped,'board_post',**delivery,request_id='scope-done')
            status=await call(a,'board_read',**bid,status_only=True)
            assert any(r['task']=='reply' and r['phase']=='delivered' for r in status['handoff'])
            assert status['stats']['participants']['neon']['tasks_delivered']>=1
            await call(a,'board_post',**bid,request_id='file-offer',kind='task',text='file contract',task='filejob',to='neon',paths=['sample.txt'],outputs=['cand2.py'])
            await call(scoped,'board_claim',True,**bid,request_id='scope-file-deny',task='filejob')
            flease=await call(n,'board_claim',**bid,request_id='main-file-take',task='filejob',paths=['sample.txt'],outputs=['cand2.py'])
            (first_project.root/'cand2.py').write_text('print(456)')
            await call(n,'board_post',**bid,request_id='main-file-done',kind='deliver',text='file ok',artifacts=['cand2.py'],task='filejob',epoch=flease['epoch'])
            issue=dict(kind='issue',text='regression',detail=dict(id='Q1',state='open'))
            await call(scoped,'board_post',True,**bid,request_id='blocked-issue',**issue)
            opened=await call(a,'board_post',**bid,request_id='issue',**issue)
            assert opened['version']==1
            await call(a,'board_post',**bid,request_id='review',kind='verify',task='reply',epoch=lease['epoch'],
                       verdict='changes_requested',text='needs another pass')
            receipt=await call(n,'board_read',**bid,status_only=True)
            assert receipt['stats']['reviews']['changes_requested']==1
            await call(scoped,'board_read',True,**bid,recall='anything')
            await call(a,'board_post',True,**bid,request_id='no-approval',kind='memory',text='approve',
                       detail=dict(id='X',action='approve',version=1))
            text='示例 👩🏽‍💻 𝄞 é\n'*1500
            receipt=await call(n,'board_post',**bid,kind='message',text=text,request_id='long-text')
            assert await call(a,'board_read',**bid,event_seq=receipt['seq'])==text
            page=await call(a,'board_read',**bid,since=receipt['seq']-1)
            assert page['events'][0]['body']['text']==text
            projects.disable(home,another)
            await call(n,'board_list',True,project_id=second.project)
            print('PASS: three stdio servers, scoped review, six tools, recovery, status, candidate outputs, blind reveal, read ack, retained file, claim, verification, reverse')
if __name__=='__main__':asyncio.run(main())
