"""Project-scoped collaboration metrics derived read-only from SQLite and verified snapshots."""
from contextlib import closing
from html import escape
import json
from pathlib import Path
import sqlite3
from statistics import median
from . import assets, tracking, decisions, receipts


def _safe_delta(start, end, anomalies):
    if not start or not end:
        return None
    d = end - start
    if d < 0:
        anomalies.append({'start': start, 'end': end, 'delta': round(d, 3)})
        return None
    return round(d, 3)


def _summarize_durations(values):
    clean = [v for v in values if v is not None]
    if not clean:
        return {'count': 0, 'median_s': None, 'total_s': None}
    return {
        'count': len(clean),
        'median_s': round(median(clean), 2),
        'total_s': round(sum(clean), 2),
    }


def _load_handoff_rows(board, bid=None):
    route = board.home.parent.parent / 'handoff.sqlite'
    if not route.is_file():
        return None, False
    rows = []
    seen_ids = set()
    try:
        with closing(sqlite3.connect(route.as_uri() + '?mode=rw', uri=True, timeout=0.5)) as db:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for tbl, is_prev in (('deliveries', False), ('previous_deliveries', True)):
                if tbl not in tables:
                    continue
                if bid is None:
                    q = f'SELECT id,board,task,recipient,state,created,changed FROM {tbl} WHERE project=?'
                    params = (board.project,)
                else:
                    q = f'SELECT id,board,task,recipient,state,created,changed FROM {tbl} WHERE project=? AND board=?'
                    params = (board.project, bid)
                for r in db.execute(q, params):
                    if r['id'] in seen_ids:
                        continue
                    seen_ids.add(r['id'])
                    item = dict(r)
                    item['recovered_prior'] = is_prev
                    rows.append(item)
            receipts.enrich(db,rows)
            for item in rows:
                item['effective_state']=tracking.transport(item) if not item['recovered_prior'] else item['state']
    except sqlite3.Error:
        return None, True
    return rows, False


def _empty_role():
    return {
        'events_total': 0,
        'events_by_kind': {},
        'artifacts_frozen_versions': 0,
        'artifacts_frozen_files': 0,
        'artifacts_unverified_files': 0,
        'tasks_assigned': 0,
        'tasks_delivered': 0,
        'tasks_verified': 0,
        'challenges_raised': 0,
        'falsifications_effective': 0,
        'issues_resolved': 0,
        'reviews_written': 0, 'tests_sealed': 0, 'issues_reported': 0,
        'decisions_suggested': 0,
        'decisions_confirmed': 0,
        'decisions_with_dissent': 0,
        'wait': {'count': 0, 'median_s': None, 'total_s': None},
        'work': {'count': 0, 'median_s': None, 'total_s': None},
        'verify': {'count': 0, 'median_s': None, 'total_s': None},
        'verified_test_reports': {'pass': 0, 'fail': 0, 'incomplete': 0, 'total_cases': 0},
        'adoption': {
            'adopted_exact': 0, 'adopted_adapted': 0, 'superseded': 0,
            'not_adopted': 0, 'unverifiable': 0,
        },
        'usage': {'status': 'unknown', 'label': '未知（无核实用量回执）'},
    }


