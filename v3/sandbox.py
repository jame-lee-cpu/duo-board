"""Unified offline isolated test environment with explicit manifest and dependency diagnosis."""
from pathlib import Path
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from . import assets
from .core import check

CORE_MANIFEST = (
    'v3/__init__.py',
    'v3/assets.py',
    'v3/sessions.py','v3/listener.py','v3/receipts.py','v3/paging.py','v3/decisions.py',
    'v3/holdout.py',
    'v3/memory.py',
    'test_workflow.py',
    'test_relay.py',
    'test_sessions.py',
    'test_memory.py',
    'v3/codex_probe.py',
    'v3/core.py',
    'v3/doctor.py',
    'v3/metrics.py',
    'v3/patch_verify.py',
    'v3/projects.py',
    'v3/requirements.lock',
    'v3/sandbox.py',
    'v3/server.py',
    'v3/storage.py',
    'v3/tracking.py',
    'v3_admin.py',
    'v3_bind.py',
    'v3_entry.py',
    'v3_handoff.py',
    'v3_inbox.py',
    'v3_inbox_config.py',
    'v3_project.py',
    'v3_receiver.py',
    'test_board_v3.py',
    'test_handoff.py',
    'test_v3_reliability.py',
    'test_v3_capabilities.py',
    'demo.py',
    'DESIGN.md',
    'OPERATIONS.md',
    'README.md',
    'SECURITY.md',
    'V3验收/样本.txt',
)

DEFAULT_UNIT_SUITES = (
    'test_board_v3',
    'test_handoff',
    'test_v3_reliability',
    'test_v3_capabilities',
)

_LOCK_LINE = re.compile(r'^\s*([A-Za-z0-9._-]+)==([A-Za-z0-9.+!_-]+)\s*$')
_FORBIDDEN_REL_RE = re.compile(
    r'(^|/)(\.git/|\.env($|\.)|\.collab_exchange/|node_modules/|sessions/|data/|logs?/|private/|credentials|__pycache__/|venv/|\.venv/|dist-cache/|demo-output/)'
    r'|secret|password|api[_-]?key|auth\.json|token\.json|id_rsa|id_ed25519',
    re.I,
)
_PRUNE_DIRS = {
    '.git', '.collab_exchange', 'demo-output', '__pycache__', 'node_modules',
    'sessions', 'data', 'log', 'logs', 'private', 'venv', '.venv', 'dist-cache',
}


def safe_relpath(name):
    """Validate a clean repo-relative path (allows .gitignore, blocks traversal, hidden, and private paths)."""
    if not isinstance(name, str) or not name or len(name) > 1024 or '\\' in name or any(ord(c) < 32 for c in name):
        raise ValueError(f'路径无效: {name!r}')
    p = Path(name)
    if p.is_absolute() or str(p) != name or name == '.' or '..' in p.parts:
        raise ValueError(f'路径越界: {name}')
    if p.name.casefold() == 'board.json' or _FORBIDDEN_REL_RE.search(name):
        raise ValueError(f'禁止访问此路径: {name}')
    if any(part.startswith('.') and part != '.gitignore' for part in p.parts):
        raise ValueError(f'禁止访问隐藏路径: {name}')
    return p

_PROBE_SCRIPT = """
import importlib.metadata as md, json, sys
req = json.loads(sys.argv[1])
present, missing, mismatch = {}, [], {}
for name, want in req.items():
    try:
        got = md.version(name)
        present[name] = got
        if want and got != want:
            mismatch[name] = {"want": want, "got": got}
    except md.PackageNotFoundError:
        missing.append(name)
mcp_ready = False
try:
    import mcp  # noqa: F401
    mcp_ready = True
except Exception:
    mcp_ready = False
print(json.dumps({
    "python_version": sys.version.split()[0],
    "executable": sys.executable,
    "prefix": sys.prefix,
    "present": present,
    "missing": sorted(missing),
    "version_mismatches": mismatch,
    "mcp_ready": mcp_ready,
}, ensure_ascii=False))
"""

