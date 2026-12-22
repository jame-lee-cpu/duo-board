"""Automated isolated patch verification, adoption ratio measurement, and reverse attribution."""
import ast
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from . import assets, sandbox
from .core import check

_HUNK_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$')
_FORBIDDEN_PATCH_RE = re.compile(
    r'(^|/)(\.git/|\.env($|\.)|\.collab_exchange/|node_modules/|sessions/|data/|logs?/|private/|credentials|__pycache__/|venv/|dist-cache/|demo-output/)'
    r'|secret|password|api[_-]?key|auth\.json|token\.json|id_rsa|id_ed25519',
    re.I,
)


def _unquote_git_path(raw):
    """Decode git C-style quoted UTF-8 octal paths (e.g. Chinese filenames)."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out = bytearray()
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == '\\' and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in '01234567' and i + 3 < len(inner) and all(c in '01234567' for c in inner[i + 1:i + 4]):
                    out.append(int(inner[i + 1:i + 4], 8))
                    i += 4
                    continue
                esc = {'n': 10, 'r': 13, 't': 9, '\\': 92, '"': 34}.get(nxt)
                if esc is not None:
                    out.append(esc)
                    i += 2
                    continue
            out.extend(ch.encode('utf-8'))
            i += 1
        return out.decode('utf-8')
    return s


def _strip_ab(path_str):
    p = _unquote_git_path(path_str)
    if p == '/dev/null':
        return None
    if p.startswith('a/') or p.startswith('b/'):
        return p[2:]
    return p


def repo_relative(name):
    """Validate a patch target path inside a repository (unified with sandbox.safe_relpath)."""
    return sandbox.safe_relpath(name)


def parse_patch(text):
    """Parse git diff / unified diff text into structured file and hunk records."""
    lines = text.splitlines(keepends=False)
    entries = []
    cur = None
    cur_hunk = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith('diff --git '):
            if cur is not None:
                entries.append(cur)
            cur_hunk = None
            cur = {
                'old_path': None, 'new_path': None, 'status': 'modified',
                'old_mode': None, 'new_mode': None, 'binary': False,
                'rename_from': None, 'rename_to': None, 'hunks': [],
                'added_lines': 0, 'removed_lines': 0,
            }
            # Fallback extraction for empty-file diffs without ---/+++ headers
            rest = line[len('diff --git '):]
            m = re.match(r'^(".*?"|\S+)\s+(".*?"|\S+)$', rest)
            if m:
                cur['old_path'] = _strip_ab(m.group(1))
                cur['new_path'] = _strip_ab(m.group(2))
            i += 1
            continue
        if cur is None and line.startswith('--- '):
            cur = {
                'old_path': None, 'new_path': None, 'status': 'modified',
                'old_mode': None, 'new_mode': None, 'binary': False,
                'rename_from': None, 'rename_to': None, 'hunks': [],
                'added_lines': 0, 'removed_lines': 0,
            }
        if cur is None:
            i += 1
            continue
        if line.startswith('new file mode '):
            cur['status'] = 'added'
            cur['new_mode'] = line.split()[-1]
            cur['old_path'] = None
        elif line.startswith('deleted file mode '):
            cur['status'] = 'deleted'
            cur['old_mode'] = line.split()[-1]
            cur['new_path'] = None
        elif line.startswith('old mode '):
            cur['old_mode'] = line.split()[-1]
        elif line.startswith('new mode '):
            cur['new_mode'] = line.split()[-1]
        elif line.startswith('rename from '):
            cur['status'] = 'renamed'
            cur['rename_from'] = _unquote_git_path(line[len('rename from '):])
            cur['old_path'] = cur['rename_from']
        elif line.startswith('rename to '):
            cur['status'] = 'renamed'
            cur['rename_to'] = _unquote_git_path(line[len('rename to '):])
            cur['new_path'] = cur['rename_to']
        elif line.startswith('GIT binary patch') or line.startswith('Binary files '):
            cur['binary'] = True
        elif line.startswith('--- '):
            p = _strip_ab(line[4:].split('\t')[0])
            cur['old_path'] = p
            if p is None:
                cur['status'] = 'added'
        elif line.startswith('+++ '):
            p = _strip_ab(line[4:].split('\t')[0])
            cur['new_path'] = p
            if p is None:
                cur['status'] = 'deleted'
        elif line.startswith('@@ '):
            m = _HUNK_RE.match(line)
            check(m is not None, f'无效 hunk 头: {line}')
            cur_hunk = {
                'old_start': int(m.group(1)),
                'old_count': int(m.group(2)) if m.group(2) is not None else 1,
                'new_start': int(m.group(3)),
                'new_count': int(m.group(4)) if m.group(4) is not None else 1,
                'header': m.group(5).strip(),
                'lines': [],
                'no_eof_old': False,
                'no_eof_new': False,
            }
            cur['hunks'].append(cur_hunk)
        elif cur_hunk is not None:
            if line.startswith((' ', '+', '-')):
                cur_hunk['lines'].append(line)
                if line[0] == '+':
                    cur['added_lines'] += 1
                elif line[0] == '-':
                    cur['removed_lines'] += 1
            elif line.startswith('\\ No newline at end of file'):
                prev = cur_hunk['lines'][-1][0] if cur_hunk['lines'] else ''
                if prev == '-':
                    cur_hunk['no_eof_old'] = True
                elif prev == '+':
                    cur_hunk['no_eof_new'] = True
                else:
                    cur_hunk['no_eof_old'] = True
                    cur_hunk['no_eof_new'] = True
        i += 1
    if cur is not None:
        entries.append(cur)
    return entries


def validate_patch(entries, *, allowed_scope=None, strict_secrets=False):
    """Validate patch targets for path safety, symlink modes, scope, and accidental secrets."""
    scope_keys = {assets.path_key(p) for p in allowed_scope} if allowed_scope is not None else None
    changed_files = []
    scope_violations = []
    secret_warnings = []
    for e in entries:
        for mode in (e.get('old_mode'), e.get('new_mode')):
            if mode and mode.startswith('120'):
                raise ValueError(f'拒绝软链接模式补丁 ({mode})')
        paths = [p for p in (e['old_path'], e['new_path'], e['rename_from'], e['rename_to']) if p]
        check(bool(paths), '补丁条目缺少目标路径')
        for p in paths:
            repo_relative(p)
            if scope_keys is not None and assets.path_key(p) not in scope_keys:
                scope_violations.append(p)
        target = e['new_path'] or e['old_path']
        if target not in changed_files:
            changed_files.append(target)
        # Scan added text lines for credentials (synthetic test files warn unless strict_secrets=True)
        added_blob = '\n'.join(
            ln[1:] for h in e['hunks'] for ln in h['lines'] if ln.startswith('+')
        ).encode('utf-8')
        if added_blob and Path(target).suffix.lower()[1:] not in assets.BINARY_TYPES:
            is_test = Path(target).name.startswith('test_')
            try:
                assets.scan_secrets(added_blob, target)
            except ValueError as exc:
                if strict_secrets or not is_test:
                    raise
                secret_warnings.append(str(exc))
    if scope_violations:
        raise ValueError(f'补丁超出允许变更范围: {sorted(set(scope_violations))}')
    return {
        'changed_files': changed_files,
        'secret_warnings': secret_warnings,
        'files_count': len(entries),
        'added_lines': sum(e['added_lines'] for e in entries),
        'removed_lines': sum(e['removed_lines'] for e in entries),
    }


def _apply_hunks_pure(old_text, hunks):
    """Strict zero-fuzz pure-Python unified diff applier."""
    has_trailing_nl = old_text.endswith('\n') if old_text else False
    src_lines = old_text.splitlines()
    out = []
    pos = 0
    for idx, h in enumerate(hunks):
        target_idx = max(h['old_start'] - 1, 0) if h['old_count'] > 0 else h['old_start']
        if target_idx < pos or target_idx > len(src_lines):
            raise ValueError(f'hunk #{idx + 1} 行号越界或重叠')
        out.extend(src_lines[pos:target_idx])
        cur = target_idx
        for raw in h['lines']:
            tag, body = raw[0], raw[1:]
            if tag == ' ':
                if cur >= len(src_lines) or src_lines[cur] != body:
                    raise ValueError(f'hunk #{idx + 1} 上下文不匹配')
                out.append(body)
                cur += 1
            elif tag == '-':
                if cur >= len(src_lines) or src_lines[cur] != body:
                    raise ValueError(f'hunk #{idx + 1} 删除行不匹配')
                cur += 1
            elif tag == '+':
                out.append(body)
        pos = cur
        if h['no_eof_new']:
            has_trailing_nl = False
        elif h['lines'] and any(x.startswith('+') for x in h['lines']):
            has_trailing_nl = True
    out.extend(src_lines[pos:])
    if not out:
        return ''
    return '\n'.join(out) + ('\n' if has_trailing_nl else '')


def _check_python_syntax(target_dir, rel_paths):
    errors = []
    root = Path(target_dir)
    for rel in rel_paths:
        if not rel.endswith('.py'):
            continue
        p = root / rel
        if not p.is_file() or p.is_symlink():
            continue
        try:
            ast.parse(p.read_text(encoding='utf-8'), filename=rel)
        except (SyntaxError, UnicodeDecodeError) as exc:
            errors.append({'file': rel, 'error': str(exc)})
    return errors


def apply_patch_to_dir(target_dir, patch_path, *, allowed_scope=None, strict_secrets=False):
    """Validate and apply a unified/git patch cleanly inside an isolated target directory."""
    root = Path(target_dir).resolve(strict=True)
    pfile = Path(patch_path).resolve(strict=True)
    check(pfile.is_file() and not pfile.is_symlink(), '补丁文件无效')
    raw_bytes = pfile.read_bytes()
    patch_sha = assets.digest(raw_bytes)
    text = raw_bytes.decode('utf-8', errors='replace')
    entries = parse_patch(text)
    if not entries:
        return {
            'apply_status': 'invalid_patch',
            'patch_sha256': patch_sha,
            'error': '补丁不含有效 diff 条目',
            'changed_files': [],
            'syntax_errors': [],
            'method': 'none',
        }
    try:
        meta = validate_patch(entries, allowed_scope=allowed_scope, strict_secrets=strict_secrets)
    except ValueError as exc:
        return {
            'apply_status': 'security_blocked',
            'patch_sha256': patch_sha,
            'error': str(exc),
            'changed_files': [e['new_path'] or e['old_path'] for e in entries if e['new_path'] or e['old_path']],
            'syntax_errors': [],
            'method': 'validator',
        }

    git_bin = shutil.which('git') or ('/usr/bin/git' if Path('/usr/bin/git').is_file() else None)
    if git_bin:
        env = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8', 'HOME': str(root)}
        chk = subprocess.run(
            [git_bin, 'apply', '--check', str(pfile)],
            cwd=str(root), env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        )
        if chk.returncode != 0:
            return {
                'apply_status': 'conflict',
                'patch_sha256': patch_sha,
                'error': (chk.stderr or chk.stdout).strip()[:400],
                'changed_files': meta['changed_files'],
                'added_lines': meta['added_lines'],
                'removed_lines': meta['removed_lines'],
                'secret_warnings': meta['secret_warnings'],
                'syntax_errors': [],
                'method': 'git-apply',
            }
        app = subprocess.run(
            [git_bin, 'apply', str(pfile)],
            cwd=str(root), env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
        )
        if app.returncode != 0:
            return {
                'apply_status': 'conflict',
                'patch_sha256': patch_sha,
                'error': (app.stderr or app.stdout).strip()[:400],
                'changed_files': meta['changed_files'],
                'syntax_errors': [],
                'method': 'git-apply',
            }
        method = 'git-apply'
    else:
        # Pure-Python strict zero-fuzz fallback
        if any(e['binary'] for e in entries):
            return {
                'apply_status': 'invalid_patch',
                'patch_sha256': patch_sha,
                'error': '缺少 git，纯 Python 回退不支持二进制补丁',
                'changed_files': meta['changed_files'],
                'syntax_errors': [],
                'method': 'pure-python',
            }
        staged_updates = []
        try:
            for e in entries:
                if e['status'] == 'added':
                    dst = root / e['new_path']
                    check(not os.path.lexists(dst), f'新增目标已存在: {e["new_path"]}')
                    new_text = _apply_hunks_pure('', e['hunks'])
                    staged_updates.append(('write', dst, new_text))
                elif e['status'] == 'deleted':
                    src = root / e['old_path']
                    check(src.is_file() and not src.is_symlink(), f'待删目标缺失: {e["old_path"]}')
                    _apply_hunks_pure(src.read_text(encoding='utf-8'), e['hunks'])
                    staged_updates.append(('delete', src, None))
                else:
                    src = root / e['old_path']
                    dst = root / e['new_path']
                    check(src.is_file() and not src.is_symlink(), f'目标文件缺失: {e["old_path"]}')
                    new_text = _apply_hunks_pure(src.read_text(encoding='utf-8'), e['hunks'])
                    if src != dst:
                        staged_updates.append(('delete', src, None))
                    staged_updates.append(('write', dst, new_text))
        except (ValueError, OSError) as exc:
            return {
                'apply_status': 'conflict',
                'patch_sha256': patch_sha,
                'error': str(exc)[:400],
                'changed_files': meta['changed_files'],
                'syntax_errors': [],
                'method': 'pure-python',
            }
        for op, path, content in staged_updates:
            if op == 'delete':
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                path.write_text(content, encoding='utf-8')
        method = 'pure-python'

    # Post-apply safety check: ensure no symlinks were introduced
    for rel in meta['changed_files']:
        p = root / rel
        if os.path.lexists(p):
            check(not p.is_symlink() and p.resolve(strict=True).is_relative_to(root), f'应用后出现非法链接: {rel}')
    syntax_errors = _check_python_syntax(root, meta['changed_files'])
    return {
        'apply_status': 'clean' if not syntax_errors else 'syntax_error',
        'patch_sha256': patch_sha,
        'changed_files': meta['changed_files'],
        'added_lines': meta['added_lines'],
        'removed_lines': meta['removed_lines'],
        'secret_warnings': meta['secret_warnings'],
        'syntax_errors': syntax_errors,
        'method': method,
    }


def apply_patch_isolated(baseline_root, patch_path, *, manifest=None, allowed_scope=None, strict_secrets=False):
    """Apply patch in a fresh isolated copy of baseline_root; never modifies original files."""
    with tempfile.TemporaryDirectory(prefix='v3-patch-') as tmp:
        iso = Path(tmp) / 'repo'
        staged = sandbox.stage_workspace(baseline_root, iso, manifest=manifest)
        res = apply_patch_to_dir(iso, patch_path, allowed_scope=allowed_scope, strict_secrets=strict_secrets)
        _, patched_digest = sandbox.tree_hashes(iso)
        res['baseline_tree_sha256'] = staged['baseline_tree_sha256']
        res['patched_tree_sha256'] = patched_digest
        return res


def _read_tree_bytes(directory, rel_paths):
    """Strictly read ONLY the explicitly scoped rel_paths inside directory (never scans unlisted files)."""
    return sandbox.read_safe_files(directory, rel_paths)


def _normalize_code_lines(lines):
    out = []
    for ln in lines:
        s = ' '.join(ln.strip().split())
        if not s or s.startswith('#'):
            continue
        out.append(s)
    return out


def _python_symbol_ranges(text):
    """Map line numbers to enclosing Python function/class names for context-anchored matching."""
    ranges = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return ranges
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, 'lineno', 0)
            end = getattr(node, 'end_lineno', start)
            if start and end:
                ranges.append((node.name, start, end))
    return ranges


def _symbol_at(ranges, line_no):
    hits = [r for r in ranges if r[1] <= line_no <= r[2]]
    if not hits:
        return None
    return min(hits, key=lambda r: r[2] - r[1])


def _classify_hunks(base_text, cand_text, final_text, is_py=False):
    """Classify each hunk of (base -> cand) against final_text using context and AST scope."""
    diff_lines = list(difflib.unified_diff(
        base_text.splitlines(), cand_text.splitlines(),
        fromfile='a/file', tofile='b/file', lineterm='', n=3,
    ))
    parsed = parse_patch('\n'.join(diff_lines))
    if not parsed or not parsed[0]['hunks']:
        return []
    final_lines = final_text.splitlines()
    base_symbols = _python_symbol_ranges(base_text) if is_py else []
    final_symbols = _python_symbol_ranges(final_text) if is_py else []
    results = []
    for idx, h in enumerate(parsed[0]['hunks']):
        ctx = [ln[1:] for ln in h['lines'] if ln.startswith(' ')]
        added = [ln[1:] for ln in h['lines'] if ln.startswith('+')]
        removed = [ln[1:] for ln in h['lines'] if ln.startswith('-')]
        # Determine target search window in final_lines using AST symbol or line neighborhood
        sym = _symbol_at(base_symbols, h['old_start']) if base_symbols else None
        window_lines = None
        if sym:
            match_syms = [r for r in final_symbols if r[0] == sym[0]]
            if match_syms:
                best = min(match_syms, key=lambda r: abs(r[1] - h['old_start']))
                lo = max(0, best[1] - 4)
                hi = min(len(final_lines), best[2] + 4)
                window_lines = final_lines[lo:hi]
        if window_lines is None:
            # Anchor via context lines if present, else generous window around hunk
            anchor_pos = None
            non_empty_ctx = [c for c in ctx if c.strip()]
            if non_empty_ctx:
                first_ctx = non_empty_ctx[0]
                matches = [i for i, ln in enumerate(final_lines) if ln == first_ctx]
                if matches:
                    anchor_pos = min(matches, key=lambda i: abs(i - max(0, h['old_start'] - 1)))
            center = anchor_pos if anchor_pos is not None else max(0, h['old_start'] - 1)
            span = max(30, len(h['lines']) * 3)
            window_lines = final_lines[max(0, center - span):min(len(final_lines), center + span)]

        window_str = '\n'.join(window_lines)
        added_norm = _normalize_code_lines(added)
        removed_norm = _normalize_code_lines(removed)
        win_norm = _normalize_code_lines(window_lines)

        # Check exact sequence match in window (avoids short-line false positives)
        exact_added = (not added) or ('\n'.join(added) in window_str)
        removed_gone = (not removed) or ('\n'.join(removed) not in window_str)
        removed_still_present = bool(removed) and ('\n'.join(removed) in window_str)

        if exact_added and removed_gone:
            status = 'adopted_exact'
            sim = 1.0
        elif removed_still_present and (not added or '\n'.join(added) not in window_str):
            status = 'not_adopted'
            sim = 0.0
        else:
            # Compute token/line overlap similarity within the aligned window only
            if added_norm:
                matched = sum(1 for ln in added_norm if ln in win_norm)
                line_ratio = matched / len(added_norm)
                seq_ratio = difflib.SequenceMatcher(None, added_norm, win_norm).ratio()
                # Also check best contiguous slice similarity inside window
                best_slice = 0.0
                k = len(added_norm)
                if len(win_norm) >= k and k > 0:
                    for start in range(len(win_norm) - k + 1):
                        r = difflib.SequenceMatcher(None, added_norm, win_norm[start:start + k]).ratio()
                        if r > best_slice:
                            best_slice = r
                sim = round(max(line_ratio, seq_ratio, best_slice), 3)
            else:
                # Pure deletion hunk: adopted if removed lines are gone
                sim = 1.0 if removed_gone else 0.0
            if sim >= 0.60 and (removed_gone or not removed_norm):
                status = 'adopted_adapted'
            else:
                status = 'superseded'
        results.append({
            'hunk': idx + 1,
            'old_start': h['old_start'],
            'symbol': sym[0] if sym else None,
            'status': status,
            'similarity': sim,
        })
    return results


def verify_adoption(
    baseline_dir,
    candidates,
    *,
    final_dir=None,
    final_patch=None,
    manifest=None,
    extra_files=None,
    test_report=None,
    run_tests=False,
    python_exe=None,
    venv_dir=None,
    include_doctor=True,
    report_out=None,
):
    """Verify candidate patches, per-file adoption ratios, reverse attribution, and bound test receipt."""
    check(bool(final_dir) ^ bool(final_patch), '请二选一提供 final_dir 或 final_patch')
    base_root = Path(baseline_dir).resolve(strict=True)
    explicit_extras = [str(repo_relative(p)) for p in (extra_files or [])]

    with tempfile.TemporaryDirectory(prefix='v3-accept-') as tmp:
        tmp_path = Path(tmp).resolve()
        base_iso = tmp_path / 'baseline'
        staged_base = sandbox.stage_workspace(base_root, base_iso, manifest=manifest)
        base_manifest = list(staged_base['manifest'])
        base_files = _read_tree_bytes(base_iso, base_manifest)

        # Stage and evaluate all candidates first so every candidate-added path enters the explicit inspection scope
        cand_staged = []
        cand_declared_paths = set()
        for idx, cand in enumerate(candidates):
            actor = cand.get('actor') or cand.get('name') or f'candidate-{idx + 1}'
            patch_path = cand.get('patch')
            cand_dir = cand.get('dir')
            apply_res = None
            cand_files = None
            if patch_path:
                c_iso = tmp_path / f'cand_{idx}'
                sandbox.stage_workspace(base_root, c_iso, manifest=manifest)
                apply_res = apply_patch_to_dir(c_iso, patch_path, allowed_scope=cand.get('allowed_scope'))
                if apply_res['apply_status'] in ('clean', 'syntax_error'):
                    c_scope = sorted(set(base_manifest) | set(apply_res.get('changed_files', [])))
                    cand_declared_paths.update(apply_res.get('changed_files', []))
                    cand_files = _read_tree_bytes(c_iso, c_scope)
            elif cand_dir:
                c_manifest = cand.get('manifest')
                if c_manifest is not None:
                    c_scope = [str(repo_relative(p)) for p in c_manifest]
                else:
                    c_scope = sorted(set(base_manifest) | set(explicit_extras))
                cand_declared_paths.update(c_scope)
                cand_files = _read_tree_bytes(Path(cand_dir), c_scope)
                apply_res = {'apply_status': 'clean', 'method': 'directory', 'syntax_errors': []}
            else:
                apply_res = {'apply_status': 'invalid_patch', 'error': '缺少 patch 或 dir'}
            cand_staged.append((cand, actor, apply_res, cand_files))

        final_patch_paths = set()
        if final_patch:
            final_iso = tmp_path / 'final'
            sandbox.stage_workspace(base_root, final_iso, manifest=manifest)
            final_apply = apply_patch_to_dir(final_iso, final_patch)
            check(final_apply['apply_status'] == 'clean', f'终态补丁无法干净应用: {final_apply.get("error", final_apply["apply_status"])}')
            final_patch_paths.update(final_apply.get('changed_files', []))
            final_path = final_iso
        else:
            final_path = Path(final_dir).resolve(strict=True)
            final_apply = None

        # Strict explicit scope for final_dir: baseline manifest + candidate paths + final_patch paths + explicit extra_files.
        # Never recursively scans unlisted private files in final_dir or candidate directories.
        inspect_scope = sorted(set(base_manifest) | cand_declared_paths | final_patch_paths | set(explicit_extras))
        final_files = _read_tree_bytes(final_path, inspect_scope)
        final_manifest = sorted(final_files.keys())
        _, final_digest = sandbox.tree_hashes(final_path, final_manifest)

        cand_reports = []
        cand_trees = []
        all_cand_changed = set()

        for cand, actor, apply_res, cand_files in cand_staged:
            if cand_files is None:
                cand_reports.append({
                    'actor': actor,
                    'board_ref': cand.get('board_ref'),
                    'apply': apply_res,
                    'denominator_files': 0,
                    'counts': {'adopted_exact': 0, 'adopted_adapted': 0, 'superseded': 0, 'not_adopted': 0, 'unverifiable': 1},
                    'exact_file_ratio': None,
                    'adapted_file_ratio': None,
                    'effective_file_ratio': None,
                    'files': [],
                })
                continue

            changed = sorted(f for f in (set(base_files) | set(cand_files)) if base_files.get(f) != cand_files.get(f))
            all_cand_changed.update(changed)
            cand_trees.append((actor, cand_files))

            counts = {'adopted_exact': 0, 'adopted_adapted': 0, 'superseded': 0, 'not_adopted': 0, 'unverifiable': 0}
            file_rows = []
            for f in changed:
                b_raw = base_files.get(f)
                c_raw = cand_files.get(f)
                fin_raw = final_files.get(f)
                hunks_detail = []
                if fin_raw == c_raw:
                    status = 'adopted_exact'
                elif fin_raw == b_raw:
                    status = 'not_adopted'
                else:
                    try:
                        b_txt = b_raw.decode('utf-8') if b_raw is not None else ''
                        c_txt = c_raw.decode('utf-8') if c_raw is not None else ''
                        fin_txt = fin_raw.decode('utf-8') if fin_raw is not None else ''
                        hunks_detail = _classify_hunks(b_txt, c_txt, fin_txt, is_py=f.endswith('.py'))
                        if not hunks_detail:
                            status = 'unverifiable'
                        else:
                            adopted_h = sum(1 for h in hunks_detail if h['status'] in ('adopted_exact', 'adopted_adapted'))
                            status = 'adopted_adapted' if adopted_h / len(hunks_detail) >= 0.4 else 'superseded'
                    except UnicodeDecodeError:
                        status = 'unverifiable'
                counts[status] += 1
                file_rows.append({
                    'path': f,
                    'status': status,
                    'candidate_sha256': assets.digest(c_raw) if c_raw is not None else None,
                    'final_sha256': assets.digest(fin_raw) if fin_raw is not None else None,
                    'hunks': hunks_detail,
                })
            denom = len(changed)
            cand_reports.append({
                'actor': actor,
                'board_ref': cand.get('board_ref'),
                'apply': apply_res,
                'denominator_files': denom,
                'counts': counts,
                'exact_file_ratio': round(counts['adopted_exact'] / denom, 4) if denom else None,
                'adapted_file_ratio': round(counts['adopted_adapted'] / denom, 4) if denom else None,
                'effective_file_ratio': round((counts['adopted_exact'] + counts['adopted_adapted']) / denom, 4) if denom else None,
                'files': file_rows,
            })

        # Reverse attribution: extra changes in final_files (within explicit scope) not produced by any candidate
        final_changed = sorted(f for f in (set(base_files) | set(final_files)) if base_files.get(f) != final_files.get(f))
        extra_found = sorted(set(final_changed) - all_cand_changed)
        modified_beyond_candidates = []
        for f in final_changed:
            if f in extra_found:
                continue
            fin_raw = final_files.get(f)
            if any(tree.get(f) == fin_raw for _, tree in cand_trees):
                continue
            best_actor, best_delta = None, None
            for actor, tree in cand_trees:
                c_raw = tree.get(f)
                if c_raw == base_files.get(f):
                    continue
                try:
                    c_lines = (c_raw.decode('utf-8') if c_raw else '').splitlines()
                    f_lines = (fin_raw.decode('utf-8') if fin_raw else '').splitlines()
                    diff = list(difflib.unified_diff(c_lines, f_lines, lineterm=''))
                    add = sum(1 for ln in diff if ln.startswith('+') and not ln.startswith('+++'))
                    rem = sum(1 for ln in diff if ln.startswith('-') and not ln.startswith('---'))
                    total = add + rem
                    if best_delta is None or total < best_delta[2]:
                        best_actor, best_delta = actor, (add, rem, total)
                except UnicodeDecodeError:
                    best_actor, best_delta = actor, (0, 0, -1)
            modified_beyond_candidates.append({
                'path': f,
                'closest_candidate': best_actor,
                'extra_added_lines': best_delta[0] if best_delta else 0,
                'extra_removed_lines': best_delta[1] if best_delta else 0,
            })

        # Optional explicit isolated test execution on final_path using exact final_manifest (includes newly added files!)
        effective_test = test_report
        if run_tests:
            effective_test = sandbox.run_isolated_tests(
                final_path,
                manifest=final_manifest,
                include_doctor=include_doctor,
                python_exe=python_exe,
                venv_dir=venv_dir,
            )

        # Separate structural diff status from verified test status
        reasons = []
        if any(c['apply'].get('apply_status') != 'clean' for c in cand_reports):
            reasons.append('candidate_apply_or_syntax_issue')
            diff_status = 'FAIL'
        elif extra_found:
            reasons.append('unattributed_extra_files')
            diff_status = 'NEEDS_REVIEW'
        else:
            diff_status = 'PASS'

        receipt_bound = False
        if effective_test is None:
            test_status = 'UNTESTED'
            reasons.append('untested')
        else:
            t_schema = effective_test.get('schema')
            t_fp = effective_test.get('env_fingerprint') or {}
            t_sha = t_fp.get('final_tree_sha256')
            t_total = int(effective_test.get('total_tests', 0) or 0)
            t_zero = bool(effective_test.get('zero_tests')) or t_total <= 0
            t_verdict = effective_test.get('verdict')
            receipt_bound = bool(t_sha and t_sha == final_digest)
            if t_schema not in (None, 'v3.test_report.v1'):
                reasons.append('invalid_test_receipt_schema')
                test_status = 'FAIL'
            elif not receipt_bound:
                reasons.append('test_receipt_tree_mismatch')
                test_status = 'FAIL'
            elif t_zero:
                reasons.append('zero_tests')
                test_status = 'FAIL'
            elif t_verdict == 'PASS':
                test_status = 'PASS'
            elif t_verdict == 'INCOMPLETE':
                reasons.append('test_verdict_incomplete')
                test_status = 'INCOMPLETE'
            else:
                reasons.append(f'test_verdict_{str(t_verdict or "unknown").lower()}')
                test_status = 'FAIL'

        if diff_status == 'FAIL' or test_status == 'FAIL':
            overall = 'FAIL'
        elif test_status == 'INCOMPLETE':
            overall = 'INCOMPLETE'
        elif diff_status == 'NEEDS_REVIEW':
            overall = 'NEEDS_REVIEW'
        elif test_status == 'UNTESTED':
            overall = 'DIFF_ONLY_PASS'
        else:
            overall = 'PASS'

        report = {
            'schema': 'v3.acceptance_report.v1',
            'overall_status': overall,
            'diff_status': diff_status,
            'test_status': test_status,
            'reasons': reasons,
            'baseline_tree_sha256': staged_base['baseline_tree_sha256'],
            'final_tree_sha256': final_digest,
            'inspected_manifest_count': len(final_manifest),
            'final_changed_files': final_changed,
            'final_patch_apply': final_apply,
            'candidates': cand_reports,
            'unattributed_changes': {
                'extra_files': extra_found,
                'modified_beyond_candidates': modified_beyond_candidates,
            },
            'test_receipt': (
                {
                    'verdict': effective_test.get('verdict'),
                    'total_tests': effective_test.get('total_tests', 0),
                    'zero_tests': effective_test.get('zero_tests', False),
                    'final_tree_sha256': (effective_test.get('env_fingerprint') or {}).get('final_tree_sha256'),
                    'tree_hash_matched': receipt_bound,
                }
                if effective_test is not None else None
            ),
        }

    if report_out:
        out_path = Path(report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report
