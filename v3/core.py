"""One local database per bound project. SQLite is authoritative, exports are derived."""
from contextlib import closing
from html import escape
from pathlib import Path
import json
import os
import re
import sqlite3
import tempfile
import time
from . import assets, metrics, tracking, decisions, memory, paging

ROLES=('astra','neon')
KINDS=('proposal','message','challenge','idea','evidence','task','progress','deliver','verify')
SCHEMA="""
CREATE TABLE IF NOT EXISTS boards(id TEXT PRIMARY KEY,topic TEXT,mode TEXT,blind INT,created REAL);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,board TEXT,actor TEXT,kind TEXT,body TEXT,at REAL);
CREATE INDEX IF NOT EXISTS event_board ON events(board,seq);
CREATE TABLE IF NOT EXISTS sealed(board TEXT,actor TEXT,body TEXT,PRIMARY KEY(board,actor));
CREATE TABLE IF NOT EXISTS calls(actor TEXT,request TEXT,hash TEXT,result TEXT,PRIMARY KEY(actor,request));
CREATE TABLE IF NOT EXISTS cursors(board TEXT,role TEXT,seen INTEGER,PRIMARY KEY(board,role));
CREATE TABLE IF NOT EXISTS jobs(board TEXT,task TEXT,recipient TEXT,state TEXT,holder TEXT,epoch INTEGER,expires REAL,paths TEXT,base TEXT,PRIMARY KEY(board,task));
CREATE TABLE IF NOT EXISTS task_specs(board TEXT,task TEXT,spec TEXT NOT NULL,PRIMARY KEY(board,task));
CREATE TABLE IF NOT EXISTS choices(board TEXT,version INT,PRIMARY KEY(board));
"""

def check(ok,msg):
    if not ok:raise ValueError(msg)

def key(s):
    check(isinstance(s,str) and re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}',s),'无效编号')
    return s

def content(s):
    check(isinstance(s,str) and s.strip() and len(s)<=200000,'正文须为 1–200000 字符')
    return s

def atomic(path,text):
    with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False,encoding='utf8') as f:
        f.write(text)
    os.replace(f.name,path)

def overlap(a,b):
    return a==b or a.startswith(b+'/') or b.startswith(a+'/')

def check_locks(db, paths, outputs, shared):
    """Only new file contracts share baseline reads. Legacy locks remain exclusive."""
    requested={assets.path_key(x):shared for x in paths}
    requested.update({assets.path_key(x):False for x in outputs})
    for row in db.execute("""SELECT j.paths,s.spec FROM jobs j LEFT JOIN task_specs s
            ON j.board=s.board AND j.task=s.task
            WHERE j.state IN ('claimed','working') AND j.expires>?""",(time.time(),)):
        spec=json.loads(row[1] or '{}')
        readers={assets.path_key(x) for x in spec.get('paths',[])} if spec.get('shared_reads') else set()
        for path in json.loads(row[0]):
            old=assets.path_key(path)
            for name,read in requested.items():
                if read and old==name and old in readers:continue
                check(not overlap(name,old),'其他任务占用该文件或目录')