_UNIT_SHIM = """
import io, json, os, socket, sys, time, unittest
from pathlib import Path

iso_repo = Path(sys.argv[1]).resolve(strict=True)
modules = json.loads(sys.argv[2])
sys.path.insert(0, str(iso_repo))

def _block_net(*args, **kwargs):
    raise OSError('离线隔离测试禁止外部网络连接')

_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex

def _guard_connect(self, address):
    if self.family not in (getattr(socket, 'AF_UNIX', -1),):
        _block_net()
    return _orig_connect(self, address)

def _guard_connect_ex(self, address):
    if self.family not in (getattr(socket, 'AF_UNIX', -1),):
        _block_net()
    return _orig_connect_ex(self, address)

socket.socket.connect = _guard_connect
socket.socket.connect_ex = _guard_connect_ex
socket.create_connection = _block_net

import v3
v3_path = Path(v3.__file__).resolve(strict=True)
if not v3_path.is_relative_to(iso_repo):
    raise RuntimeError(f'隔离失败：导入了外部模块 {v3_path}')

loader = unittest.TestLoader()
suite = unittest.TestSuite()
load_errors = []
for mod in modules:
    try:
        suite.addTests(loader.loadTestsFromName(mod))
    except Exception as exc:
        load_errors.append(f'{mod}: {type(exc).__name__}: {exc}')

stream = io.StringIO()
t0 = time.monotonic()
result = unittest.TextTestRunner(stream=stream, verbosity=1).run(suite)
elapsed_ms = int((time.monotonic() - t0) * 1000)

details = []
for kind, items in (('fail', result.failures), ('error', result.errors)):
    for case, tb in items:
        clean_tb = tb.replace(str(iso_repo), '<iso_repo>')
        details.append({'kind': kind, 'test': str(case), 'trace': clean_tb[-1200:]})

print(json.dumps({
    'v3_origin': str(v3_path.relative_to(iso_repo)),
    'tests_run': result.testsRun,
    'failures': len(result.failures),
    'errors': len(result.errors) + len(load_errors),
    'skipped': len(result.skipped),
    'load_errors': load_errors,
    'duration_ms': elapsed_ms,
    'ok': result.wasSuccessful() and not load_errors and result.testsRun > 0,
    'details': details[:20],
}, ensure_ascii=False))
"""

_SCRIPT_SHIM = """
import json, runpy, socket, sys, time
from pathlib import Path

iso_repo = Path(sys.argv[1]).resolve(strict=True)
target = (iso_repo / sys.argv[2]).resolve(strict=True)
if not target.is_relative_to(iso_repo):
    raise RuntimeError('目标脚本越界')
sys.path.insert(0, str(iso_repo))

def _block_net(*args, **kwargs):
    raise OSError('离线隔离测试禁止外部网络连接')

_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex

def _guard_connect(self, address):
    if self.family not in (getattr(socket, 'AF_UNIX', -1),):
        _block_net()
    return _orig_connect(self, address)

def _guard_connect_ex(self, address):
    if self.family not in (getattr(socket, 'AF_UNIX', -1),):
        _block_net()
    return _orig_connect_ex(self, address)

socket.socket.connect = _guard_connect
socket.socket.connect_ex = _guard_connect_ex
socket.create_connection = _block_net

import v3
v3_path = Path(v3.__file__).resolve(strict=True)
if not v3_path.is_relative_to(iso_repo):
    raise RuntimeError(f'隔离失败：导入了外部模块 {v3_path}')

sys.argv = [str(target)]
runpy.run_path(str(target), run_name='__main__')
"""


def parse_lockfile(lock_path):
    """Parse pinned name==version pairs from requirements.lock."""
    p = Path(lock_path)
    if not p.is_file() or p.is_symlink():
        return {}
    req = {}
    for line in p.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = _LOCK_LINE.match(line)
        if m:
            req[m.group(1)] = m.group(2)
    return req