def _collect_board_stats(board, bid, db, handoff_rows, handoff_unreadable):
    info = board.get(db, bid)
    blind_active = bool(info['blind'])
    # Strictly NEVER read the sealed table; only read published events!
    events = [dict(r) for r in db.execute(
        'SELECT seq,actor,kind,body,at FROM events WHERE board=? ORDER BY seq', (bid,)
    )]
    jobs = [dict(r) for r in db.execute('SELECT * FROM jobs WHERE board=?', (bid,))]
    intents = [dict(r) for r in db.execute('SELECT * FROM intents WHERE board=?', (bid,))]
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    task_specs = (
        dict(db.execute('SELECT task,spec FROM task_specs WHERE board=?', (bid,)))
        if 'task_specs' in tables else {}
    )
    stage_logs = (
        [dict(r) for r in db.execute(
            'SELECT id,task,actor,phase,at FROM stage_log WHERE board=? ORDER BY id', (bid,)
        )]
        if 'stage_log' in tables else []
    )

    anomalies = []
    unverified_excluded = 0
    missing_stage_history = 0

    roles = {r: _empty_role() for r in ('astra', 'neon', 'user')}
    role_artifact_versions = {r: set() for r in roles}
    role_artifact_files = {r: set() for r in roles}
    role_unverified_files = {r: set() for r in roles}
    role_wait = {r: [] for r in roles}
    role_work = {r: [] for r in roles}
    role_verify = {r: [] for r in roles}
    role_usage_acc = {r: {'reported': 0, 'events': 0, 'input_tokens': 0, 'output_tokens': 0,
                          'cached_tokens': 0, 'total_tokens': 0, 'cost_usd': 0.0, 'sources': set()} for r in roles}

    seen_seqs = set()
    event_by_seq = {}
    created_at = None
    proposal_times = []
    kind_counts = {}
    task_events = {}
    seen_reports = set()
    editions = {}
    outcomes = dict.fromkeys((*decisions.OUTCOMES, 'unspecified'),0)
    holdouts = {}
    extra_unattributed_files = 0
    rework_tasks = set()

    for ev in events:
        seq = ev['seq']
        if seq in seen_seqs:
            continue
        seen_seqs.add(seq)
        body = json.loads(ev['body'])
        ev['body'] = body
        event_by_seq[seq] = ev
        actor = ev['actor']
        kind = ev['kind']
        kind_counts[kind] = kind_counts.get(kind, 0) + 1

        if kind == 'created':
            created_at = ev['at']
        if kind == 'proposal':
            proposal_times.append(ev['at'])

        if actor in roles:
            roles[actor]['events_total'] += 1
            roles[actor]['events_by_kind'][kind] = roles[actor]['events_by_kind'].get(kind, 0) + 1
            if kind == 'holdout':
                roles[actor]['tests_sealed'] += 1
                holdouts[body['task']] = dict(reviewer=actor,status='sealed',seq=seq)
            if kind == 'holdout_result':
                holdouts[body['task']] = dict(reviewer=actor,status=body['verdict'],tests=body['tests'],seq=seq)
            if kind == 'verify':
                roles[actor]['reviews_written'] += 1
                outcomes[body.get('verdict','unspecified')] += 1
            if kind == 'challenge':
                roles[actor]['challenges_raised'] += 1
            elif kind == 'suggested':
                roles[actor]['decisions_suggested'] += 1
                if (body.get('dissent') or '').strip():
                    roles[actor]['decisions_with_dissent'] += 1
            elif kind == 'confirmed':
                roles[actor]['decisions_confirmed'] += 1
                if (body.get('dissent') or '').strip():
                    roles[actor]['decisions_with_dissent'] += 1

            # Verifiable usage accumulation (only explicit reported usage, deduplicated by seq)
            if kind not in ('created', 'take', 'renew', 'release'):
                role_usage_acc[actor]['events'] += 1
                u = body.get('usage')
                if isinstance(u, dict) and u:
                    role_usage_acc[actor]['reported'] += 1
                    for k in ('input_tokens', 'output_tokens', 'cached_tokens', 'total_tokens'):
                        if k in u:
                            role_usage_acc[actor][k] += int(u[k])
                    if 'cost_usd' in u:
                        role_usage_acc[actor]['cost_usd'] += float(u['cost_usd'])
                    if u.get('source'):
                        role_usage_acc[actor]['sources'].add(u['source'])


        tname = body.get('task')
        if tname:
            trec = task_events.setdefault(tname, {
                'offered_at': None, 'first_take_at': None, 'last_take_at': None,
                'deliver_at': None, 'verify_at': None, 'renews': 0, 'releases': 0,
                'refs': [], 'deliver_actor': None, 'verify_actor': None,
            })
            if kind == 'task':
                trec['offered_at'] = ev['at']
                trec['refs'] = body.get('refs', [])
                if any(event_by_seq.get(r, {}).get('kind') in ('deliver', 'challenge') for r in trec['refs']):
                    rework_tasks.add(tname)
            elif kind == 'take':
                if trec['first_take_at'] is None:
                    trec['first_take_at'] = ev['at']
                trec['last_take_at'] = ev['at']
            elif kind == 'renew':
                trec['renews'] += 1
            elif kind == 'release':
                trec['releases'] += 1
            elif kind == 'deliver':
                trec['deliver_at'] = ev['at']
                trec['deliver_actor'] = actor
            elif kind == 'verify':
                trec['verify_at'] = ev['at']
                trec['verify_actor'] = actor
                trec['verdict'] = body.get('verdict','unspecified')

        # Artifacts & verified structured reports (test_report / acceptance_report)
        for obj in body.get('artifacts', []):
            copied = json.loads(json.dumps(obj))
            assets.verify(board.root, board.store, copied, check=True)
            frozen_ok = bool(copied['files']) and all(
                f.get('method') != 'reference' and f.get('verified') is True for f in copied['files']
            )
            if actor in roles:
                if frozen_ok:
                    role_artifact_versions[actor].add((bid, copied['version']))
                    for f in copied['files']:
                        role_artifact_files[actor].add((f['path'], f['sha256']))
                else:
                    for f in copied['files']:
                        if f.get('method') == 'reference' or f.get('verified') is not True:
                            role_unverified_files[actor].add((f['path'], f['sha256']))
            # Parse verified frozen JSON reports only (never trust tampered/unfrozen/contradictory files)
            for f in copied['files']:
                if not f['path'].endswith('.json'):
                    continue
                if f.get('method') == 'reference' or not f.get('verified') or not f.get('snapshot'):
                    unverified_excluded += 1
                    continue
                try:
                    data = json.loads(Path(f['snapshot']).read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                schema = data.get('schema')
                if schema not in ('v3.test_report.v1', 'v3.acceptance_report.v1'):
                    continue
                rkey = (schema, f['sha256'],body.get('edition') if schema=='v3.acceptance_report.v1' else None)
                if rkey in seen_reports:
                    continue
                seen_reports.add(rkey)
                if schema == 'v3.test_report.v1' and actor in roles:
                    v = str(data.get('verdict','')).lower()
                    total_cases=data.get('total_tests',0)
                    if type(total_cases)!=int or total_cases<0:
                        unverified_excluded+=1
                        continue
                    if v == 'pass' and (data.get('zero_tests') or total_cases <= 0):
                        unverified_excluded += 1
                        continue
                    if v in ('pass', 'fail', 'incomplete'):
                        roles[actor]['verified_test_reports'][v] += 1
                        roles[actor]['verified_test_reports']['total_cases'] += total_cases
                elif schema == 'v3.acceptance_report.v1':
                    # A report is a versioned measurement, never add snapshots together.
                    try:
                        measurements={}
                        for cand in data['candidates']:
                            who=cand['actor']
                            if who not in roles:continue
                            counts=cand['counts']
                            values={k:counts.get(k,0) for k in roles[who]['adoption']}
                            if any(type(v)!=int or v<0 for v in values.values()):raise ValueError
                            if who in measurements:raise ValueError
                            measurements[who]=values
                        extra=data.get('unattributed_changes',{}).get('extra_files',[])
                        editions[body.get('edition','unspecified')]=dict(
                            seq=seq, digest=f['sha256'],tree=data.get('final_tree_sha256'),
                            counts=measurements,extra=len(extra),status=data.get('overall_status'))
                    except (KeyError,TypeError,ValueError,AttributeError):
                        unverified_excluded+=1

    selected=next((k for k in ('release','integrated','candidate','unspecified') if k in editions),None)
    if selected:
        extra_unattributed_files=editions[selected]['extra']
        for who,counts in editions[selected]['counts'].items():
            roles[who]['adoption']=counts
    issues=decisions.issues(events)
    for issue in issues.values():
        author=roles[issue['author']]
        author['issues_reported']+=1
        if issue['state'] in ('confirmed','fixed'):
            author['falsifications_effective']+=1
        if issue['state']=='fixed':
            roles[issue['fixer']]['issues_resolved']+=1

    # Stage log index (ignore @blind while blind_active to prevent any timing inference)
    stage_by_task = {}
    for row in stage_logs:
        if blind_active and row['task'] == '@blind':
            continue
        stage_by_task.setdefault(row['task'], []).append(row)

    # Handoff indexing by task
    deliveries_by_task = {}
    transport_counts = {}
    recovery_count = 0
    if handoff_rows is not None:
        for d in handoff_rows:
            if d['board'] != bid:
                continue
            if blind_active and d['task'] == '@blind':
                continue
            deliveries_by_task.setdefault(d['task'], []).append(d)
            if d['recovered_prior']:
                recovery_count += 1
            else:
                st = d['effective_state']
                transport_counts[st] = transport_counts.get(st, 0) + 1
    for it in intents:
        if blind_active and it['task'] == '@blind':
            continue
        if handoff_rows is not None and it['task'] not in deliveries_by_task:
            transport_counts['unsent'] = transport_counts.get('unsent', 0) + 1

    # Per-task funnel & timing
    task_funnel = {
        'total': len(jobs), 'file_tasks': 0, 'offered': 0, 'claimed': 0,
        'working': 0, 'delivered': 0, 'verified': 0, 'expired': 0,
        'rework_tasks': len(rework_tasks), 'lease_reclaims': 0,
    }
    task_rows = []
    for j in jobs:
        tname = j['task']
        rec = j['recipient']
        state = tracking.job_state(j)
        spec = json.loads(task_specs.get(tname, '{}'))
        is_file = bool(spec.get('file_task') or json.loads(j['paths']))
        if is_file:
            task_funnel['file_tasks'] += 1
        if state in task_funnel:
            task_funnel[state] += 1
        if j['epoch'] > 1:
            task_funnel['lease_reclaims'] += 1
        if rec in roles:
            roles[rec]['tasks_assigned'] += 1
            if state in ('delivered', 'verified'):
                roles[rec]['tasks_delivered'] += 1
            if state == 'verified':
                roles[rec]['tasks_verified'] += 1

        tev = task_events.get(tname, {})

        t_stages = stage_by_task.get(tname, [])
        first_read = next((s['at'] for s in t_stages if s['phase'] in ('read', 'claimed')), None)
        if not t_stages and tev.get('offered_at'):
            missing_stage_history += 1
        pickup_at = first_read or tev.get('first_take_at')
        wait_s = _safe_delta(tev.get('offered_at'), pickup_at, anomalies)
        work_s = _safe_delta(tev.get('last_take_at') or tev.get('first_take_at'), tev.get('deliver_at'), anomalies)
        verify_s = _safe_delta(tev.get('deliver_at'), tev.get('verify_at'), anomalies)

        if rec in roles:
            role_wait[rec].append(wait_s)
            role_work[rec].append(work_s)
        v_actor = tev.get('verify_actor')
        if v_actor in roles:
            role_verify[v_actor].append(verify_s)

        d_list = deliveries_by_task.get(tname, [])
        active_d = next((x for x in d_list if not x['recovered_prior']), None)
        task_rows.append({
            'task': tname,
            'recipient': rec,
            'file_task': is_file,
            'state': state,
            'verdict': tev.get('verdict'),
            'epoch': j['epoch'],
            'rework': tname in rework_tasks,
            'wait_s': wait_s,
            'work_s': work_s,
            'verify_s': verify_s,
            'transport': active_d['effective_state'] if active_d else ('unknown' if handoff_unreadable else 'none'),
            'recoveries': sum(1 for x in d_list if x['recovered_prior']),
        })

    # Finalize per-role aggregates
    for r in roles:
        roles[r]['artifacts_frozen_versions'] = len(role_artifact_versions[r])
        roles[r]['artifacts_frozen_files'] = len(role_artifact_files[r])
        roles[r]['artifacts_unverified_files'] = len(role_unverified_files[r])
        roles[r]['wait'] = _summarize_durations(role_wait[r])
        roles[r]['work'] = _summarize_durations(role_work[r])
        roles[r]['verify'] = _summarize_durations(role_verify[r])
        ua = role_usage_acc[r]
        if ua['reported'] == 0:
            roles[r]['usage'] = {
                'status': 'unknown',
                'reported_events': 0,
                'total_events': ua['events'],
                'label': '未知（无核实用量回执）',
            }
        else:
            st = 'reported' if ua['reported'] >= ua['events'] and ua['events'] > 0 else 'partial'
            roles[r]['usage'] = {
                'status': st,
                'reported_events': ua['reported'],
                'total_events': ua['events'],
                'input_tokens': ua['input_tokens'],
                'output_tokens': ua['output_tokens'],
                'cached_tokens': ua['cached_tokens'],
                'total_tokens': ua['total_tokens'] or (ua['input_tokens'] + ua['output_tokens']),
                'cost_usd': round(ua['cost_usd'], 6) if ua['cost_usd'] else None,
                'sources': sorted(ua['sources']),
                'label': f'{ua["reported"]}/{ua["events"]} 条含用量回执',
            }

    if blind_active:
        blind_info = {'status': 'blind_in_progress', 'revealed': False, 'reveal_seconds': None}
    elif len(proposal_times) >= 2 and created_at is not None:
        blind_info = {
            'status': 'revealed',
            'revealed': True,
            'reveal_seconds': _safe_delta(created_at, proposal_times[1], anomalies),
        }
    else:
        blind_info = {'status': 'open', 'revealed': True, 'reveal_seconds': None}

    return {
        'schema': 'v3.metrics.v2',
        'project': board.project,
        'board': bid,
        'mode': info['mode'],
        'blind': blind_active,
        'blind_round': blind_info,
        'events_total': len(seen_seqs),
        'events_by_kind': kind_counts,
        'tasks': task_funnel,
        'task_details': task_rows,
        'issues':issues,'reviews':outcomes,'holdouts':holdouts,
        'editions':editions,'adoption_basis':selected,
        'observed_usage':receipts.summary([d for d in handoff_rows or [] if d['board']==bid and not blind_active]),
        'handoff': {
            'status': 'unreadable' if handoff_unreadable else ('unavailable' if handoff_rows is None else 'ok'),
            'transport_counts': transport_counts,
            'recoveries': recovery_count,
        },
        'participants': roles,
        'data_quality': {
            'unverified_reports_excluded': unverified_excluded,
            'missing_stage_history': missing_stage_history,
            'clock_anomalies': len(anomalies),
            'unattributed_extra_files_seen': extra_unattributed_files,
            'scoring_policy': 'no_vanity_score_preserve_falsification',
        },
    }


def board_metrics(board, bid):
    """Compute read-only collaboration metrics for a single board in the bound project."""
    handoff_rows, unreadable = _load_handoff_rows(board, bid)
    with closing(board.connect()) as db:
        db.execute('BEGIN')
        return _collect_board_stats(board, bid, db, handoff_rows, unreadable)


def project_metrics(board):
    """Compute read-only collaboration metrics across all boards in the bound project only."""
    handoff_rows, unreadable = _load_handoff_rows(board, None)
    per_board = []
    with closing(board.connect()) as db:
        db.execute('BEGIN')
        ids = [r[0] for r in db.execute('SELECT id FROM boards ORDER BY created DESC')]
        for bid in ids:
            per_board.append(_collect_board_stats(board, bid, db, handoff_rows, unreadable))

    agg_roles = {r: _empty_role() for r in ('astra', 'neon', 'user')}
    for b in per_board:
        for r, item in b['participants'].items():
            dst = agg_roles[r]
            dst['events_total'] += item['events_total']
            for k, v in item['events_by_kind'].items():
                dst['events_by_kind'][k] = dst['events_by_kind'].get(k, 0) + v
            for field in ('artifacts_frozen_versions', 'artifacts_frozen_files', 'artifacts_unverified_files',
                          'tasks_assigned', 'tasks_delivered', 'tasks_verified', 'challenges_raised',
                          'falsifications_effective', 'issues_resolved', 'reviews_written', 'tests_sealed', 'issues_reported',
                          'decisions_suggested', 'decisions_confirmed', 'decisions_with_dissent'):
                dst[field] += item[field]
            for k in dst['verified_test_reports']:
                dst['verified_test_reports'][k] += item['verified_test_reports'][k]
            for k in dst['adoption']:
                dst['adoption'][k] += item['adoption'][k]

    # Aggregate durations & usage cleanly across boards
    for r in agg_roles:
        for bucket in ('wait', 'work', 'verify'):
            totals = [b['participants'][r][bucket]['total_s'] for b in per_board if b['participants'][r][bucket]['total_s'] is not None]
            counts = sum(b['participants'][r][bucket]['count'] for b in per_board)
            medians = [b['participants'][r][bucket]['median_s'] for b in per_board if b['participants'][r][bucket]['median_s'] is not None]
            agg_roles[r][bucket] = {
                'count': counts,
                'median_s': round(median(medians), 2) if medians else None,
                'total_s': round(sum(totals), 2) if totals else None,
            }
        u_items = [b['participants'][r]['usage'] for b in per_board if b['participants'][r]['usage']['status'] != 'unknown']
        if not u_items:
            agg_roles[r]['usage'] = {'status': 'unknown', 'label': '未知（无核实用量回执）'}
        else:
            rep = sum(x['reported_events'] for x in u_items)
            tot = sum(b['participants'][r]['usage'].get('total_events', 0) for b in per_board)
            in_t = sum(x['input_tokens'] for x in u_items)
            out_t = sum(x['output_tokens'] for x in u_items)
            c_t = sum(x['cached_tokens'] for x in u_items)
            t_t = sum(x['total_tokens'] for x in u_items)
            costs = [x['cost_usd'] for x in u_items if x.get('cost_usd') is not None]
            agg_roles[r]['usage'] = {
                'status': 'reported' if tot and rep >= tot else 'partial',
                'reported_events': rep,
                'total_events': tot,
                'input_tokens': in_t,
                'output_tokens': out_t,
                'cached_tokens': c_t,
                'total_tokens': t_t,
                'cost_usd': round(sum(costs), 6) if costs else None,
                'label': f'{rep} 条含用量回执',
            }

    return {
        'schema': 'v3.project_metrics.v2',
        'project': board.project,
        'boards_count': len(per_board),
        'observed_usage':receipts.summary([d for d in handoff_rows or [] if d['board'] in {b['board'] for b in per_board if not b['blind']}]),
        'participants': agg_roles,
        'boards': per_board,
    }


def _fmt_sec(val):
    if val is None:
        return '未知'
    if val < 60:
        return f'{val:.1f}s'
    return f'{val / 60:.1f}m'


def _fmt_usage(u):
    if u.get('status') == 'unknown':
        return '未知'
    tok = u.get('total_tokens', 0)
    cost = f' / ${u["cost_usd"]:.4f}' if u.get('cost_usd') is not None else ''
    tag = '' if u.get('status') == 'reported' else '（部分）'
    return f'{tok} tok{cost}{tag}'


def breakdown(stats):
    r=stats['reviews']
    lines=[f"复核通过 {r['accepted']} · 需返工 {r['changes_requested']} · 拒绝 {r['rejected']} · 证据不足 {r['inconclusive']} · 旧版未定 {r['unspecified']}"]
    for route,summary in stats.get('observed_usage',{}).items():
        totals=summary['totals']
        lines.append(f"{route} 客户端回执 {summary['receipts']}/{summary['attempts']} · 总 Token {totals.get('total_tokens','未知')} · 缓存读 {totals.get('cached_tokens','未知')}（与自报分列）")
    for name,item in stats['participants'].items():
        if item['reviews_written'] or item['tests_sealed']:
            lines.append(f"{name} 完成复核 {item['reviews_written']} 次，封存测试 {item['tests_sealed']} 份")
    if stats['events_by_kind'].get('memory_reuse'):
        lines.append(f"本板登记经验复用 {stats['events_by_kind']['memory_reuse']} 次")
    for k,v in stats['holdouts'].items():
        lines.append(f"隐藏验收 {k} · {v['reviewer']} · {v['status']} · {v.get('tests','—')} 项")
    for k,v in stats['issues'].items():
        lines.append(f"{k} · {v['state']} · v{v['version']} · {v['author']} 提出 · {v['title'][:120]} · 事件 {v['history']}")
    for k,v in stats['editions'].items():
        lines.append(f"采用快照 {k} · #{v['seq']} · {str(v['tree'] or '未知版本')[:12]}"+(' · 当前统计依据' if k==stats['adoption_basis'] else ''))
    return lines


def render_md(stats):
    """Render collaboration stats as concise Markdown (safe during blind rounds)."""
    if stats.get('blind'):
        return '## 协作统计\n\n盲投进行中（揭示后统计，不泄露未公开提案、耗时或附件信息）。'
    t = stats['tasks']
    lines = [
        '## 协作统计（不按产量打分，保留反例与证伪贡献）',
        f"- 公开事件: {stats['events_total']} | 任务: {t['total']}（文件任务 {t['file_tasks']} / 待复核 {t['delivered']} / 已复核 {t['verified']} / 返工 {t['rework_tasks']} / 重领 {t['lease_reclaims']}）",
        f"- 接棒统计: {assets.canonical(stats['handoff']['transport_counts'])}（恢复 {stats['handoff']['recoveries']} 次）",
        '',
        '| 参与者 | 事件 | 冻结产物 | 交付/复核 | 问题/证实 | 闭环解决 | 等待/工作耗时(中位) | 核实测试(过/败/缺) | 原样/改写采用 | 自报用量 |',
        '|---|---:|---:|---:|---:|---:|---|---|---|---|',
    ]
    for role in ('astra', 'neon', 'user'):
        p = stats['participants'][role]
        tr = p['verified_test_reports']
        ad = p['adoption']
        lines.append(
            f"| {role} | {p['events_total']} | {p['artifacts_frozen_files']} | "
            f"{p['tasks_delivered']}/{p['tasks_verified']} | {p['issues_reported']}/{p['falsifications_effective']} | "
            f"{p['issues_resolved']} | {_fmt_sec(p['wait']['median_s'])}/{_fmt_sec(p['work']['median_s'])} | "
            f"{tr['pass']}/{tr['fail']}/{tr['incomplete']} | {ad['adopted_exact']}/{ad['adopted_adapted']} | "
            f"{_fmt_usage(p['usage'])} |"
        )
    lines.extend(['']+['- '+line for line in breakdown(stats)])
    dq = stats['data_quality']
    if dq['unverified_reports_excluded'] or dq['clock_anomalies']:
        lines.append(f"\n> 数据校验提示：已排除未验报告 {dq['unverified_reports_excluded']} 份，时钟异常 {dq['clock_anomalies']} 条。")
    return '\n'.join(lines)


def render_html(stats):
    """Render collaboration stats as an escaped, CSP-safe HTML section for observer pages."""
    if stats.get('blind'):
        return '<section class="stats"><b>协作统计</b><p>盲投进行中（揭示后统计，不泄露未公开提案、耗时或附件信息）。</p></section>'
    t = stats['tasks']
    rows_html = []
    for role in ('astra', 'neon', 'user'):
        p = stats['participants'][role]
        tr = p['verified_test_reports']
        ad = p['adoption']
        rows_html.append(
            '<tr>'
            f'<td>{escape(role)}</td>'
            f'<td>{p["events_total"]}</td>'
            f'<td>{p["artifacts_frozen_files"]}</td>'
            f'<td>{p["tasks_delivered"]}/{p["tasks_verified"]}</td>'
            f'<td>{p["issues_reported"]}/{p["falsifications_effective"]}</td>'
            f'<td>{p["issues_resolved"]}</td>'
            f'<td>{escape(_fmt_sec(p["wait"]["median_s"]))} / {escape(_fmt_sec(p["work"]["median_s"]))}</td>'
            f'<td>{tr["pass"]}/{tr["fail"]}/{tr["incomplete"]}</td>'
            f'<td>{ad["adopted_exact"]}/{ad["adopted_adapted"]}</td>'
            f'<td>{escape(_fmt_usage(p["usage"]))}</td>'
            '</tr>'
        )
    summary = (
        f"公开事件 {stats['events_total']} · 任务 {t['total']}（文件 {t['file_tasks']} / 已复核 {t['verified']} / 返工 {t['rework_tasks']}）"
        f" · 恢复 {stats['handoff']['recoveries']} 次 · 不按产量打分，保留证伪贡献"
    )
    return (
        '<section class="stats">'
        f'<b>协作统计</b> <small>{escape(summary)}</small>'
        '<table><thead><tr>'
        '<th>角色</th><th>事件</th><th>产物</th><th>交付/复核</th><th>问题/证实</th>'
        '<th>解决</th><th>等待/工作</th><th>核实测试</th><th>原样/改写</th><th>自报用量</th>'
        '</tr></thead><tbody>' + ''.join(rows_html) + '</tbody></table>'
        + ''.join('<p>'+escape(line)+'</p>' for line in breakdown(stats)) + '</section>'
    )