class Board:
    def __init__(self,home,root,actor):
        check(actor in (*ROLES,'user'),'角色无效')
        self.root=Path(root).resolve(strict=True)
        check(self.root.is_dir() and self.root not in (Path.home(),Path('/')),'需要明确项目目录')
        self.actor=actor
        self.text_only=False
        self.origin='本地工具'
        self.project=assets.digest(os.fsencode(self.root))[:24]
        self.home=Path(home).resolve()/'projects'/self.project
        self.store=self.home/'blobs'
        self.store.mkdir(mode=0o700,parents=True,exist_ok=True)
        check(not self.home.is_relative_to(self.root) and self.store.resolve()==self.store,'白板存储必须与项目隔离')
        self.database=self.home/'board.sqlite'
        # Serialize first WAL migration across CLI and desktop processes.
        import fcntl
        with (self.home/'.schema.lock').open('a') as lock, closing(self.connect()) as db:
            fcntl.flock(lock,fcntl.LOCK_EX)
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA+tracking.SCHEMA+memory.SCHEMA+paging.SCHEMA)

    def connect(self):
        db=sqlite3.connect(self.database,timeout=10,isolation_level=None)
        db.row_factory=sqlite3.Row
        return db

    def log(self,db,board,kind,body,role=None):
        if role is None:body=dict(body,origin=self.origin)
        return db.execute('INSERT INTO events(board,actor,kind,body,at) VALUES(?,?,?,?,?)',
                          (board,role or self.actor,kind,assets.canonical(body),time.time())).lastrowid

    def get(self,db,board):
        row=db.execute('SELECT * FROM boards WHERE id=?',(key(board),)).fetchone()
        check(row,'当前绑定项目没有此白板')
        return dict(row)

    def _spec(self,db,board,task):
        row=db.execute('SELECT spec FROM task_specs WHERE board=? AND task=?',(board,task)).fetchone()
        return json.loads(row[0]) if row else {}

    def write(self,board,request,operation,payload,action,prepare=None):
        key(board)
        key(request)
        fp=assets.digest(assets.canonical([board,operation,payload]).encode())
        def prior(db):
            row=db.execute('SELECT hash,result FROM calls WHERE actor=? AND request=?',(self.actor,request)).fetchone()
            if row:
                check(fp==row[0],'同一请求编号对应了不同操作')
                return dict(json.loads(row[1]),duplicate=True)
        with closing(self.connect()) as db:
            existing=prior(db)
            if existing:return existing
            if prepare:prepare(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                existing=prior(db)
                if existing:return existing
                result=action(db)
                result.update(board=board,project=self.project,observer=str(self.home/(board+'.html')))
                db.execute('INSERT INTO calls VALUES(?,?,?,?)',(self.actor,request,fp,assets.canonical(result)))
        try:self.export(board)
        except (OSError,sqlite3.Error):result['warning']='已提交，导出失败；请重新导出，不要重发'
        return result

    def create(self,board,request_id,topic,mode='brainstorm',blind=True):
        check(board==board.lower() and board!='decisions','白板编号只用小写，保留 decisions')
        check(mode in ('brainstorm','review','build') and type(blind)==bool,'模式无效')
        def apply(db):
            check(not db.execute('SELECT 1 FROM boards WHERE id=?',(board,)).fetchone(),'房间已存在')
            db.execute('INSERT INTO boards VALUES(?,?,?,?,?)',(board,content(topic),mode,blind,time.time()))
            self.log(db,board,'created',dict(mode=mode,blind=blind))
            return dict(blind=blind)
        return self.write(board,request_id,'create',[topic,mode,blind],apply)

    def post(self,board,request_id,kind,text,artifacts=None,pin=False,to=None,task=None,epoch=None,*,wake=False,first=False,refs=None,paths=None,outputs=None,usage=None,verdict=None,edition=None):
        check(kind in KINDS,'卡片类型无效')
        content(text)
        artifact_paths=artifacts or []
        check(isinstance(artifact_paths,list) and len(artifact_paths)<=16 and type(pin)==bool,'材料清单无效')
        payload=[kind,text,artifact_paths,pin,to,task,epoch]
        refs=refs or []
        check(type(refs)==list and len(refs)<=32 and all(type(i)==int and i>0 for i in refs) and
              (not refs or kind=='task'),'只能为任务指定至多 32 个本板公开事件编号')
        if refs or first or wake:payload.extend([refs,first,wake])
        task_paths=paths or []
        task_outputs=outputs or []
        check(type(task_paths)==list and type(task_outputs)==list and len(task_paths)+len(task_outputs)<=64,'文件任务路径清单无效')
        if task_paths or task_outputs:
            check(kind=='task','仅任务卡可声明文件契约')
            payload.extend(['file_spec',task_paths,task_outputs])
        clean_usage=None
        if usage is not None:
            check(isinstance(usage,dict) and len(usage)<=12,'用量回执无效')
            allowed_num={'input_tokens','output_tokens','cached_tokens','total_tokens','cost_usd'}
            allowed_str={'source','model','unit'}
            clean_usage={}
            for k,v in usage.items():
                if k in allowed_num:
                    check(type(v) in (int,float) and v>=0,'用量数值无效')
                    clean_usage[k]=v
                elif k in allowed_str:
                    check(isinstance(v,str) and len(v)<=80,'用量说明无效')
                    clean_usage[k]=v
                else:
                    raise ValueError('用量字段不受支持')
            check(bool(clean_usage),'用量回执不能为空')
            payload.extend(['usage',clean_usage])
        body={'text':text}
        if verdict is not None:
            check(kind=='verify' and verdict in decisions.OUTCOMES,'无效验收结论')
            payload.extend(['verdict',verdict])
            body['verdict']=verdict
        if edition is not None:
            check(kind in ('verify','evidence') and edition in ('candidate','integrated','release'),'无效产物阶段')
            payload.extend(['edition',edition])
            body['edition']=edition
        if refs:body['refs']=refs
        if clean_usage:body['usage']=clean_usage
        task_spec={}
        def build_task_spec():
            if not (task_paths or task_outputs):return {}
            norm_paths=[assets.path_key(n) for n in task_paths]
            norm_outputs=[assets.path_key(n) for n in task_outputs]
            check(len(set(norm_paths+norm_outputs))==len(norm_paths)+len(norm_outputs),'基线与候选路径必须分开')
            offer_base={}
            for p in task_paths:
                h=assets.base_hash(self.root,p)
                check(h is not None and h!='directory','基线文件必须存在且不能为目录')
                offer_base[p]=h
            for n in task_outputs:
                rel=assets.relative(n)
                check(rel.suffix.lower()[1:] in assets.TYPES,'候选输出类型不受支持')
                check(assets.base_hash(self.root,n) is None,'候选输出必须使用全新路径')
            return dict(file_task=True,shared_reads=True,paths=list(task_paths),outputs=list(task_outputs),offer_base=offer_base)
        def intent(db,name,peer):
            if wake:
                db.execute('INSERT INTO intents VALUES(?,?,?,?,?)',(board,name,peer,request_id,time.time()))
        def validate(db):
            b=self.get(db,board)
            if first or (kind=='proposal' and wake):
                check(kind=='proposal' and b['blind'],'首轮已经揭示，拒绝迟到的首投')
            if kind=='proposal' and not b['blind'] and db.execute(
                "SELECT 1 FROM events WHERE board=? AND kind='created' AND json_extract(body,'$.blind')=1",(board,)).fetchone():
                check(False,'盲投已经揭示，后续提议请使用 idea 或 message')
            if b['blind']:
                check(kind=='proposal','请先各自提交首轮提案')
                check(not db.execute('SELECT 1 FROM sealed WHERE board=? AND actor=?',(board,self.actor)).fetchone(),'本轮已封存')
            if kind=='task':
                check(to in ROLES and to!=self.actor and key(task),'需指定对方与任务编号')
                check(not db.execute('SELECT 1 FROM jobs WHERE board=? AND task=?',(board,task)).fetchone(),'任务号已存在，请读取原任务')
                for seq in refs:
                    check(db.execute('SELECT 1 FROM events WHERE board=? AND seq=?',(board,seq)).fetchone(),'引用必须是本板已公开事件')
            elif kind in ('progress','deliver','verify'):
                job=db.execute('SELECT * FROM jobs WHERE board=? AND task=?',(board,key(task))).fetchone()
                check(job,'任务不存在')
                jspec=self._spec(db,board,task)
                check(not self.text_only or not (json.loads(job['paths']) or jspec.get('file_task')),'收件入口不能修改文件租约任务')
                if kind=='verify':
                    hold=db.execute("SELECT 1 FROM events WHERE board=? AND kind='holdout' AND json_extract(body,'$.task')=?",(board,task)).fetchone()
                    if hold:
                        check(verdict is not None,'隐藏验收任务必须明确复核结论')
                        if verdict=='accepted':
                            last=db.execute("SELECT body FROM events WHERE board=? AND kind='holdout_result' AND json_extract(body,'$.task')=? AND json_extract(body,'$.epoch')=? ORDER BY seq DESC LIMIT 1",(board,task,epoch)).fetchone()
                            check(last and json.loads(last[0])['verdict']=='pass','缺少对应交付的隐藏验收通过回执')
                    check(job['state']=='delivered' and self.actor!=job['holder'] and epoch==job['epoch'],'只能核验对方已交付的指定版本')
                else:
                    self.holds(job,epoch)
                return job
            else:check(not any(x is not None for x in (epoch,task,to)),'此卡片无需任务字段')
        def prepare(db):
            nonlocal task_spec
            validate(db)
            if kind=='task' and (task_paths or task_outputs):
                task_spec=build_task_spec()
            if artifact_paths:body['artifacts']=[assets.snapshot(self.root,self.store,n,pin) for n in artifact_paths]
        def apply(db):
            nonlocal task_spec
            job=validate(db)
            if self.get(db,board)['blind']:
                db.execute('INSERT INTO sealed VALUES(?,?,?)',(board,self.actor,assets.canonical(dict(body,origin=self.origin))))
                rows=db.execute('SELECT actor,body FROM sealed WHERE board=? ORDER BY rowid',(board,)).fetchall()
                if len(rows)<2:
                    intent(db,'@blind','neon' if self.actor=='astra' else 'astra')
                    return dict(sealed=True)
                for who,raw in rows:self.log(db,board,'proposal',json.loads(raw),who)
                db.execute('DELETE FROM sealed WHERE board=?',(board,))
                db.execute('UPDATE boards SET blind=0 WHERE id=?',(board,))
                return dict(sealed=False,revealed=True)
            if kind=='task':
                if task_paths or task_outputs:
                    task_spec=build_task_spec()
                db.execute("INSERT INTO jobs VALUES(?,?,?,'offered',NULL,0,0,'[]','{}')",(board,task,to))
                if task_spec:
                    db.execute('INSERT INTO task_specs VALUES(?,?,?)',(board,task,assets.canonical(task_spec)))
                body.update(task=task,to=to)
                if task_spec:body['spec']=task_spec
                intent(db,task,to)
            if job:
                body.update(task=task,epoch=epoch)
                state={'deliver':'delivered','verify':'verified','progress':'working'}[kind]
                if kind=='deliver':
                    baseline=json.loads(job['base'])
                    produced={f['path']:f for a in body.get('artifacts',[]) for f in a['files']}
                    for n in set(json.loads(job['paths']))-set(baseline):
                        f=produced.get(n)
                        check(f and f['method']!='reference' and assets.base_hash(self.root,n)==f['sha256'],
                              '必须附上与独占候选路径一致的冻结文件')
                    for n,sha in baseline.items():
                        check(assets.base_hash(self.root,n)==sha,'原件已变，请改发独立冲突副本并重新核对基线')
                if kind=='progress':tracking.stage(db,board,task,self.actor,'working',text[:180])
                else:
                    tracking.log_stage(db,board,task,self.actor,state)
                    db.execute('DELETE FROM stages WHERE board=? AND task=?',(board,task))
                db.execute('UPDATE jobs SET state=? WHERE board=? AND task=?',(state,board,task))
            seq=self.log(db,board,kind,body)
            return dict(seq=seq,versions=[x['version'] for x in body.get('artifacts',[])])
        return self.write(board,request_id,'post',payload,apply,prepare)

    def holds(self,job,epoch):
        check(job['holder']==self.actor and job['epoch']==epoch and type(epoch)==int and
              job['state'] in ('claimed','working') and job['expires']>time.time(),'认领已失效、版本不符或不属于你')

    def claim(self,board,request_id,task,action='take',paths=None,ttl=900,epoch=None,outputs=None):
        key(task)
        paths=paths or []
        check(isinstance(paths,list) and len(paths)<=64 and type(ttl)==int and 10<=ttl<=3600,'租期为10到3600秒')
        outputs=outputs or []
        check(type(outputs)==list and len(paths)+len(outputs)<=64 and (not outputs or action=='take'),'输出只允许首次认领时指定')
        locked=paths+outputs
        normalized=[assets.path_key(n) for n in locked]
        check(len(set(normalized))==len(normalized),'基线与候选路径必须分开')
        def apply(db):
            self.get(db,board)
            job=db.execute('SELECT * FROM jobs WHERE board=? AND task=?',(board,task)).fetchone()
            check(job and self.actor==job['recipient'],'没有给你的任务')
            spec=self._spec(db,board,task)
            is_file_task=bool(spec.get('file_task'))
            check(not self.text_only or not (locked or json.loads(job['paths']) or is_file_task),'收件入口不能操作文件租约')
            end=time.time()+ttl
            version=job['epoch']
            eff_paths=list(paths)
            eff_outputs=list(outputs)
            eff_locked=list(locked)
            if action=='take':
                check(job['state']=='offered' or (job['state'] in ('claimed','working') and job['expires']<=time.time()),'任务已被认领或完成')
                if is_file_task:
                    spec_paths=spec.get('paths',[])
                    spec_outputs=spec.get('outputs',[])
                    if paths or outputs:
                        check({assets.path_key(x) for x in paths}=={assets.path_key(x) for x in spec_paths} and
                              {assets.path_key(x) for x in outputs}=={assets.path_key(x) for x in spec_outputs},
                              '文件任务认领路径须与任务契约一致')
                    eff_paths=list(spec_paths)
                    eff_outputs=list(spec_outputs)
                    eff_locked=eff_paths+eff_outputs
                check_locks(db,eff_paths,eff_outputs,spec.get('shared_reads',False))
                for n in eff_outputs:
                    check(assets.base_hash(self.root,n) is None,'候选输出必须使用全新路径')
                base={p:assets.base_hash(self.root,p) for p in eff_paths}
                check('directory' not in base.values(),'请逐个声明具体文件，目录整体不能核对基线')
                if is_file_task:
                    for p,expected in spec.get('offer_base',{}).items():
                        check(base.get(p)==expected,'基线文件在派发后已变更，请先核对基线')
                version+=1
                db.execute("UPDATE jobs SET state='claimed',holder=?,epoch=?,expires=?,paths=?,base=? WHERE board=? AND task=?",
                           (self.actor,version,end,assets.canonical(eff_locked),assets.canonical(base),board,task))
            else:
                check(action in ('renew','release') and not paths,'续租或释放不能替换路径')
                self.holds(job,epoch)
                if action=='release':
                    end=0
                    db.execute("UPDATE jobs SET state='offered',expires=0,holder=NULL,paths='[]',base='{}' WHERE board=? AND task=?",(board,task))
                else:db.execute('UPDATE jobs SET expires=? WHERE board=? AND task=?',(end,board,task))
            if action=='take':
                tracking.stage(db,board,task,self.actor,'claimed')
            elif action=='release':
                tracking.log_stage(db,board,task,self.actor,'released')
                db.execute('DELETE FROM stages WHERE board=? AND task=?',(board,task))
            seq=self.log(db,board,action,dict(task=task,epoch=version,expires=end,paths=eff_paths,outputs=eff_outputs))
            return dict(seq=seq,epoch=version,expires=end,paths=eff_paths,outputs=eff_outputs)
        return self.write(board,request_id,'claim',[task,action,paths,ttl,epoch]+([outputs] if outputs else []),apply)

    def decide(self,board,request_id,decision,dissent='',owner='',version=0):
        content(decision)
        check(type(version)==int and isinstance(dissent,str) and owner in ('',*ROLES),'决定参数无效')
        def apply(db):
            check(not self.get(db,board)['blind'],'未揭示，不能提前决定')
            row=db.execute('SELECT version FROM choices WHERE board=?',(board,)).fetchone()
            check((row[0] if row else 0)==version,'决议版本已变化')
            db.execute('INSERT OR REPLACE INTO choices VALUES(?,?)',(board,version+1))
            body=dict(text=decision,dissent=dissent,owner=owner,version=version+1)
            kind='confirmed' if self.actor=='user' else 'suggested'
            return dict(seq=self.log(db,board,kind,body),version=version+1,kind=kind)
        return self.write(board,request_id,'decide',[decision,dissent,owner,version],apply)

    def listing(self):
        with closing(self.connect()) as db:
            out=[]
            db.execute('BEGIN')
            inbox={}
            for row in db.execute("SELECT board,task FROM jobs WHERE recipient=? AND (state='offered' OR (state IN ('claimed','working') AND expires<=?))",(self.actor,time.time())):
                inbox.setdefault(row['board'],[]).append(row['task'])
            for row in db.execute("SELECT board FROM sealed WHERE actor<>?",(self.actor,)):
                inbox.setdefault(row['board'],[]).append('@blind')
            for row in db.execute("""
                SELECT b.*,coalesce(c.seen,0) AS seen,count(e.seq) AS unread
                FROM boards b LEFT JOIN cursors c ON b.id=c.board AND c.role=?
                LEFT JOIN events e ON e.board=b.id AND e.actor<>? AND e.seq>coalesce(c.seen,0)
                GROUP BY b.id ORDER BY b.created DESC""",(self.actor,self.actor)):
                item=dict(row,observer=str(self.home/(row['id']+'.html')))
                item['topic']=item['topic'][:180]
                item['inbox']=inbox.get(row['id'],[])
                out.append(item)
            return dict(project=self.project,role=self.actor,boards=out)

    def read(self,board,since=0,ack=None,verify=False,limit=32,*,track=True):
        check(type(since)==int and since>=0 and 1<=limit<=100,'无效读位置')
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            info=self.get(db,board)
            head=db.execute('SELECT max(seq) FROM events WHERE board=?',(board,)).fetchone()[0]
            check(since<=head,'读取超出范围')
            upto=db.execute('SELECT upto FROM pages WHERE board=? AND actor=?',(board,self.actor)).fetchone()
            upto=upto[0] if upto else 0
            if ack is not None:
                check(type(ack)==int and ack<=upto and db.execute('SELECT 1 FROM events WHERE board=? AND seq=?',(board,ack)).fetchone(),'请确认本板已读取的事件号')
                db.execute('INSERT INTO cursors VALUES(?,?,?) ON CONFLICT(board,role) DO UPDATE SET seen=max(seen,excluded.seen)',(board,self.actor,ack))
            seen=dict(db.execute('SELECT role,seen FROM cursors WHERE board=?',(board,)))
            specs=dict(db.execute('SELECT task,spec FROM task_specs WHERE board=?',(board,)))
            jobs=[dict(row) for row in db.execute('SELECT * FROM jobs WHERE board=?',(board,))]
            for j in jobs:
                j['paths']=json.loads(j['paths'])
                j['base']=json.loads(j['base'])
                j['spec']=json.loads(specs.get(j['task'],'{}'))
                j['file_task']=bool(j['spec'].get('file_task'))
                j['outputs']=[x for x in j['paths'] if x not in j['base']]
                j['state']=tracking.job_state(j)
            items=[dict(row) for row in db.execute('SELECT seq,actor,kind,body,at FROM events WHERE board=? AND seq>? ORDER BY seq LIMIT ?',(board,since,limit))]
            own=bool(db.execute('SELECT 1 FROM sealed WHERE board=? AND actor=?',(board,self.actor)).fetchone())
            ver=db.execute('SELECT version FROM choices WHERE board=?',(board,)).fetchone()
        for item in items:
            item['body']=json.loads(item['body'])
            for obj in item['body'].get('artifacts',[]):
                assets.verify(self.root,self.store,obj,verify)
        if track and items and since<=upto and items[-1]['seq']>upto:
            with closing(self.connect()) as page:
                page.execute('INSERT INTO pages VALUES(?,?,?) ON CONFLICT(board,actor) DO UPDATE SET upto=max(upto,excluded.upto)',
                             (board,self.actor,items[-1]['seq']))
        if ack is not None:self.export(board)
        return dict(project=self.project,role=self.actor,board=info,head=head,seen=seen,jobs=jobs,
                    submitted=own,version=ver[0] if ver else 0,through=items[-1]['seq'] if items else since,
                    events=items,observer=str(self.home/(board+'.html')),handoff=tracking.records(self,board))

    def context(self,board,task,verify=True):
        # Only published events on this board. Explicit refs replace the default tail.
        with closing(self.connect()) as db:
            db.execute('BEGIN')
            info=self.get(db,board)
            check(not info['blind'],'首投前不附带讨论历史')
            job=db.execute('SELECT recipient FROM jobs WHERE board=? AND task=?',(board,key(task))).fetchone()
            check(job and job[0]==self.actor,'只可读取派给自己的任务上下文')
            row=db.execute("SELECT seq,body FROM events WHERE board=? AND kind='task' AND json_extract(body,'$.task')=?",(board,task)).fetchone()
            check(row,'找不到任务正文')
            request=json.loads(row['body'])
            refs=request.get('refs',[])
            if refs:
                rows=[db.execute('SELECT seq,actor,kind,body FROM events WHERE board=? AND seq=? AND seq<?',(board,i,row['seq'])).fetchone() for i in refs]
                check(all(rows),'引用已失效')
            else:
                rows=list(db.execute("SELECT seq,actor,kind,body FROM events WHERE board=? AND seq<? AND kind NOT IN ('created','take','release','renew') ORDER BY seq DESC LIMIT 12",(board,row['seq'])))[::-1]
            history=[dict(r,body=json.loads(r['body'])) for r in rows]
        for body in [request]+[e['body'] for e in history]:
            for obj in body.get('artifacts',[]):assets.verify(self.root,self.store,obj,verify)
        out=dict(topic=info['topic'],task=request,task_seq=row['seq'],history=history)
        spec=request.get('spec') or {}
        if spec.get('file_task'):
            baseline_status={}
            for p,sha in spec.get('offer_base',{}).items():
                try:cur=assets.base_hash(self.root,p)
                except (OSError,ValueError):cur=None
                baseline_status[p]='unchanged' if cur==sha else 'changed'
            output_status={}
            for n in spec.get('outputs',[]):
                try:output_status[n]='available' if assets.base_hash(self.root,n) is None else 'exists'
                except (OSError,ValueError):output_status[n]='invalid'
            out['file_contract']=dict(paths=spec.get('paths',[]),outputs=spec.get('outputs',[]),
                                      baseline_status=baseline_status,output_status=output_status)
        return out

    def signal(self,board,task,phase,note='',delivery=None):
        check(phase in ('reading','read','research','ready','blocked','aborted'),'无效阶段')
        check(isinstance(note,str) and len(note)<=180,'进度说明最多 180 字')
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            info=self.get(db,board)
            if task=='@blind':
                row=db.execute('SELECT actor FROM sealed WHERE board=?',(board,)).fetchone()
                check(info['blind'] and row and row[0]!=self.actor,'当前无待答首投')
                check(not note,'首投进度只能报告阶段，不得泄露观点')
            else:
                row=db.execute('SELECT * FROM jobs WHERE board=? AND task=?',(board,key(task))).fetchone()
                check(row and row['recipient']==self.actor and row['state'] in ('offered','claimed','working'),'没有当前角色的未完成任务')
            if delivery:
                record=next((x for x in tracking.records(self,board) if x['task']==task),None)
                check(record and record['id']==delivery and record['recipient']==self.actor and record['transport'] not in ('cancelled','expired','failed'),'交接号不符')
            prior=db.execute('SELECT phase FROM stages WHERE board=? AND task=?',(board,task)).fetchone()
            if phase in ('reading','read') and prior and prior[0] not in ('approval','aborted','reading'):return
            tracking.stage(db,board,task,self.actor,phase,note)
        try:self.export(board)
        except (OSError,sqlite3.Error):pass

    def mark_approval(self,board,task):
        check(self.actor=='user','仅用户或已实际核对桌面提示的操作者可标记审批')
        record=next((x for x in tracking.records(self,board) if x['task']==task),None)
        check(record and record['transport']=='submitted' and record['phase'] in ('','offered','read','research','ready','claimed','working'),'没有可标记的未完成请求')
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            if task=='@blind':check(self.get(db,board)['blind'],'已揭示')
            else:
                row=db.execute('SELECT * FROM jobs WHERE board=? AND task=?',(board,task)).fetchone()
                check(row and tracking.job_state(row) in ('offered','claimed','working'),'任务已结束')
            tracking.stage(db,board,task,record['recipient'],'approval')
        self.export(board)

    def export(self,board):
        # Serialize only the local derivation, never hold the DB transaction over large copies.
        import fcntl
        with (self.home/'.export.lock').open('a') as lock,closing(self.connect()) as db:
            fcntl.flock(lock,fcntl.LOCK_EX)
            db.execute('BEGIN')
            info=self.get(db,board)
            rows=list(db.execute('SELECT * FROM events WHERE board=? ORDER BY seq',(board,)))
            decisions=list(db.execute("SELECT * FROM events WHERE kind IN ('confirmed','suggested') ORDER BY seq"))
            seen=dict(db.execute('SELECT role,seen FROM cursors WHERE board=?',(board,)))
            db.commit()
            def describe(row):
                b=json.loads(row['body'])
                label=f"#{row['seq']}  {row['actor']} · {row['kind']}"
                label+=' · '+b.pop('origin','历史记录')
                text=b.pop('text','')
                for obj in b.pop('artifacts',[]):
                    text+='\n'+obj['name']+' · '+obj['version']
                    for f in obj['files']:
                        text+='\n'+f['path']+' · '+f['sha256']+' · '+f['method']+' '+f.get('warning','')
                return label,text+('\n'+assets.canonical(b) if b else '')
            lines=[]
            for receipt in tracking.records(self,board):
                name='首轮盲投' if receipt['task']=='@blind' else receipt['task']
                phase=tracking.PHASE.get(receipt['phase'],'等待另一方')
                label=tracking.LABEL.get(receipt['transport'],'无投递记录')
                line=f'{name} · {label} · {phase}'
                if receipt.get('receipt')=='received':line+=' · 已有接收凭据'
                if receipt.get('receipt')=='complete':line+=' · 已收到成果'
                if receipt.get('session_reason'):line+=' · 自动匹配会话'
                if receipt.get('route'):line+=' · '+receipt['route']
                if receipt.get('reason') and receipt['reason']!='client_finished':line+=' · '+receipt['reason']
                if receipt['recipient']:line+=' · '+receipt['recipient'].title()
                if receipt['changed']:line+=' · '+time.strftime('%H:%M:%S',time.localtime(receipt['changed']))
                if receipt['note']:line+=' · '+receipt['note']
                if receipt['check_approval_after']:line+=' · 尚无读取回执'
                lines.append((line,receipt))
            intro=f"V3 白板 · {board} · {info['mode']} · "+('独立提交中' if info['blind'] else '已公开')
            md=['# '+intro,info['topic'],'已读位置 '+assets.canonical(seen)]
            html=['''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline';script-src 'unsafe-inline'">
<title>双 Agent · 协作白板</title><style>
body{font:16px/1.75 system-ui;color:#132d43;background:#f3f6f8;margin:auto;max-width:820px;padding:24px}article{background:white;border-radius:12px;padding:16px 22px;margin:16px 0;border-left:4px solid #4863c9}article.neon{border-color:#008879}pre{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere}button{float:right}small{color:#456072}.receipt{padding:14px 18px;margin:10px 0;background:#e1ebfa;border-radius:10px;font-weight:550;overflow-wrap:anywhere}.receipt b{display:block;color:#933e13}.stats{background:white;border-radius:10px;padding:14px 18px;margin:12px 0;border:1px solid #d4e0ec;overflow-x:auto}.stats table{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}.stats th,.stats td{border-bottom:1px solid #e6edf4;padding:4px 6px;text-align:left;white-space:nowrap}button{border:1px solid #c6d5e6;border-radius:7px;padding:7px 12px;background:white;color:#274569;cursor:pointer}</style>
<button id="live">暂停刷新</button><script>let active=true;const b=document.getElementById('live');b.onclick=()=>{active=!active;b.textContent=active?'暂停刷新':'继续刷新'};function tick(){const now=Date.now()/1000;document.querySelectorAll('[data-exp]').forEach(el=>{
const end=+el.dataset.exp,wait=+el.dataset.wait;
if(end&&now>=end){el.parentElement.firstChild.textContent=el.parentElement.firstChild.textContent.replace(/已认领|进行中|正在研究|待提交/,'租约已过期');el.textContent='请重新核对租约'}
else if(+el.dataset.stall&&now>=+el.dataset.stall)el.textContent='进度超过三分钟未更新，请检查接收窗口或提交审批';
else if(wait&&now>=wait)el.textContent='已等 '+Math.floor(now-wait+45)+' 秒，请检查接收窗口的审批或连接，勿重发';
})}setInterval(tick,1000);addEventListener('DOMContentLoaded',tick);
setInterval(()=>{if(active&&!document.hidden&&!String(getSelection())&&scrollY<40)location.reload()},8000)</script>''',
                  '<h2>'+escape(intro)+'</h2><pre>'+escape(info['topic'])+'</pre><small>'+escape(md[2])+'</small>']
            for line,r in lines:
                md.append(line+(' · '+r['hint'] if r['hint'] else ''))
                stalled=r['changed']+180 if r['phase'] in ('read','research','ready','working','claimed') and r['changed'] else 0
                html.append(f'<div class="receipt">{escape(line)} <b data-exp="{r["expires"]}" data-wait="{r["check_approval_after"]}" data-stall="{stalled}">{escape(r["hint"])}</b></div>')
            stats=metrics.board_metrics(self,board)
            md.append(metrics.render_md(stats))
            html.append(metrics.render_html(stats))
            for row in rows:
                label,txt=describe(row)
                md.extend(['## '+label,txt])
                html.append(f'<article class="{row["actor"]}"><b>{escape(label)}</b><pre>{escape(txt)}</pre></article>')
            atomic(self.home/(board+'.md'),'\n\n'.join(md))
            atomic(self.home/(board+'.html'),''.join(html)+'</html>')
            summary=['# 项目决议 · confirmed 才表示用户确认']
            for row in decisions:
                label,txt=describe(row)
                summary.extend(['## '+row['board']+' · '+label,txt])
            atomic(self.home/'DECISIONS.md','\n\n'.join(summary))