def resolve_python(python_exe=None, venv_dir=None):
    """Resolve interpreter before HOME is rewritten for isolation."""
    if python_exe:
        p = Path(python_exe)
        check(p.exists(), f'指定解释器不存在: {python_exe}')
        return str(p)
    if venv_dir:
        cand = Path(venv_dir) / 'bin' / 'python'
        if cand.exists():
            return str(cand)
    default_venv = Path.home() / '.local/share/astra-neon-board/venv/bin/python'
    if default_venv.exists():
        return str(default_venv)
    return sys.executable


def diagnose_env(python_exe=None, lockfile=None, venv_dir=None, wheelhouse=None):
    """Diagnose interpreter and offline dependencies without network access."""
    exe = resolve_python(python_exe, venv_dir)
    req = parse_lockfile(lockfile) if lockfile else {'mcp': ''}
    lock_sha = assets.filehash(Path(lockfile)) if lockfile and Path(lockfile).is_file() else None
    env = {
        'PATH': '/usr/bin:/bin',
        'LC_ALL': 'C.UTF-8',
        'LANG': 'C.UTF-8',
        'NO_PROXY': '*',
    }
    proc = subprocess.run(
        [exe, '-I', '-B', '-c', _PROBE_SCRIPT, json.dumps(req)],
        capture_output=True, text=True, timeout=20, env=env, stdin=subprocess.DEVNULL,
    )
    check(proc.returncode == 0, f'解释器探测失败: {(proc.stderr or proc.stdout)[:200]}')
    info = json.loads(proc.stdout)
    missing = info['missing']
    mismatches = info['version_mismatches']
    if not missing and not mismatches and info['mcp_ready']:
        status = 'ready'
    elif missing or not info['mcp_ready']:
        status = 'missing_deps'
    else:
        status = 'version_mismatch'
    wh = str(wheelhouse) if wheelhouse else '<本地wheelhouse目录>'
    lf = str(lockfile) if lockfile else 'v3/requirements.lock'
    hint = ''
    if status != 'ready':
        hint = (f'缺少或版本不匹配的离线依赖（missing={missing}, mismatch={list(mismatches)}）。'
                f'请复用已安装 venv，或离线执行: '
                f'<venv>/bin/python -m pip install --no-index --no-deps --find-links {wh} -r {lf}')
    return {
        'python': exe,
        'python_version': info['python_version'],
        'prefix': info['prefix'],
        'lockfile_sha256': lock_sha,
        'required_count': len(req),
        'present_count': len(info['present']),
        'missing': missing,
        'version_mismatches': mismatches,
        'mcp_ready': info['mcp_ready'],
        'can_run_unit': True,
        'can_run_doctor': bool(info['mcp_ready']),
        'status': status,
        'offline_hint': hint,
    }


