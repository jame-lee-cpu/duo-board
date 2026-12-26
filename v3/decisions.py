"""Issue histories reconstructed from immutable, board-local events."""
import json
import re

OUTCOMES = ('accepted','changes_requested','rejected','inconclusive')
STATES = ('open','confirmed','partial','refuted','deferred','insufficient','fixed')

def require(ok,reason):
    if not ok: raise ValueError(reason)

def issues(events):
    current={}
    for e in events:
        if e['kind']!='issue':continue
        data=e['body']
        if isinstance(data,str):data=json.loads(data)
        prev=current.get(data['id'],{})
        current[data['id']]=dict(data,seq=e['seq'],by=e['actor'],
            author=prev.get('author',e['actor']),title=prev.get('title',data['text']),
            history=prev.get('history',[])+[e['seq']])
    return current

def issue(board,bid,request,text,detail):
    """Compare-and-swap per ID. Resolving a problem requires an independent accepted fix."""
    require(not board.text_only,'受限收件入口不能裁定问题')
    require(isinstance(detail,dict) and not set(detail)-{'id','version','state','refs'},'问题字段错误')
    ident=detail.get('id')
    require(isinstance(ident,str) and re.fullmatch('[A-Za-z0-9_-]{1,64}',ident),'问题编号错误')
    version=detail.get('version',0)
    state=detail.get('state','open')
    refs=detail.get('refs',[])
    require(isinstance(text,str) and 0<len(text.strip())<=4000,'需要问题标题或判断理由')
    require(type(version)==int and version>=0 and state in STATES,'问题状态或版本错误')
    require(type(refs)==list and len(refs)<=32 and all(type(x)==int and x>0 for x in refs),'引用错误')
    def apply(db):
        require(not board.get(db,bid)['blind'],'等待独立提案揭示')
        prev=issues(db.execute("SELECT seq,actor,kind,body FROM events WHERE board=? AND kind='issue' ORDER BY seq",(bid,))).get(ident)
        require(version==(prev['version'] if prev else 0),'问题已变化，先读板')
        require(prev or state=='open','需要先登记问题')
        evidence=[]
        for ref in refs:
            row=db.execute('SELECT kind,body,actor FROM events WHERE board=? AND seq=?',(bid,ref)).fetchone()
            require(row,'证据不在本板')
            evidence.append((row[0],json.loads(row[1]),row[2]))
        if state in ('confirmed','partial','refuted'):
            require(prev['author']!=board.actor,'应由另一方核验问题')
            require(any(k in ('evidence','verify','deliver','holdout_result') for k,_,_ in evidence),'需要明确证据')
        body=dict(id=ident,version=version+1,state=state,text=text,refs=refs)
        if state=='fixed':
            require(prev['state']=='confirmed','先独立证实问题')
            fixes=[d for k,d,_ in evidence if k=='verify' and d.get('verdict')=='accepted']
            require(len(fixes)==1,'需引用一次通过的修复验收')
            task=fixes[0]['task']
            origin=db.execute("SELECT body FROM events WHERE board=? AND kind='task' AND json_extract(body,'$.task')=?",(bid,task)).fetchone()
            require(origin and set(json.loads(origin[0]).get('refs',[])).intersection(prev['history']),'修复任务必须引用此问题的事件')
            job=db.execute('SELECT holder FROM jobs WHERE board=? AND task=?',(bid,task)).fetchone()
            require(job and job[0]!=board.actor,'修复人不能自行宣告闭环')
            body.update(fixer=job[0],task=task)
        seq=board.log(db,bid,'issue',body)
        return dict(seq=seq,version=version+1,state=state)
    return board.write(bid,request,'issue',[text,detail],apply)
