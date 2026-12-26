"""Project-scoped curated memory with explicit approval, anchor drift hints, and optimistic concurrency."""
from __future__ import annotations

from contextlib import closing
import json
import os
import re
import time
from typing import Optional
from . import assets

ROLES = ('astra', 'neon', 'user')
ACTIONS = ('propose', 'approve', 'retire', 'reuse')
STATUSES = ('proposed', 'approved', 'retired')
ALLOWED_ENTRY_KEYS = frozenset({
    'action', 'id', 'version', 'text', 'scope', 'refs', 'anchors', 'supersedes', 'superseded_by',
})
KEY_RE = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}')
EXTRA_CRED_RE = re.compile(
    rb'(?:gh[ousr]_[a-zA-Z0-9_]{20,}|AKIA[0-9A-Z]{16}|(?i:bearer)\s+[a-zA-Z0-9._-]{16,})'
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_entries(
 id TEXT PRIMARY KEY,
 board TEXT NOT NULL,
 version INTEGER NOT NULL,
 status TEXT NOT NULL,
 scope TEXT NOT NULL,
 text TEXT NOT NULL,
 refs TEXT NOT NULL,
 anchors TEXT NOT NULL,
 supersedes TEXT NOT NULL DEFAULT '',
 superseded_by TEXT NOT NULL DEFAULT '',
 proposer TEXT NOT NULL,
 approver TEXT NOT NULL DEFAULT '',
 retirer TEXT NOT NULL DEFAULT '',
 reason TEXT NOT NULL DEFAULT '',
 reuse_count INTEGER NOT NULL DEFAULT 0,
 created REAL NOT NULL,
 updated REAL NOT NULL,
 approved_at REAL NOT NULL DEFAULT 0,
 retired_at REAL NOT NULL DEFAULT 0,
 last_reused_at REAL NOT NULL DEFAULT 0,
 last_seq INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS memory_entries_status ON memory_entries(status, updated);
CREATE INDEX IF NOT EXISTS memory_entries_board ON memory_entries(board, status);
CREATE TABLE IF NOT EXISTS memory_reuses(
 seq INTEGER PRIMARY KEY,
 memory_id TEXT NOT NULL,
 board TEXT NOT NULL,
 actor TEXT NOT NULL,
 version INTEGER NOT NULL,
 reason TEXT NOT NULL,
 at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_reuses_memory ON memory_reuses(memory_id, seq);
"""

_DDL_STATEMENTS = [stmt.strip() for stmt in SCHEMA.strip().split(';') if stmt.strip()]


def _check(ok, msg):
    if not ok:
        raise ValueError(msg)


def _key(value, msg='无效编号'):
    _check(isinstance(value, str) and bool(KEY_RE.fullmatch(value)), msg)
    return value


def _scan_bytes(raw: bytes, label: str = ''):
    assets.scan_secrets(raw, label)
    if EXTRA_CRED_RE.search(raw):
        prefix = f'{label} ' if label else ''
        raise ValueError(f'{prefix}材料疑似含凭证，请先脱敏')


def _text(value, *, max_len: int = 200000, label: str = '正文') -> str:
    _check(isinstance(value, str) and bool(value.strip()) and len(value) <= max_len, f'{label}须为 1–{max_len} 字符')
    _scan_bytes(value.encode('utf-8'), label)
    return value


def _ensure_schema(db):
    existing = {
        r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('memory_entries','memory_reuses')"
        )
    }
    if len(existing) < 2:
        for stmt in _DDL_STATEMENTS:
            db.execute(stmt)


def _validate_anchors(root, raw_anchors) -> list[dict]:
    if raw_anchors is None:
        return []
    _check(type(raw_anchors) is list and len(raw_anchors) <= 32, 'anchors 须为至多 32 个路径的列表')
    seen = set()
    out = []
    for item in raw_anchors:
        _check(isinstance(item, str), '锚点路径须为字符串')
        rel = assets.relative(item)
        norm = assets.path_key(item)
        _check(norm not in seen, f'锚点路径重复: {item}')
        seen.add(norm)
        h = assets.base_hash(root, item)
        _check(h is not None and h != 'directory', f'锚点文件不存在或不可用: {item}')
        ext = rel.suffix.lower()[1:]
        if ext not in assets.BINARY_TYPES:
            with assets.acquire(root, rel) as (src, st):
                raw = src.read(min(st.st_size, assets.LARGE))
                _check(assets.signature(os.fstat(src.fileno())) == assets.signature(st), f'锚点文件正在变化: {item}')
                _scan_bytes(raw, item)
        out.append({'path': item, 'sha256': h})
    return out


def _check_anchors(root, stored_anchors: list[dict]):
    details = []
    stale_paths = []
    for item in stored_anchors:
        path = item['path']
        expected = item['sha256']
        try:
            cur = assets.base_hash(root, path)
        except (OSError, ValueError):
            cur = None
            status = 'invalid'
        else:
            if cur is None:
                status = 'missing'
            elif cur == 'directory':
                status = 'invalid'
            elif cur == expected:
                status = 'current'
            else:
                status = 'drifted'
        if status != 'current':
            stale_paths.append(path)
        details.append({
            'path': path,
            'sha256': expected,
            'current_sha256': cur if status in ('current', 'drifted') else None,
            'status': status,
        })
    stale = bool(stale_paths)
    freshness = 'drifted' if stale else 'current'
    hint = f"锚点已变更或失效，复用前请先核对: {', '.join(stale_paths)}" if stale else ''
    return stale, freshness, stale_paths, details, hint


def _load_reuses(db, mem_id: str, limit: int = 20) -> list[dict]:
    rows = db.execute(
        'SELECT seq,board,actor,version,reason,at FROM memory_reuses WHERE memory_id=? ORDER BY seq DESC LIMIT ?',
        (mem_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def _score_entry(query: str, row: dict, stored_anchors: list[dict]) -> tuple[bool, int]:
    q = query.strip().casefold()
    if not q:
        return True, 0
    id_low = row['id'].casefold()
    scope_low = row['scope'].casefold()
    text_low = row['text'].casefold()
    anchors_low = ' '.join(a['path'].casefold() for a in stored_anchors)
    haystack = f'{id_low}\n{scope_low}\n{anchors_low}\n{text_low}'
    terms = [t for t in re.split(r'[\s,，;；]+', q) if t]
    if not terms:
        return True, 0
    matched_terms = [t for t in terms if t in haystack]
    if q not in haystack and not matched_terms:
        return False, 0
    score = 0
    if q in id_low or q in scope_low or q in anchors_low:
        score += 10
    if q in text_low:
        score += 6
    for t in matched_terms:
        if t in id_low or t in scope_low or t in anchors_low:
            score += 4
        if t in text_low:
            score += 2
    if len(matched_terms) == len(terms):
        score += 5
    return True, score


def write(board, bid: str, request_id: str, entry: dict) -> dict:
    """Create or transition a project memory entry with optimistic locking and idempotency."""
    _check(getattr(board, 'actor', None) in ROLES, '角色无效')
    _check(not getattr(board, 'text_only', False), '收件入口禁止访问项目经验')
    _check(isinstance(entry, dict), 'entry 须为字典')
    unknown = set(entry) - ALLOWED_ENTRY_KEYS
    _check(not unknown, f'entry 包含不支持的字段: {sorted(unknown)}')

    action = entry.get('action')
    _check(action in ACTIONS, '无效的经验操作类型')
    mem_id = _key(entry.get('id'), '无效的经验编号')
    version = entry.get('version')
    _check(type(version) is int and version >= 0, '版本号须为非负整数')
    text = _text(entry.get('text'), max_len=200000, label='经验正文或原因')

    if action in ('approve', 'retire'):
        _check(board.actor == 'user', '仅用户可批准或停用项目经验')

    scope = ''
    refs = []
    raw_anchors = []
    supersedes = ''
    superseded_by = ''

    if action == 'propose':
        scope = _text(entry.get('scope'), max_len=200, label='适用范围')
        raw_refs = entry.get('refs')
        _check(
            type(raw_refs) is list and 1 <= len(raw_refs) <= 32 and all(type(i) is int and i > 0 for i in raw_refs),
            'propose 须提供 1–32 个同板公开事件整数编号 refs',
        )
        refs = list(dict.fromkeys(raw_refs))
        if entry.get('anchors') is not None:
            _check(type(entry.get('anchors')) is list and len(entry.get('anchors')) <= 32, 'anchors 须为至多 32 个路径的列表')
            raw_anchors = list(entry.get('anchors'))
        if entry.get('supersedes'):
            supersedes = _key(entry.get('supersedes'), '无效的替代编号')
            _check(supersedes != mem_id, '不能替代自身')
        _check(not entry.get('superseded_by'), 'propose 不支持 superseded_by')
    else:
        _check(not entry.get('scope'), f'{action} 不接受 scope')
        _check(not entry.get('refs'), f'{action} 不接受 refs')
        _check(not entry.get('anchors'), f'{action} 不接受 anchors')
        _check(not entry.get('supersedes'), f'{action} 不接受 supersedes')
        if action == 'retire' and entry.get('superseded_by'):
            superseded_by = _key(entry.get('superseded_by'), '无效的替代编号')
            _check(superseded_by != mem_id, '不能指向自身')
        else:
            _check(not entry.get('superseded_by'), f'{action} 不接受 superseded_by')

    payload = [action, mem_id, version, text, scope, refs, raw_anchors, supersedes, superseded_by]
    prepared_anchors: list[dict] = []

    def prepare(db):
        nonlocal prepared_anchors
        _ensure_schema(db)
        info = board.get(db, bid)
        _check(not info['blind'], '盲投阶段禁止读写项目经验')
        if action == 'propose':
            prepared_anchors = _validate_anchors(board.root, raw_anchors)

    def apply(db):
        nonlocal prepared_anchors
        _ensure_schema(db)
        info = board.get(db, bid)
        _check(not info['blind'], '盲投阶段禁止读写项目经验')
        now = time.time()
        row = db.execute('SELECT * FROM memory_entries WHERE id=?', (mem_id,)).fetchone()
        row_dict = dict(row) if row else None

        if action == 'propose':
            for seq_ref in refs:
                _check(
                    db.execute('SELECT 1 FROM events WHERE board=? AND seq=?', (bid, seq_ref)).fetchone(),
                    f'引用事件 #{seq_ref} 不是本板已公开事件',
                )
            if supersedes:
                _check(
                    db.execute('SELECT 1 FROM memory_entries WHERE id=?', (supersedes,)).fetchone(),
                    f'被替代的经验不存在: {supersedes}',
                )
            anchors = _validate_anchors(board.root, raw_anchors)
            prepared_anchors = anchors
            if row_dict is None:
                _check(version == 0, '首次提议版本必须为 0')
                new_version = 1
                created = now
                source_board = bid
                proposer = board.actor
            else:
                _check(row_dict['version'] == version, '经验版本冲突')
                _check(row_dict['status'] == 'proposed', '已批准或已停用的经验不可重新提议，请新建编号')
                new_version = version + 1
                created = row_dict['created']
                source_board = bid
                proposer = board.actor

            event_body = {
                'action': 'propose',
                'id': mem_id,
                'version': new_version,
                'status': 'proposed',
                'scope': scope,
                'text': text,
                'refs': refs,
                'anchors': [a['path'] for a in anchors],
            }
            if supersedes:
                event_body['supersedes'] = supersedes
            seq = board.log(db, bid, 'memory_propose', event_body)
            if row_dict is None:
                db.execute(
                    """INSERT INTO memory_entries(
                        id,board,version,status,scope,text,refs,anchors,supersedes,superseded_by,
                        proposer,approver,retirer,reason,reuse_count,created,updated,approved_at,retired_at,last_reused_at,last_seq
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        mem_id, source_board, new_version, 'proposed', scope, text,
                        assets.canonical(refs), assets.canonical(anchors), supersedes, '',
                        proposer, '', '', '', 0, created, now, 0.0, 0.0, 0.0, seq,
                    ),
                )
            else:
                db.execute(
                    """UPDATE memory_entries
                       SET board=?,version=?,scope=?,text=?,refs=?,anchors=?,supersedes=?,proposer=?,updated=?,last_seq=?
                       WHERE id=?""",
                    (
                        source_board, new_version, scope, text, assets.canonical(refs),
                        assets.canonical(anchors), supersedes, proposer, now, seq, mem_id,
                    ),
                )
            stale, freshness, stale_paths, details, hint = _check_anchors(board.root, anchors)
            return {
                'seq': seq,
                'id': mem_id,
                'action': 'propose',
                'version': new_version,
                'status': 'proposed',
                'source_board': source_board,
                'scope': scope,
                'text': text,
                'reason': '',
                'refs': refs,
                'anchors': [a['path'] for a in anchors],
                'anchor_details': details,
                'stale': stale,
                'freshness': freshness,
                'stale_anchors': stale_paths,
                'hint': hint,
                'supersedes': supersedes,
                'superseded_by': '',
                'proposer': proposer,
                'approver': '',
                'retirer': '',
                'reuse_count': 0,
            }

        _check(row_dict is not None, f'项目经验不存在: {mem_id}')
        _check(row_dict['version'] == version, '经验版本冲突')
        stored_anchors = json.loads(row_dict['anchors'])
        stored_refs = json.loads(row_dict['refs'])
        stale, freshness, stale_paths, details, hint = _check_anchors(board.root, stored_anchors)

        if action == 'approve':
            _check(row_dict['status'] == 'proposed', '仅待审提议可批准')
            _check(not stale, f"锚点已变更或失效，请先更新提议: {', '.join(stale_paths)}")
            new_version = version + 1
            event_body = {
                'action': 'approve',
                'id': mem_id,
                'version': new_version,
                'status': 'approved',
                'source_board': row_dict['board'],
                'text': text,
            }
            seq = board.log(db, bid, 'memory_approve', event_body)
            db.execute(
                """UPDATE memory_entries
                   SET version=?,status='approved',approver=?,reason=?,approved_at=?,updated=?,last_seq=?
                   WHERE id=?""",
                (new_version, board.actor, text, now, now, seq, mem_id),
            )
            return {
                'seq': seq,
                'id': mem_id,
                'action': 'approve',
                'version': new_version,
                'status': 'approved',
                'source_board': row_dict['board'],
                'scope': row_dict['scope'],
                'text': row_dict['text'],
                'reason': text,
                'refs': stored_refs,
                'anchors': [a['path'] for a in stored_anchors],
                'anchor_details': details,
                'stale': stale,
                'freshness': freshness,
                'stale_anchors': stale_paths,
                'hint': hint,
                'supersedes': row_dict['supersedes'],
                'superseded_by': row_dict['superseded_by'],
                'proposer': row_dict['proposer'],
                'approver': board.actor,
                'retirer': row_dict['retirer'],
                'reuse_count': row_dict['reuse_count'],
            }

        if action == 'retire':
            _check(row_dict['status'] in ('proposed', 'approved'), '该项目经验已停用')
            if superseded_by:
                _check(
                    db.execute('SELECT 1 FROM memory_entries WHERE id=?', (superseded_by,)).fetchone(),
                    f'替代经验不存在: {superseded_by}',
                )
            new_version = version + 1
            eff_superseded_by = superseded_by or row_dict['superseded_by']
            event_body = {
                'action': 'retire',
                'id': mem_id,
                'version': new_version,
                'status': 'retired',
                'source_board': row_dict['board'],
                'text': text,
            }
            if eff_superseded_by:
                event_body['superseded_by'] = eff_superseded_by
            seq = board.log(db, bid, 'memory_retire', event_body)
            db.execute(
                """UPDATE memory_entries
                   SET version=?,status='retired',retirer=?,reason=?,superseded_by=?,retired_at=?,updated=?,last_seq=?
                   WHERE id=?""",
                (new_version, board.actor, text, eff_superseded_by, now, now, seq, mem_id),
            )
            return {
                'seq': seq,
                'id': mem_id,
                'action': 'retire',
                'version': new_version,
                'status': 'retired',
                'source_board': row_dict['board'],
                'scope': row_dict['scope'],
                'text': row_dict['text'],
                'reason': text,
                'refs': stored_refs,
                'anchors': [a['path'] for a in stored_anchors],
                'anchor_details': details,
                'stale': stale,
                'freshness': freshness,
                'stale_anchors': stale_paths,
                'hint': hint,
                'supersedes': row_dict['supersedes'],
                'superseded_by': eff_superseded_by,
                'proposer': row_dict['proposer'],
                'approver': row_dict['approver'],
                'retirer': board.actor,
                'reuse_count': row_dict['reuse_count'],
            }

        # action == 'reuse'
        _check(not stale, '锚点已变化，必须重新核实，不能登记复用')
        _check(row_dict['status'] == 'approved', '仅有效且已批准的项目经验可登记复用')
        new_version = version + 1
        new_reuse_count = row_dict['reuse_count'] + 1
        event_body = {
            'action': 'reuse',
            'id': mem_id,
            'version': new_version,
            'status': 'approved',
            'source_board': row_dict['board'],
            'text': text,
            'stale': stale,
        }
        if stale_paths:
            event_body['stale_anchors'] = stale_paths
        seq = board.log(db, bid, 'memory_reuse', event_body)
        db.execute(
            'INSERT INTO memory_reuses(seq,memory_id,board,actor,version,reason,at) VALUES(?,?,?,?,?,?,?)',
            (seq, mem_id, bid, board.actor, new_version, text, now),
        )
        db.execute(
            """UPDATE memory_entries
               SET version=?,reuse_count=?,last_reused_at=?,updated=?,last_seq=?
               WHERE id=?""",
            (new_version, new_reuse_count, now, now, seq, mem_id),
        )
        return {
            'seq': seq,
            'id': mem_id,
            'action': 'reuse',
            'version': new_version,
            'status': 'approved',
            'source_board': row_dict['board'],
            'scope': row_dict['scope'],
            'text': row_dict['text'],
            'reason': text,
            'refs': stored_refs,
            'anchors': [a['path'] for a in stored_anchors],
            'anchor_details': details,
            'stale': stale,
            'freshness': freshness,
            'stale_anchors': stale_paths,
            'hint': hint,
            'supersedes': row_dict['supersedes'],
            'superseded_by': row_dict['superseded_by'],
            'proposer': row_dict['proposer'],
            'approver': row_dict['approver'],
            'retirer': row_dict['retirer'],
            'reuse_count': new_reuse_count,
        }

    return board.write(bid, request_id, 'memory', payload, apply, prepare)


def recall(
    board,
    bid: str,
    query: str = '',
    limit: int = 8,
    *,
    scope: Optional[str] = None,
    status: Optional[str] = None,
    include_stale: bool = False,
) -> list[dict]:
    """Read-only project-scoped memory recall. Returns approved active entries by default."""
    _check(getattr(board, 'actor', None) in ROLES, '角色无效')
    _check(not getattr(board, 'text_only', False), '收件入口禁止访问项目经验')
    _check(isinstance(query, str) and len(query) <= 1000, '查询词无效')
    _check(type(limit) is int and 1 <= limit <= 100, 'limit 须为 1–100 的整数')
    if scope is not None:
        _check(isinstance(scope, str) and len(scope) <= 200, 'scope 过滤参数无效')
    eff_status = 'approved' if status is None else status
    _check(eff_status in (*STATUSES, 'all'), 'status 过滤参数无效')
    _check(type(include_stale) is bool, 'include_stale 须为布尔值')

    with closing(board.connect()) as db:
        db.execute('BEGIN')
        info = board.get(db, bid)
        _check(not info['blind'], '盲投阶段禁止读取项目经验')
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_entries'"
        ).fetchone()
        if not has_table:
            return []
        if eff_status == 'all':
            rows = [dict(r) for r in db.execute('SELECT * FROM memory_entries')]
        else:
            rows = [dict(r) for r in db.execute('SELECT * FROM memory_entries WHERE status=?', (eff_status,))]
        has_reuses = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_reuses'"
        ).fetchone()
        reuses_by_id = {
            r['id']: (_load_reuses(db, r['id']) if has_reuses else [])
            for r in rows
        }

    scope_filter = scope.strip().casefold() if scope and scope.strip() else ''
    candidates = []
    for row in rows:
        if scope_filter and scope_filter not in row['scope'].casefold():
            continue
        stored_anchors = json.loads(row['anchors'])
        matched, score = _score_entry(query, row, stored_anchors)
        if not matched:
            continue
        stale, freshness, stale_paths, details, hint = _check_anchors(board.root, stored_anchors)
        if stale and not include_stale:
            continue
        item = {
            'id': row['id'],
            'board': row['board'],
            'source_board': row['board'],
            'project': board.project,
            'version': row['version'],
            'status': row['status'],
            'scope': row['scope'],
            'text': row['text'],
            'refs': json.loads(row['refs']),
            'anchors': [a['path'] for a in stored_anchors],
            'anchor_details': details,
            'stale': stale,
            'freshness': freshness,
            'stale_anchors': stale_paths,
            'hint': hint,
            'warning': hint,
            'supersedes': row['supersedes'],
            'superseded_by': row['superseded_by'],
            'proposer': row['proposer'],
            'approver': row['approver'],
            'retirer': row['retirer'],
            'reason': row['reason'],
            'reuse_count': row['reuse_count'],
            'reuses': reuses_by_id.get(row['id'], []),
            'created': row['created'],
            'updated': row['updated'],
            'approved_at': row['approved_at'],
            'retired_at': row['retired_at'],
            'last_reused_at': row['last_reused_at'],
            'trust': 'project_memory_data_only',
        }
        candidates.append((score, 0 if not stale else 1, -row['reuse_count'], -row['updated'], row['id'], item))

    candidates.sort(key=lambda x: (-x[0], x[1], x[2], x[3], x[4]))
    return [x[5] for x in candidates[:limit]]