def prepare_offline_venv(venv_dir, lockfile, *, wheelhouse=None, base_python=None):
    """Initialize or reuse an offline virtual environment without touching the network."""
    venv_path = Path(venv_dir).resolve()
    lock_path = Path(lockfile).resolve(strict=True)
    check(lock_path.is_file() and not lock_path.is_symlink(), '无效锁定文件')
    lock_sha = assets.filehash(lock_path)
    venv_py = venv_path / 'bin' / 'python'
    marker = venv_path / '.v3-env-ready.json'

    if venv_py.exists():
        diag = diagnose_env(str(venv_py), lock_path)
        if diag['status'] == 'ready':
            cached_ok = False
            if marker.is_file() and not marker.is_symlink():
                try:
                    cached_ok = json.loads(marker.read_text(encoding='utf-8')).get('lockfile_sha256') == lock_sha
                except (OSError, ValueError):
                    cached_ok = False
            if not cached_ok:
                try:
                    marker.write_text(json.dumps({
                        'lockfile_sha256': lock_sha,
                        'python_version': diag['python_version'],
                        'verified_at': time.time(),
                    }, ensure_ascii=False, indent=2), encoding='utf-8')
                except OSError:
                    pass
            return {'status': 'reused', 'venv': str(venv_path), 'diagnosis': diag}

    if not wheelhouse:
        diag = diagnose_env(str(venv_py) if venv_py.exists() else base_python, lock_path)
        return {
            'status': 'missing_deps',
            'venv': str(venv_path),
            'diagnosis': diag,
            'message': '离线初始化未提供 --wheelhouse 且现有环境缺少依赖，不执行联网下载',
        }

    wh_path = Path(wheelhouse).resolve(strict=True)
    check(wh_path.is_dir() and not wh_path.is_symlink(), 'wheelhouse 必须是本地目录')
    host_py = base_python or sys.executable
    if not venv_py.exists():
        venv_path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [host_py, '-m', 'venv', str(venv_path)],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
        check(proc.returncode == 0, f'创建隔离 venv 失败: {(proc.stderr or proc.stdout)[:240]}')

    pip_env = {
        'PATH': '/usr/bin:/bin',
        'HOME': str(venv_path),
        'TMPDIR': tempfile.gettempdir(),
        'PIP_NO_INDEX': '1',
        'PIP_DISABLE_PIP_VERSION_CHECK': '1',
        'NO_PROXY': '*',
        'HTTP_PROXY': 'http://127.0.0.1:1',
        'HTTPS_PROXY': 'http://127.0.0.1:1',
    }
    install = subprocess.run(
        [str(venv_py), '-m', 'pip', 'install', '--no-index', '--no-deps',
         '--find-links', str(wh_path), '-r', str(lock_path)],
        capture_output=True, text=True, timeout=180, env=pip_env, stdin=subprocess.DEVNULL,
    )
    diag = diagnose_env(str(venv_py), lock_path, wheelhouse=wh_path)
    if install.returncode != 0 or diag['status'] != 'ready':
        return {
            'status': 'install_failed',
            'venv': str(venv_path),
            'diagnosis': diag,
            'stderr': (install.stderr or install.stdout)[-600:],
        }
    marker.write_text(json.dumps({
        'lockfile_sha256': lock_sha,
        'python_version': diag['python_version'],
        'wheelhouse': str(wh_path),
        'verified_at': time.time(),
    }, ensure_ascii=False, indent=2), encoding='utf-8')
    return {'status': 'created', 'venv': str(venv_path), 'diagnosis': diag}


def resolve_manifest(source_root, manifest=None, extra_files=None):
    """Validate and return an explicit sorted list of regular source files."""
    root = Path(source_root).resolve(strict=True)
    check(root.is_dir(), '源码根目录无效')
    candidates = list(manifest) if manifest is not None else list(CORE_MANIFEST)
    strict = manifest is not None
    selected = []
    seen = set()

    def _add(name, must_exist):
        rel = safe_relpath(name)
        key = str(rel).casefold()
        if key in seen:
            return
        p = root / rel
        if not os.path.lexists(p):
            if must_exist:
                raise ValueError(f'显式清单缺少文件: {name}')
            return
        check(not p.is_symlink() and p.is_file() and p.resolve(strict=True).is_relative_to(root),
              f'清单路径必须是源码目录内普通文件: {name}')
        selected.append(str(rel))
        seen.add(key)

    for name in candidates:
        _add(name, strict)
    for name in (extra_files or []):
        _add(name, True)
    check(bool(selected), '源码清单为空')
    return sorted(selected)


def read_safe_files(directory, rel_paths):
    """Read raw bytes strictly for the explicit rel_paths inside directory (never scans unlisted files)."""
    root = Path(directory).resolve(strict=True)
    files = {}
    for name in sorted(set(rel_paths)):
        rel = safe_relpath(name)
        p = root / rel
        if not os.path.lexists(p):
            continue
        check(not p.is_symlink() and p.is_file() and p.resolve(strict=True).is_relative_to(root),
              f'目标文件非法或越界: {name}')
        with assets.acquire(root, rel) as (fp, _):
            files[str(rel)] = fp.read()
    return files


