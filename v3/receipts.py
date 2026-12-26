"""Privacy-minimal receipts for local, explicitly dispatched executions."""
import json

SCHEMA="""
CREATE TABLE IF NOT EXISTS attempts(
 id TEXT PRIMARY KEY, route TEXT NOT NULL, reason TEXT, usage TEXT, finished REAL);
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
    for code,words in [
        ('location_unsupported',('location is not supported','unsupported location')),
        ('permission',('permission','auto-denied','denied action')),
        ('model',('model selection','unknown model')),
        ('auth',('not signed in','unauthenticated','login required')),
        ('network',('eof','timed out','timeout','connection','network')),
        ('session',('conversation not found','no rollout','session not found')),
        ('quota',('quota','resource_exhausted','rate limit')),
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
        if event.get('event')=='step_update':active=True
        if event.get('event')=='result':result=event.get('result')
    if not isinstance(result,dict):
        return 'unconfirmed',category(stderr) if stderr else 'no_receipt',None
    bill=usage(result.get('usage'),'agy')
    if result.get('denied_actions'):
        return 'unconfirmed','permission',bill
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
    for i in range(0,len(ids),400):
        batch=ids[i:i+400]
        sql='SELECT id,route,reason,usage,finished FROM attempts WHERE id IN ('+','.join('?'*len(batch))+')'
        for uid,via,why,raw,end in db.execute(sql,batch):
            by_id[uid].update(route=via,reason=why,usage=json.loads(raw) if raw else None,finished=end)


def summary(rows):
    groups={}
    for r in rows:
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
