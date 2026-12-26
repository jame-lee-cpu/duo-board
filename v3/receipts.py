"""Privacy-minimal receipts for local, explicitly dispatched executions."""
import json
import re

SCHEMA="""
CREATE TABLE IF NOT EXISTS attempts(
 id TEXT PRIMARY KEY, route TEXT NOT NULL, reason TEXT, usage TEXT, finished REAL);
CREATE TABLE IF NOT EXISTS continuations(id TEXT PRIMARY KEY, usage TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cli_optin(project TEXT PRIMARY KEY);
"""
AGY = dict(input_tokens='input_tokens',output_tokens='output_tokens',thinking_tokens='reasoning_tokens',
           cache_read_tokens='cached_tokens',total_tokens='total_tokens')
CODEX = dict(inputTokens='input_tokens',outputTokens='output_tokens',reasoningOutputTokens='reasoning_tokens',
             cachedInputTokens='cached_tokens',cacheWriteInputTokens='cache_write_tokens',totalTokens='total_tokens')


def usage(data,source):
    if not isinstance(data,dict):return None
    result={dest:data[k] for k,dest in (CODEX if source=='codex' else AGY).items()
            if type(data.get(k)) is int and 0<=data[k]<2**63}
    return dict(source=source,**result) if result else None


def category(error):
    # Never persist prompts, raw exceptions, stderr, account or conversation IDs.
    message=str(error).lower()
    if re.search(r'\beof\b',message):return 'network'
    for code,words in [
        ('location_unsupported',('location is not supported','unsupported location')),
        ('model',('model selection','unknown model')),
        ('auth',('not signed in','unauthenticated','login required')),
        ('network',('timed out','timeout','connection','network')),
        ('session',('conversation not found','no rollout','session not found')),
        ('quota',('quota','resource_exhausted','rate limit')),
        ('permission',('permission','auto-denied','denied action')),
    ]:
        if any(x in message for x in words):return code
    return 'client_error'


def parse_agy(stdout,stderr,exitcode):
    result=None
    active=False
    for line in stdout.splitlines():
        try:event=json.loads(line)
        except (ValueError,TypeError):continue
        if not isinstance(event,dict):continue
        if event.get('event') not in ('init','result'):active=True
        if event.get('event')=='result':result=event.get('result')
    if not isinstance(result,dict):
        return 'unconfirmed',category(stderr) if stderr else 'no_receipt',None
    bill=usage(result.get('usage'),'agy')
    if result.get('denied_actions'):
        actions={item.get('action') for item in result['denied_actions'] if isinstance(item,dict)}
        cause=next(('permission_'+name for name in ('mcp','command','write_file','read_file') if name in actions),'permission')
        return 'unconfirmed',cause,bill
    if exitcode==0 and result.get('status')=='SUCCESS':
        return 'submitted','client_finished',bill
    # Unknown is not permission to retry. Only a complete no-start receipt qualifies.
    never=(not active and result.get('status')=='ERROR' and type(result.get('num_turns')) is int and result['num_turns']==0
           and not result.get('conversation_id') and bill and bill.get('total_tokens')==0
           and not any(v for k,v in bill.items() if k!='source'))
    return 'failed' if never else 'unconfirmed',category(str(result.get('error') or '')+' '+stderr),bill


def route(row):
    s=row['session']
    if s.startswith('agy:'):return 'agy'
    if s.startswith('native:'):return 'codex'
    return 'desktop' if row['recipient']=='neon' else 'queue'


def enrich(db,rows):
    if not rows or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
        return
    by_id={r['id']:r for r in rows}
    ids=list(by_id)
    routed=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='routing'").fetchone()
    resumed=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='continuations'").fetchone()
    for i in range(0,len(ids),400):
        batch=ids[i:i+400]
        sql='SELECT id,route,reason,usage,finished FROM attempts WHERE id IN ('+','.join('?'*len(batch))+')'
        if routed:
            for uid,cause in db.execute('SELECT id,cause FROM routing WHERE id IN ('+','.join('?'*len(batch))+')',batch):
                by_id[uid]['session_reason']=cause
        if resumed:
            for uid,raw in db.execute('SELECT id,usage FROM continuations WHERE id IN ('+','.join('?'*len(batch))+')',batch):
                by_id[uid]['continuation']=json.loads(raw)
        for uid,via,why,raw,end in db.execute(sql,batch):
            by_id[uid].update(route=via,reason=why,usage=json.loads(raw) if raw else None,finished=end)


def summary(rows):
    groups={}
    records=list(rows)
    records.extend(dict(route='agy_resume',usage=row['continuation']) for row in rows if row.get('continuation'))
    for r in records:
        key=r.get('route') or 'legacy'
        item=groups.setdefault(key,dict(attempts=0,receipts=0,totals={},coverage={}))
        item['attempts']+=1
        bill=r.get('usage')
        if not bill:continue
        item['receipts']+=1
        for field,value in bill.items():
            if field!='source':
                item['totals'][field]=item['totals'].get(field,0)+value
                item['coverage'][field]=item['coverage'].get(field,0)+1
    return groups


def resume_usage(stream, row):
    """Validate one explicitly supplied, successful agy continuation, never its prose."""
    read=False
    results=[]
    for line in stream:
        try:event=json.loads(line)
        except ValueError:continue
        if not isinstance(event,dict):continue
        if event.get('event')=='result':
            results.append(event.get('result'))
        step=event.get('step_update') or {}
        if step.get('state')!='DONE' or step.get('tool_name')!='call_mcp_tool':continue
        params=(step.get('tool_info') or {}).get('parameters',{})
        if params.get('ServerName') not in ('astra_neon_board','astra_neon_inbox') or params.get('ToolName')!='board_read':
            continue
        args=params.get('Arguments') or {}
        if (args.get('project_id'),args.get('board_id'),args.get('focus'),args.get('delivery'))==(
                row['project'],row['board'],row['task'],row['id']):
            read=True
    if not read or len(results)!=1 or not isinstance(results[0],dict):
        raise ValueError('回执必须包含本交接号的成功读板记录与唯一结果')
    result=results[0]
    bill=usage(result.get('usage'),'agy')
    if not bill or result.get('status')!='SUCCESS' or result.get('denied_actions'):
        raise ValueError('缺少可用的已完成 CLI 用量')
    return bill