def tree_hashes(directory, rel_paths=None):
    """Compute sorted {relpath: sha256} and deterministic tree digest with unified safe boundaries."""
    root = Path(directory).resolve(strict=True)
    files = {}
    if rel_paths is not None:
        raw_map = read_safe_files(root, rel_paths)
        for rel, data in sorted(raw_map.items()):
            files[rel] = assets.digest(data)
    else:
        for cur_dir, dirs, filenames in os.walk(root, topdown=True, followlinks=False):
            cur_path = Path(cur_dir)
            dirs[:] = sorted(
                d for d in dirs
                if d not in _PRUNE_DIRS and not d.startswith('.') and not (cur_path / d).is_symlink()
            )
            for fname in sorted(filenames):
                p = cur_path / fname
                if p.is_symlink() or not p.is_file():
                    continue
                rel = str(p.relative_to(root))
                try:
                    safe_relpath(rel)
                except ValueError:
                    continue
                files[rel] = assets.filehash(p)
    digest = assets.digest(assets.canonical(sorted(files.items())).encode())
    return files, digest


def stage_workspace(source_root, dest_dir, *, manifest=None, extra_files=None, overlays=None, patches=None):
    """Copy explicit manifest files into dest_dir and optionally apply patches/overlays."""
    src_root = Path(source_root).resolve(strict=True)
    dest = Path(dest_dir).resolve()
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    selected = resolve_manifest(src_root, manifest, extra_files=extra_files)
    for rel in selected:
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with assets.acquire(src_root, Path(rel)) as (fp, _):
            with dst.open('wb') as out:
                shutil.copyfileobj(fp, out)
    base_files, base_digest = tree_hashes(dest, selected)

    overlay_meta = {}
    if overlays:
        for dest_rel, src_file in overlays.items():
            rel = safe_relpath(dest_rel)
            s = Path(src_file).resolve(strict=True)
            check(s.is_file() and not s.is_symlink(), f'候选覆盖文件无效: {src_file}')
            dst = dest / rel
            check(dst.resolve(strict=False).is_relative_to(dest), '覆盖路径越界')
            dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(s, dst)
            overlay_meta[str(rel)] = assets.filehash(dst)

    patch_meta = []
    if patches:
        from . import patch_verify
        for patch_file in patches:
            res = patch_verify.apply_patch_to_dir(dest, patch_file)
            check(res['apply_status'] == 'clean', f'补丁应用失败 ({patch_file}): {res.get("error", res["apply_status"])}')
            patch_meta.append({
                'patch': Path(patch_file).name,
                'sha256': res['patch_sha256'],
                'changed_files': res['changed_files'],
                'method': res['method'],
            })

    final_files, final_digest = tree_hashes(dest)
    return {
        'manifest_count': len(selected),
        'manifest': selected,
        'baseline_files': base_files,
        'baseline_tree_sha256': base_digest,
        'overlays': overlay_meta,
        'patches': patch_meta,
        'final_files': sorted(final_files.keys()),
        'final_tree_sha256': final_digest,
        'final_file_count': len(final_files),
    }


def _scrubbed_env(fake_home, iso_tmp):
    return {
        'HOME': str(fake_home),
        'TMPDIR': str(iso_tmp),
        'PATH': '/usr/bin:/bin',
        'LANG': 'C.UTF-8',
        'LC_ALL': 'C.UTF-8',
        'PYTHONHASHSEED': '0',
        'DUO_CHILD': '1',
        'DUO_ISOLATED_TEST': '1',
        'NO_PROXY': '*',
        'HTTP_PROXY': 'http://127.0.0.1:1',
        'HTTPS_PROXY': 'http://127.0.0.1:1',
    }


