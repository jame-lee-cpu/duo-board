"""Project-local intent and progress, with transport receipts read separately."""
from contextlib import closing
import sqlite3
import time
import json
from . import receipts

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages(board TEXT,actor TEXT,upto INTEGER,PRIMARY KEY(board,actor));
CREATE TABLE IF NOT EXISTS intents(board TEXT,task TEXT,recipient TEXT,request TEXT,created REAL,
 PRIMARY KEY(board,task));
CREATE TABLE IF NOT EXISTS stages(board TEXT,task TEXT,actor TEXT,phase TEXT,note TEXT,changed REAL,
 PRIMARY KEY(board,task));
CREATE TABLE IF NOT EXISTS stage_log(id INTEGER PRIMARY KEY AUTOINCREMENT,board TEXT,task TEXT,actor TEXT,phase TEXT,at REAL);
CREATE INDEX IF NOT EXISTS stage_log_board ON stage_log(board,task,id);
"""
LABEL = dict(cli_pending='等待 CLI',pending='等待发送',sending='发送中',submitted='接口已提交',queued_only='已排队，未唤醒',
             expired='已超时',cancelled='已取消',unconfirmed='投递未确认',unsent='未投递',
             unknown='请核实原会话',failed='启动失败',stopped='已中断')
PHASE = dict(reading='分片读取中',approval='待审批（桌面已核对）',read='已读取',research='正在研究',ready='待提交',blocked='遇阻',aborted='已中断',
             delivered='已交付',verified='已复核',revealed='双方已揭示',
             expired='租约已过期',claimed='已认领',working='进行中',offered='待认领')
def job_state(row,now=None):
    now=time.time() if now is None else now
    if row['state'] in ('claimed','working') and row['expires']<=now:return 'expired'
    return row['state']

def transport(row,now=None):
    now=time.time() if now is None else now
    if row['state'] in ('pending','cli_pending') and now-row['created']>=180:return 'expired'
    if row['state']=='sending' and now-row['changed']>(960 if row['recipient']=='astra' else 1260 if 'route' in row.keys() and row['route']=='agy' else 45):
        return 'unknown'
    return row['state']

def log_stage(db,bid,task,actor,phase,at=None):
    db.execute('INSERT INTO stage_log(board,task,actor,phase,at) VALUES(?,?,?,?,?)',
               (bid,task,actor,phase,time.time() if at is None else at))

def stage(db,bid,task,actor,phase,note=''):
    now=time.time()
    db.execute('INSERT OR REPLACE INTO stages VALUES(?,?,?,?,?,?)',
               (bid,task,actor,phase,note,now))
    log_stage(db,bid,task,actor,phase,now)

def records(board,bid):
    now=time.time()
    with closing(board.connect()) as db:
        db.execute('BEGIN')
        info=board.get(db,bid)
        intents={r['task']:dict(r) for r in db.execute('SELECT * FROM intents WHERE board=?',(bid,))}
        stages={r['task']:dict(r) for r in db.execute('SELECT * FROM stages WHERE board=?',(bid,))}
        # Use the event clock even for older boards whose take cleared stages.
        activity=dict(db.execute("""
            SELECT json_extract(body,'$.task'),MAX(at) FROM events
            WHERE board=? AND kind IN ('task','take','renew','release','progress','deliver','verify')
            GROUP BY json_extract(body,'$.task')""",(bid,)))
        jobs={r['task']:dict(r) for r in db.execute('SELECT * FROM jobs WHERE board=?',(bid,))}
    route=board.home.parent.parent/'handoff.sqlite'
    deliveries={}
    unreadable=False
    if route.is_file():
        try:
            with closing(sqlite3.connect(route.as_uri()+'?mode=rw',uri=True,timeout=.5)) as db:
                db.row_factory=sqlite3.Row
                deliveries={r['task']:dict(r) for r in db.execute(
                    'SELECT id,task,recipient,state,created,changed FROM deliveries WHERE project=? AND board=?',
                    (board.project,bid))}
                receipts.enrich(db,list(deliveries.values()))
        except sqlite3.Error:unreadable=True
    result=[]
    for task in sorted(set(jobs)|set(intents)|set(deliveries)|set(stages)):
        d=deliveries.get(task)
        intent=intents.get(task,{})
        j=jobs.get(task)
        event=stages.get(task,{})
        state=transport(d,now) if d else 'unknown' if unreadable else 'unsent' if intent else 'none'
        phase=event.get('phase','')
        if j:
            work=job_state(j,now)
            if work in ('expired','verified','delivered') or not phase:phase=work
        elif task=='@blind' and not info['blind']:phase='revealed'
        at=max(activity.get(task,0),event.get('changed',0))
        if phase in ('','offered') and d:
            at=d['changed']
        elif not at:
            at=d['changed'] if d else intent.get('created',0)
        waiting=phase in ('','offered') and state=='submitted'
        row=dict(task=task,recipient=(d or intent or j or {}).get('recipient'),transport=state,
                 id=d['id'] if d else None,phase=phase,note=event.get('note',''),changed=at,
                 expires=j['expires'] if j and j['state'] in ('claimed','working') else 0,
                 check_approval_after=at+45 if waiting else 0)
        row.update(route=d.get('route','legacy') if d else None,
                   reason=d.get('reason') if d else None,
                   continuation=d.get('continuation') if d and not info['blind'] else None,
                   usage=d.get('usage') if d and not info['blind'] else None)
        row['session_reason']=d.get('session_reason') if d else None
        row['receipt']='complete' if phase in ('revealed','delivered','verified') else (
            'received' if phase in ('reading','read','research','claimed','working','ready','blocked','aborted','expired') else
            'approval' if phase=='approval' else 'awaiting')
        row['hint']=''
        if phase in ('revealed','delivered','verified'):pass
        elif waiting and now>=at+45:row['hint']='未收到读取回执，请检查接收窗口和审批'
        elif state in ('unknown','unconfirmed','queued_only') and row['receipt']=='awaiting':row['hint']='先核对原会话，勿重复派发'
        elif state in ('unsent','failed','expired','cancelled') and phase in ('','offered'):row['hint']='未送达，可明确恢复'
        elif phase in ('reading','read','research','ready','working','claimed') and at and now-at>=180:row['hint']='进度已超过三分钟未更新，请检查接收窗口是否正等待提交审批'
        result.append(row)
    return result
