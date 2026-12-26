"""Bounded read replies. Frozen pages are scoped to one board, role and endpoint class."""
from contextlib import closing
import json
import secrets
import time
import zlib

from . import assets

BUDGET = 5800
TTL = 24 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS read_streams(
  id TEXT PRIMARY KEY, board TEXT, role TEXT, restricted INTEGER,
  sha TEXT, codec TEXT, payload BLOB, next_offset INTEGER,
  since INTEGER, through INTEGER, created REAL, focus TEXT, delivery TEXT
);
CREATE INDEX IF NOT EXISTS streams_by_owner ON read_streams(board,role,restricted,created);
"""


def advance(db, bid, actor, since, through):
    if through <= since:
        return
    row = db.execute('SELECT upto FROM pages WHERE board=? AND actor=?', (bid,actor)).fetchone()
    if since <= (row[0] if row else 0):
        db.execute('INSERT INTO pages VALUES(?,?,?) ON CONFLICT(board,actor) DO UPDATE SET upto=max(upto,excluded.upto)',
                   (bid,actor,through))


def piece(text, offset, length, sha):
    if type(length) is not int or not 1 <= length <= 4096:
        raise ValueError('length 须为 1–4096 个 Unicode 字符')
    if type(offset) is not int or not 0 <= offset <= len(text):
        raise ValueError('offset 越界')
    end = min(len(text), offset + length)
    # Bound the escaped UTF-8 representation, including control characters.
    low,high=offset,end
    while low<high:
        mid=(low+high+1)//2
        if len(assets.canonical(text[offset:mid]).encode())<=BUDGET-900:
            low=mid
        else:
            high=mid-1
    end=low
    return dict(offset=offset, next_offset=end, total_chars=len(text), sha256=sha,
                text=text[offset:end], complete=end==len(text))


def resume(board,bid,page_id,offset,sha256,length):
    with closing(board.connect()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM read_streams WHERE id=? AND board=? AND role=? AND restricted=?',
                       (page_id,bid,board.actor,int(board.text_only))).fetchone()
        if not row or time.time()-row['created']>TTL:
            raise ValueError('读页不存在或已过期，请重新读取')
        if sha256!=row['sha']:
            raise ValueError('正文版本不符，请使用初始页 sha256')
        if offset is None:
            offset=row['next_offset']
        if offset>row['next_offset']:
            raise ValueError('不可跳过尚未返回的片段')
        raw=zlib.decompress(row['payload'])
        if assets.digest(raw)!=sha256:
            raise ValueError('读页校验失败')
        reply=piece(raw.decode(),offset,length,sha256)
        upto=max(row['next_offset'],reply['next_offset'])
        db.execute('UPDATE read_streams SET next_offset=? WHERE id=?',(upto,page_id))
        if reply['complete']:
            advance(db,bid,board.actor,row['since'],row['through'])
            reply['through']=row['through']
        else:
            reply['continue_with']='board_read(project_id,board_id,page_id,sha256,offset=next_offset)'
    if reply['complete'] and row['focus']:
        try:board.signal(bid,row['focus'],'read',delivery=row['delivery'])
        except ValueError:reply['warning']='任务状态已变化，请重新核查'
    return dict(reply,board_id=bid,page_id=page_id,codec=row['codec'])


def send(board,bid,value,since=0,through=0,length=1600,codec='json',focus=None,delivery=None):
    if type(length) is not int or not 1<=length<=4096:
        raise ValueError('length 须为 1–4096 个 Unicode 字符')
    raw=(value if codec=='text' else assets.canonical(value)).encode()
    if codec=='json' and len(json.dumps(value,ensure_ascii=False,indent=2).encode())<=BUDGET:
        if focus:board.signal(bid,focus,'read',delivery=delivery)
        if through>since:
            with closing(board.connect()) as db,db:
                db.execute('BEGIN IMMEDIATE')
                advance(db,bid,board.actor,since,through)
        return value
    if len(raw)>32*1024**2:
        raise ValueError('单次返回过大，请用 limit=1 或 event_seq 定位正文')
    if focus:board.signal(bid,focus,'reading',delivery=delivery)
    page_id=secrets.token_hex(16)
    sha=assets.digest(raw)
    packed=zlib.compress(raw,1)
    with closing(board.connect()) as db,db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM read_streams WHERE created<?',(time.time()-TTL,))
        db.execute("""DELETE FROM read_streams WHERE id IN (
            SELECT id FROM read_streams WHERE board=? AND role=? AND restricted=?
            ORDER BY created DESC LIMIT -1 OFFSET 15)""",(bid,board.actor,int(board.text_only)))
        db.execute('INSERT INTO read_streams VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (page_id,bid,board.actor,int(board.text_only),sha,codec,packed,0,since,through,time.time(),focus,delivery))
    return resume(board,bid,page_id,0,sha,length)


def event(board,bid,seq,length):
    """Direct text access deliberately does not acknowledge skipped events."""
    if type(seq) is not int or seq<0:raise ValueError('事件编号无效')
    with closing(board.connect()) as db:
        info=board.get(db,bid)
        if seq==0:
            text=info['topic']
        else:
            row=db.execute('SELECT body FROM events WHERE board=? AND seq=?',(bid,seq)).fetchone()
            if not row:
                raise ValueError('未找到本板已公开的事件')
            text=json.loads(row[0]).get('text',row[0])
    return send(board,bid,text,length=length,codec='text')


def cursor(reply):
    return dict(page_id=reply['page_id'],sha256=reply['sha256'],offset=reply['next_offset'])


def combine(parts):
    """Verify all offsets and the UTF-8 digest before returning a complete document."""
    if not parts:raise ValueError('缺少读页')
    first=parts[0]
    pos=0
    texts=[]
    for p in parts:
        if (p['offset']!=pos or any(p[k]!=first[k] for k in
                ('board_id','page_id','sha256','codec','total_chars'))):
            raise ValueError('读页错序或混用版本')
        pos+=len(p['text'])
        if pos!=p['next_offset'] or (not p['text'] and not p['complete']):
            raise ValueError('读页长度不符')
        texts.append(p['text'])
    text=''.join(texts)
    if not parts[-1]['complete'] or pos!=first['total_chars'] or assets.digest(text.encode())!=first['sha256']:
        raise ValueError('读页不完整或内容有误')
    return json.loads(text) if first['codec']=='json' else text


def link_context(result,context):
    # Keep full canonical context. Refer to long duplicate event text by stable seq.
    texts={row['seq']:row['body'].get('text') for row in context['history']}
    texts[context['task_seq']]=context['task']['text']
    for event in result['events']:
        text=texts.get(event['seq'])
        if text and len(text.encode())>=1024 and event['body'].get('text')==text:
            del event['body']['text']
            event['body']['text_ref']=dict(context_seq=event['seq'],sha256=assets.digest(text.encode()))
    result['context']=context