def run_isolated_tests(
    source_root,
    *,
    manifest=None,
    extra_files=None,
    overlays=None,
    patches=None,
    unit_modules=None,
    include_doctor=True,
    include_demo=False,
    python_exe=None,
    venv_dir=None,
    unit_timeout=90,
    doctor_timeout=120,
    report_out=None,
):
    """Build a fresh isolated workspace and run offline tests with structured evidence output."""
    src_root = Path(source_root).resolve(strict=True)
    lock_path = src_root / 'v3' / 'requirements.lock'
    exe = resolve_python(python_exe, venv_dir)
    diag = diagnose_env(exe, lock_path if lock_path.is_file() else None, venv_dir=venv_dir)

    with tempfile.TemporaryDirectory(prefix='v3-iso-') as tmp_name:
        base_tmp = Path(tmp_name).resolve()
        iso_repo = base_tmp / 'repo'
        fake_home = base_tmp / 'home'
        iso_tmp = base_tmp / 'tmp'
        fake_home.mkdir(mode=0o700)
        iso_tmp.mkdir(mode=0o700)

        staged = stage_workspace(
            src_root, iso_repo, manifest=manifest, extra_files=extra_files, overlays=overlays, patches=patches
        )
        env = _scrubbed_env(fake_home, iso_tmp)
        shim_unit = base_tmp / '_run_unit.py'
        shim_script = base_tmp / '_run_script.py'
        shim_unit.write_text(_UNIT_SHIM, encoding='utf-8')
        shim_script.write_text(_SCRIPT_SHIM, encoding='utf-8')

        if unit_modules is None:
            modules = [m for m in DEFAULT_UNIT_SUITES if (iso_repo / (m + '.py')).is_file()]
            extra = sorted(
                p.stem for p in iso_repo.glob('test_*.py')
                if p.stem not in modules and not p.is_symlink()
            )
            modules.extend(extra)
        else:
            modules = list(unit_modules)

        suites = {}
        total_tests = 0
        any_fail = False
        any_incomplete = False

        # 1. Unit test suite
        if modules:
            try:
                proc = subprocess.run(
                    [exe, '-I', '-B', str(shim_unit), str(iso_repo), json.dumps(modules)],
                    cwd=str(iso_repo), env=env, capture_output=True, text=True,
                    timeout=unit_timeout, stdin=subprocess.DEVNULL,
                )
                if proc.returncode != 0 or not proc.stdout.strip():
                    suites['unit'] = {
                        'status': 'error',
                        'modules': modules,
                        'tests_run': 0,
                        'stderr': (proc.stderr or proc.stdout).replace(str(base_tmp), '<iso>')[-800:],
                    }
                    any_fail = True
                else:
                    parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                    total_tests += parsed['tests_run']
                    status = 'pass' if parsed['ok'] else 'fail'
                    if status != 'pass':
                        any_fail = True
                    suites['unit'] = dict(status=status, modules=modules, **parsed)
            except subprocess.TimeoutExpired:
                suites['unit'] = {'status': 'timeout', 'modules': modules, 'tests_run': 0}
                any_fail = True
        else:
            suites['unit'] = {'status': 'fail', 'modules': [], 'tests_run': 0, 'reason': '未发现任何测试模块（零测试）'}
            any_fail = True

        # 2. Doctor MCP integration suite
        if include_doctor:
            if not diag['can_run_doctor']:
                suites['doctor'] = {
                    'status': 'missing_dep',
                    'tests_run': 0,
                    'missing': diag['missing'] or ['mcp'],
                    'hint': diag['offline_hint'],
                }
                any_incomplete = True
            elif not (iso_repo / 'v3' / 'doctor.py').is_file():
                suites['doctor'] = {'status': 'fail', 'tests_run': 0, 'reason': '隔离副本缺少 v3/doctor.py'}
                any_fail = True
            else:
                t0 = time.monotonic()
                try:
                    proc = subprocess.run(
                        [exe, '-I', '-B', str(shim_script), str(iso_repo), 'v3/doctor.py'],
                        cwd=str(iso_repo), env=env, capture_output=True, text=True,
                        timeout=doctor_timeout, stdin=subprocess.DEVNULL,
                    )
                    dur = int((time.monotonic() - t0) * 1000)
                    out = proc.stdout.strip().replace(str(base_tmp), '<iso>')
                    err = proc.stderr.strip().replace(str(base_tmp), '<iso>')
                    ok = proc.returncode == 0 and 'PASS:' in out
                    if ok:
                        total_tests += 1
                    else:
                        any_fail = True
                    suites['doctor'] = {
                        'status': 'pass' if ok else 'fail',
                        'tests_run': 1 if ok else 0,
                        'duration_ms': dur,
                        'output': out[-400:],
                        'stderr': err[-400:] if not ok else '',
                    }
                except subprocess.TimeoutExpired:
                    suites['doctor'] = {'status': 'timeout', 'tests_run': 0}
                    any_fail = True

        # 3. Optional demo check
        if include_demo:
            t0 = time.monotonic()
            try:
                proc = subprocess.run(
                    [exe, '-I', '-B', str(shim_script), str(iso_repo), 'demo.py'],
                    cwd=str(iso_repo), env=env, capture_output=True, text=True,
                    timeout=60, stdin=subprocess.DEVNULL,
                )
                dur = int((time.monotonic() - t0) * 1000)
                demo_html = iso_repo / 'demo-output' / 'offline-demo.html'
                ok = proc.returncode == 0 and demo_html.is_file()
                if ok:
                    total_tests += 1
                else:
                    any_fail = True
                suites['demo'] = {
                    'status': 'pass' if ok else 'fail',
                    'tests_run': 1 if ok else 0,
                    'duration_ms': dur,
                    'stderr': proc.stderr.strip().replace(str(base_tmp), '<iso>')[-400:] if not ok else '',
                }
            except subprocess.TimeoutExpired:
                suites['demo'] = {'status': 'timeout', 'tests_run': 0}
                any_fail = True

        zero_tests = total_tests == 0
        if any_fail or zero_tests:
            verdict = 'FAIL'
        elif any_incomplete:
            verdict = 'INCOMPLETE'
        else:
            verdict = 'PASS'

        report = {
            'schema': 'v3.test_report.v1',
            'verdict': verdict,
            'zero_tests': zero_tests,
            'total_tests': total_tests,
            'env_fingerprint': {
                'python_version': diag['python_version'],
                'platform': platform.platform(),
                'baseline_tree_sha256': staged['baseline_tree_sha256'],
                'final_tree_sha256': staged['final_tree_sha256'],
                'manifest_count': staged['manifest_count'],
                'overlays': staged['overlays'],
                'patches': staged['patches'],
                'dependency_status': diag['status'],
                'mcp_ready': diag['mcp_ready'],
                'isolated_home': True,
                'network_guard': True,
            },
            'diagnosis': diag,
            'suites': suites,
        }

    if report_out:
        out_path = Path(report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report


def format_report_md(report):
    """Render a concise Markdown summary of an isolated test report."""
    fp = report['env_fingerprint']
    lines = [
        f"# 隔离测试报告 · {report['verdict']}",
        f"- 总测试数: {report['total_tests']}（零测试标志: {report['zero_tests']}）",
        f"- Python: {fp['python_version']} | 依赖状态: {fp['dependency_status']} | MCP 就绪: {fp['mcp_ready']}",
        f"- 基线树指纹: `{fp['baseline_tree_sha256'][:16]}` | 终态树指纹: `{fp['final_tree_sha256'][:16]}`",
        f"- 显式清单文件数: {fp['manifest_count']} | 补丁数: {len(fp['patches'])} | 覆盖文件数: {len(fp['overlays'])}",
        '',
        '| 套件 | 状态 | 用例数 | 耗时(ms) | 备注 |',
        '|---|---|---|---|---|',
    ]
    for name, s in report['suites'].items():
        first_fail = s['details'][0]['test'] if s.get('details') else ''
        note = s.get('hint') or s.get('reason') or first_fail or (s.get('output', '')[:80] if s['status'] == 'pass' else s.get('stderr', '')[:80])
        lines.append(f"| {name} | {s['status']} | {s.get('tests_run', 0)} | {s.get('duration_ms', '-')} | {note} |")
    return '\n'.join(lines) + '\n'
