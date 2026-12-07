"""Auto-update checker and safe local hot-updater for Feiyu T3 Bridge.

Checks GitHub Releases (primary) with fallback to the repository's
`bridge/version.json` manifest, persists local check/snooze/skip state in
`update-state.json`, and performs backup-first source-only hot updates that
strictly preserve user configuration, DPAPI credentials, databases, and queues.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import zipfile

ROOT = Path(__file__).resolve().parent

DEFAULT_REPO = 'mykakaru/feiyu-t3-bridge'
DEFAULT_INTERVAL_DAYS = 3
ALLOWED_INTERVAL_DAYS = (0, 1, 3, 7)
DEFAULT_REMIND_HOURS = 24
RETRY_ON_ERROR_SECONDS = 6 * 3600
PROMPT_COOLDOWN_SECONDS = 12 * 3600
MAX_ZIP_BYTES = 50 * 1024 * 1024

VERSION_FILE = 'version.json'
STATE_FILE = 'update-state.json'
STAGED_TRAY_EXE = 'WecomBridge.staged.exe'

REPO_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
VERSION_RE = re.compile(r'^[vV]?(\d+(?:\.\d+){0,3})(?:[-+._]?([0-9A-Za-z.-]+))?$')

ALLOWED_SOURCE_EXTS = {'.py', '.cjs', '.js', '.mjs', '.cs', '.ps1', '.vbs', '.md', '.txt'}
ALLOWED_EXACT_JSON = {'version.json', 'updates.json'}

PROTECTED_FILENAMES = {
    'post-update-notice.json',
    'desktop-title-reference.local.json',
    't3-bridge-config.json',
    'identity_mapping.json',
    'routing_settings.json',
    'command-routing.json',
    'task-navigation-settings.json',
    'bridge-models.json',
    'panel-runtime.json',
    'package.json',
    'package-lock.json',
    'status.json',
    'update-state.json',
    'tray_ui_state.json',
    'owner-chat-feedback.json',
    'owner-review-notifications.json',
    'outbox-diagnostics.json',
    'workspace-versions.json',
    'gemini-web-quota-cache.json',
    '.env',
    '.sync-redact.local.json',
}

PROTECTED_SUFFIXES = (
    '-status.json',
    '-state.json',
    '-history.json',
    '-history.jsonl',
    '.dpapi',
    '.sqlite3',
    '.sqlite3-shm',
    '.sqlite3-wal',
    '.db',
    '.db-shm',
    '.db-wal',
    '.log',
    '.tmp',
    '.signal',
    '.request',
    '.stop',
    '.exe',
    '.dll',
    '.pdb',
)

PROTECTED_PREFIXES = ('deployment-',)

PROTECTED_DIRS = {
    'sent-cards', 'card-events', 'feiyu-private-outbox', 'feiyu-private-results', 'case-streams',
    'desktop-delivery-queue',
    'backups',
    'business-evidence',
    'business-results',
    'group-reply-receipts',
    'media',
    'media-sealed',
    'media-state',
    'node_modules',
    'outbox-approved',
    'outbox-receipts',
    'outgoing-media',
    'private-bot-outbox',
    'private-bot-results',
    'queue',
    'quota-browser-profile',
    'watchdog-incidents',
    '__pycache__',
    '.git',
}


def _now(now_epoch: float | None = None) -> datetime:
    if now_epoch is not None:
        return datetime.fromtimestamp(float(now_epoch), tz=timezone.utc)
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _atomic_write_json(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.stem + '-', suffix='.tmp')
    temp = Path(name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def normalize_version(raw: str | None) -> str:
    text = str(raw or '').strip()
    if text.startswith(('v', 'V')) and len(text) > 1 and text[1].isdigit():
        text = text[1:]
    return text


def parse_version(raw: str | None) -> tuple[tuple[int, ...], int, str]:
    cleaned = normalize_version(raw)
    m = VERSION_RE.fullmatch(cleaned)
    if not m:
        return ((0, 0, 0), 0, cleaned.lower())
    nums = tuple(int(part) for part in m.group(1).split('.'))
    pre = (m.group(2) or '').strip().lower()
    # Stable release ranks higher than pre-release of the same numeric tuple.
    stability = 0 if pre else 1
    return (nums, stability, pre)


def compare_versions(a: str | None, b: str | None) -> int:
    na, sa, pa = parse_version(a)
    nb, sb, pb = parse_version(b)
    width = max(len(na), len(nb), 3)
    na = na + (0,) * (width - len(na))
    nb = nb + (0,) * (width - len(nb))
    if na != nb:
        return 1 if na > nb else -1
    if sa != sb:
        return 1 if sa > sb else -1
    if pa != pb:
        return 1 if pa > pb else -1
    return 0


def is_newer_version(remote: str | None, current: str | None) -> bool:
    if not normalize_version(remote):
        return False
    return compare_versions(remote, current) > 0


def validate_repo(repo: str | None) -> str:
    value = str(repo or '').strip()
    if REPO_RE.fullmatch(value):
        return value
    return DEFAULT_REPO


def read_local_version(root: Path = ROOT) -> dict:
    data = _read_json(Path(root) / VERSION_FILE)
    ver = normalize_version(data.get('version') or data.get('tag')) or '0.0.0'
    tag = str(data.get('tag') or (f'v{ver}' if ver != '0.0.0' else '')).strip()
    repo = validate_repo(data.get('repo') or DEFAULT_REPO)
    notes = str(data.get('notes') or '').strip()
    if not notes and isinstance(data.get('highlights'), list):
        notes = '\n'.join(f'- {item}' for item in data['highlights'] if str(item).strip())
    return {
        'version': ver,
        'tag': tag,
        'released_at': str(data.get('released_at') or '').strip(),
        'repo': repo,
        'title': str(data.get('title') or '').strip(),
        'notes': notes,
    }


def read_update_config(root: Path = ROOT) -> dict:
    root = Path(root)
    local = read_local_version(root)
    cfg = _read_json(root / 't3-bridge-config.json')
    raw_days = cfg.get('update_check_interval_days', DEFAULT_INTERVAL_DAYS)
    try:
        interval_days = int(raw_days)
    except (TypeError, ValueError):
        interval_days = DEFAULT_INTERVAL_DAYS
    if interval_days not in ALLOWED_INTERVAL_DAYS:
        interval_days = DEFAULT_INTERVAL_DAYS if interval_days > 0 else 0
    enabled = bool(cfg.get('update_check_enabled', interval_days > 0)) and interval_days > 0
    if not enabled:
        interval_days = 0
    repo = validate_repo(cfg.get('update_repo') or local['repo'] or DEFAULT_REPO)
    return {
        'enabled': enabled,
        'interval_days': interval_days,
        'repo': repo,
    }


def save_update_config(
    root: Path = ROOT,
    interval_days: int = DEFAULT_INTERVAL_DAYS,
    *,
    enabled: bool | None = None,
    repo: str | None = None,
    clear_skipped: bool = False,
) -> dict:
    root = Path(root)
    days = int(interval_days)
    if days not in ALLOWED_INTERVAL_DAYS:
        raise ValueError(f'unsupported update_check_interval_days: {days}')
    effective_enabled = (days > 0) if enabled is None else (bool(enabled) and days > 0)
    effective_days = days if effective_enabled else 0
    from settings import write_update_preferences

    write_update_preferences(
        root,
        enabled=effective_enabled,
        interval_days=effective_days,
        repo=validate_repo(repo) if repo else None,
    )
    if clear_skipped:
        st = read_state(root)
        st['skipped_version'] = ''
        st['remind_after_at'] = ''
        write_state(root, st)
    return get_update_snapshot(root)


def read_state(root: Path = ROOT) -> dict:
    return _read_json(Path(root) / STATE_FILE)


def write_state(root: Path = ROOT, state: dict | None = None) -> dict:
    payload = dict(state or {})
    _atomic_write_json(Path(root) / STATE_FILE, payload)
    return payload


def _default_http_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    req = Request(url, headers=headers, method='GET')
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, 'status', 200)), resp.read()
    except HTTPError as exc:
        body = b''
        try:
            body = exc.read()
        except Exception:
            pass
        return int(exc.code), body


def _github_headers(current_version: str) -> dict[str, str]:
    headers = {
        'User-Agent': f'FeiyuT3Bridge/{current_version or "0.0.0"}',
        'Accept': 'application/vnd.github+json',
    }
    token = os.environ.get('FEIYU_GITHUB_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if token and token.strip():
        headers['Authorization'] = f'Bearer {token.strip()}'
    return headers


def _format_notes_from_manifest(manifest: dict) -> str:
    notes = str(manifest.get('notes') or manifest.get('body') or '').strip()
    if notes:
        return notes
    highlights = manifest.get('highlights')
    if isinstance(highlights, list) and highlights:
        return '\n'.join(f'- {str(item).strip()}' for item in highlights if str(item).strip())
    return '暂无详细更新公告，可点击“查看发布页”浏览提交记录。'


def fetch_remote_release(
    repo: str,
    current_version: str = '0.0.0',
    *,
    timeout: float = 12.0,
    http_get=None,
) -> dict:
    repo = validate_repo(repo)
    getter = http_get or _default_http_get
    headers = _github_headers(current_version)
    errors: list[str] = []

    # 1. Primary source: GitHub Releases API (latest published non-prerelease)
    release_url = f'https://api.github.com/repos/{repo}/releases/latest'
    try:
        status, raw = getter(release_url, headers, timeout)
        if status == 200:
            data = json.loads(raw.decode('utf-8-sig'))
            if isinstance(data, dict) and not data.get('draft'):
                tag = str(data.get('tag_name') or '').strip()
                ver = normalize_version(tag or data.get('name'))
                if ver:
                    body = str(data.get('body') or '').strip() or '暂无更新公告，可点击“查看发布页”查看详情。'
                    published = str(data.get('published_at') or data.get('created_at') or '').strip()
                    html_url = str(data.get('html_url') or f'https://github.com/{repo}/releases/tag/{tag}').strip()
                    zipball_url = str(
                        data.get('zipball_url') or f'https://api.github.com/repos/{repo}/zipball/{tag}'
                    ).strip()
                    return {
                        'source': 'github_release',
                        'version': ver,
                        'tag': tag or f'v{ver}',
                        'title': str(data.get('name') or tag or f'v{ver}').strip(),
                        'notes': body,
                        'published_at': published,
                        'html_url': html_url,
                        'zipball_url': zipball_url,
                    }
        else:
            errors.append(f'GitHub Releases HTTP {status}')
    except (URLError, OSError, ValueError, TimeoutError) as exc:
        errors.append(f'GitHub Releases: {type(exc).__name__}')

    # 2. Fallback source: repo main branch bridge/version.json manifest
    raw_url = f'https://raw.githubusercontent.com/{repo}/main/bridge/{VERSION_FILE}'
    try:
        status, raw = getter(raw_url, {'User-Agent': headers['User-Agent']}, timeout)
        if status == 200:
            manifest = json.loads(raw.decode('utf-8-sig'))
            if isinstance(manifest, dict):
                ver = normalize_version(manifest.get('version') or manifest.get('tag'))
                if ver:
                    tag = str(manifest.get('tag') or f'v{ver}').strip()
                    return {
                        'source': 'repo_manifest',
                        'version': ver,
                        'tag': tag,
                        'title': str(manifest.get('title') or f'{tag} 更新').strip(),
                        'notes': _format_notes_from_manifest(manifest),
                        'published_at': str(manifest.get('released_at') or '').strip(),
                        'html_url': str(manifest.get('html_url') or f'https://github.com/{repo}/releases').strip(),
                        'zipball_url': str(
                            manifest.get('zipball_url') or f'https://github.com/{repo}/archive/refs/heads/main.zip'
                        ).strip(),
                    }
        else:
            errors.append(f'version.json HTTP {status}')
    except (URLError, OSError, ValueError, TimeoutError) as exc:
        errors.append(f'version.json: {type(exc).__name__}')

    raise RuntimeError('无法连接 GitHub 获取更新信息（' + '；'.join(errors) + '）')


def _format_local_time_short(iso_str: str | None) -> str:
    dt = _parse_iso(iso_str)
    if dt is None:
        return ''
    return dt.astimezone().strftime('%m-%d %H:%M')


def _should_prompt(
    *,
    current_version: str,
    latest_version: str,
    skipped_version: str,
    remind_after_at: str,
    last_prompted_version: str,
    last_prompted_at: str,
    force: bool,
    now: datetime,
) -> bool:
    if not is_newer_version(latest_version, current_version):
        return False
    if force:
        return True
    if skipped_version and compare_versions(skipped_version, latest_version) == 0:
        return False
    remind_dt = _parse_iso(remind_after_at)
    if remind_dt is not None and now < remind_dt:
        return False
    prompted_dt = _parse_iso(last_prompted_at)
    if (
        prompted_dt is not None
        and last_prompted_version
        and compare_versions(last_prompted_version, latest_version) == 0
        and (now - prompted_dt).total_seconds() < PROMPT_COOLDOWN_SECONDS
    ):
        return False
    return True


def _build_snapshot(root: Path, state: dict, *, now: datetime, force: bool = False) -> dict:
    local = read_local_version(root)
    cfg = read_update_config(root)
    current_ver = local['version']
    latest_ver = normalize_version(state.get('latest_version')) or current_ver
    update_available = is_newer_version(latest_ver, current_ver)
    skipped = normalize_version(state.get('skipped_version'))
    remind_after = str(state.get('remind_after_at') or '')
    should_prompt = _should_prompt(
        current_version=current_ver,
        latest_version=latest_ver,
        skipped_version=skipped,
        remind_after_at=remind_after,
        last_prompted_version=normalize_version(state.get('last_prompted_version')),
        last_prompted_at=str(state.get('last_prompted_at') or ''),
        force=force,
        now=now,
    )

    last_checked_at = str(state.get('last_checked_at') or '')
    last_check_ok = bool(state.get('last_check_ok'))
    last_error = str(state.get('last_check_error') or '')
    checked_short = _format_local_time_short(last_checked_at)

    if update_available:
        if skipped and compare_versions(skipped, latest_ver) == 0:
            status_text = f'发现新版本 v{latest_ver}（已跳过此版本）'
        else:
            status_text = f'发现新版本 v{latest_ver}！点击“立即检查更新”可查看公告并升级'
    elif not last_checked_at:
        status_text = '尚未在线检查更新'
    elif last_check_ok:
        status_text = f'当前已是最新版本 v{current_ver}（上次检查 {checked_short}）'
    else:
        status_text = f'上次检查失败（{checked_short}）：{last_error}'

    return {
        'current_version': current_ver,
        'current_tag': local['tag'] or f'v{current_ver}',
        'current_released_at': local['released_at'],
        'repo': cfg['repo'],
        'enabled': cfg['enabled'],
        'interval_days': cfg['interval_days'],
        'last_checked_at': last_checked_at,
        'last_check_ok': last_check_ok,
        'last_check_error': last_error,
        'last_source': str(state.get('last_source') or ''),
        'latest_version': latest_ver,
        'latest_tag': str(state.get('latest_tag') or f'v{latest_ver}'),
        'latest_title': str(state.get('latest_title') or local['title'] or f'v{latest_ver}'),
        'latest_notes': str(state.get('latest_notes') or local['notes']),
        'latest_published_at': str(state.get('latest_published_at') or local['released_at']),
        'latest_html_url': str(state.get('latest_html_url') or f'https://github.com/{cfg["repo"]}/releases'),
        'latest_zipball_url': str(state.get('latest_zipball_url') or ''),
        'update_available': update_available,
        'skipped_version': skipped,
        'remind_after_at': remind_after,
        'should_prompt': should_prompt,
        'last_updated_at': str(state.get('last_updated_at') or ''),
        'last_updated_from': str(state.get('last_updated_from') or ''),
        'last_updated_to': str(state.get('last_updated_to') or ''),
        'last_backup_dir': str(state.get('last_backup_dir') or ''),
        'status_text': status_text,
    }


def get_update_snapshot(root: Path = ROOT, *, now_epoch: float | None = None) -> dict:
    root = Path(root)
    return _build_snapshot(root, read_state(root), now=_now(now_epoch), force=False)


def is_check_due(root: Path = ROOT, *, now_epoch: float | None = None) -> bool:
    root = Path(root)
    cfg = read_update_config(root)
    if not cfg['enabled'] or cfg['interval_days'] <= 0:
        return False
    state = read_state(root)
    last_dt = _parse_iso(state.get('last_checked_at'))
    if last_dt is None:
        return True
    now = _now(now_epoch)
    elapsed = (now - last_dt).total_seconds()
    if elapsed < 0:
        return False
    if not state.get('last_check_ok', False):
        return elapsed >= RETRY_ON_ERROR_SECONDS
    return elapsed >= (cfg['interval_days'] * 86400 - 60)


def check_for_updates(
    root: Path = ROOT,
    *,
    force: bool = False,
    http_get=None,
    now_epoch: float | None = None,
    mark_prompted: bool = True,
) -> dict:
    root = Path(root)
    now = _now(now_epoch)
    cfg = read_update_config(root)
    local = read_local_version(root)
    state = read_state(root)

    checked_online = False
    due = force or is_check_due(root, now_epoch=now.timestamp())
    if due:
        checked_online = True
        state['last_checked_at'] = _iso(now)
        try:
            remote = fetch_remote_release(cfg['repo'], local['version'], http_get=http_get)
            state.update(
                {
                    'last_check_ok': True,
                    'last_check_error': '',
                    'last_source': remote['source'],
                    'latest_version': remote['version'],
                    'latest_tag': remote['tag'],
                    'latest_title': remote['title'],
                    'latest_notes': remote['notes'],
                    'latest_published_at': remote['published_at'],
                    'latest_html_url': remote['html_url'],
                    'latest_zipball_url': remote['zipball_url'],
                }
            )
            # If user previously skipped an older version, a newer release resets the skip.
            if state.get('skipped_version') and compare_versions(remote['version'], state['skipped_version']) > 0:
                state['skipped_version'] = ''
        except Exception as exc:
            state['last_check_ok'] = False
            state['last_check_error'] = str(exc)[:220]
        write_state(root, state)

    snap = _build_snapshot(root, state, now=now, force=force)
    if mark_prompted and snap['should_prompt'] and not force:
        state['last_prompted_version'] = snap['latest_version']
        state['last_prompted_at'] = _iso(now)
        write_state(root, state)
    snap['checked_online'] = checked_online
    return snap


def skip_version(root: Path = ROOT, version: str | None = None) -> dict:
    root = Path(root)
    state = read_state(root)
    target = normalize_version(version or state.get('latest_version'))
    if not target:
        raise ValueError('version required')
    state['skipped_version'] = target
    state['remind_after_at'] = ''
    write_state(root, state)
    return get_update_snapshot(root)


def remind_later(root: Path = ROOT, *, hours: float = DEFAULT_REMIND_HOURS, now_epoch: float | None = None) -> dict:
    root = Path(root)
    now = _now(now_epoch)
    state = read_state(root)
    state['remind_after_at'] = _iso(now + timedelta(hours=max(1.0, float(hours))))
    write_state(root, state)
    return get_update_snapshot(root)


def is_allowed_update_url(url: str | None, repo: str = DEFAULT_REPO) -> bool:
    if not url or not isinstance(url, str):
        return False
    repo = validate_repo(repo).lower()
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != 'https':
        return False
    host = (parsed.hostname or '').lower()
    path = (parsed.path or '').lower()
    if host == 'api.github.com':
        return path.startswith(f'/repos/{repo}/zipball')
    if host in ('github.com', 'codeload.github.com'):
        return path.startswith(f'/{repo}/')
    return False


def is_safe_source_relpath(rel_posix: str) -> bool:
    rel = str(rel_posix or '').replace('\\', '/').strip('/')
    if not rel or rel.startswith('/') or ':' in rel:
        return False
    parts = rel.split('/')
    if any(p in ('', '.', '..') for p in parts):
        return False
    if any(p.lower() in PROTECTED_DIRS for p in parts[:-1]):
        return False
    name = parts[-1]
    low = name.lower()
    if low in PROTECTED_FILENAMES:
        return False
    if any(low.startswith(pref) for pref in PROTECTED_PREFIXES):
        return False
    if any(low.endswith(suf) for suf in PROTECTED_SUFFIXES):
        return False
    if low in ALLOWED_EXACT_JSON:
        return True
    ext = Path(name).suffix.lower()
    return ext in ALLOWED_SOURCE_EXTS


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _default_http_download(url: str, dest: Path, headers: dict[str, str], timeout: float = 60.0) -> None:
    req = Request(url, headers=headers, method='GET')
    total = 0
    with urlopen(req, timeout=timeout) as resp, dest.open('wb') as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ZIP_BYTES:
                raise ValueError('update_archive_too_large')
            out.write(chunk)


def find_csc_exe() -> Path | None:
    candidates = [
        Path(r'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
        Path(r'C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe'),
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def compile_tray_exe(root: Path, out_path: Path, *, csc_exe: Path | None = None) -> dict:
    root = Path(root)
    src = root / 'WecomBridge.cs'
    if not src.is_file():
        return {'compiled': False, 'error': 'WecomBridge.cs missing'}
    compiler = csc_exe or find_csc_exe()
    if compiler is None or not Path(compiler).is_file():
        return {'compiled': False, 'error': 'csc.exe not found'}
    cmd = [
        str(compiler),
        '/nologo',
        '/target:winexe',
        '/utf8output',
        f'/out:{out_path}',
        '/r:System.Windows.Forms.dll',
        '/r:System.Drawing.dll',
        '/r:System.Web.Extensions.dll',
        str(src),
    ]
    proc = subprocess.run(
        cmd,
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        errors='replace',
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        timeout=60,
        check=False,
    )
    ok = proc.returncode == 0 and Path(out_path).is_file()
    output = ((proc.stdout or '') + '\n' + (proc.stderr or '')).strip()
    return {
        'compiled': ok,
        'returncode': proc.returncode,
        'out_path': str(out_path) if ok else '',
        'error': '' if ok else output[:400],
    }


def _extract_bridge_files_from_zip(zip_path: Path) -> dict[str, bytes]:
    """Safely inspect ZIP and extract allowed `bridge/` source files into memory map."""
    bridge_files: dict[str, bytes] = {}
    with zipfile.ZipFile(zip_path, 'r') as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member = info.filename.replace('\\', '/')
            if member.startswith('/') or '..' in member.split('/'):
                raise ValueError(f'unsafe_zip_entry:{member}')
            parts = [p for p in member.split('/') if p]
            # Support both `<repo-sha>/bridge/<file>` and direct `bridge/<file>` layouts.
            rel_parts = None
            if len(parts) >= 3 and parts[1].lower() == 'bridge':
                rel_parts = parts[2:]
            elif len(parts) >= 2 and parts[0].lower() == 'bridge':
                rel_parts = parts[1:]
            if not rel_parts:
                continue
            rel_posix = '/'.join(rel_parts)
            if not is_safe_source_relpath(rel_posix):
                continue
            if info.file_size > 10 * 1024 * 1024:
                raise ValueError(f'source_file_too_large:{rel_posix}')
            bridge_files[rel_posix] = zf.read(info)
    for sentinel in ('bridge_daemon.py', 'panel_backend.py', VERSION_FILE):
        if sentinel not in bridge_files:
            raise ValueError(f'invalid_release_archive_missing:{sentinel}')
    return bridge_files


def _spawn_finalize_restart(
    root: Path,
    *,
    old_tray_pid: int | None,
    staged_exe: str,
    restore_panel: bool,
    backup_dir: Path | None,
) -> bool:
    cmd = [
        sys.executable,
        str(Path(root) / 'bridge_updater.py'),
        'finalize-restart',
        '--root',
        str(Path(root).resolve()),
    ]
    if old_tray_pid:
        cmd.extend(['--old-tray-pid', str(int(old_tray_pid))])
    if staged_exe:
        cmd.extend(['--staged-exe', staged_exe])
    if restore_panel:
        cmd.append('--restore-panel')
    if backup_dir is not None:
        cmd.extend(['--backup-dir', str(backup_dir)])
    flags = 0
    if os.name == 'nt':
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS | subprocess.CREATE_BREAKAWAY_FROM_JOB
    env = dict(os.environ)
    env['FEIYU_INDEPENDENT_HOST'] = '1'
    try:
        subprocess.Popen(
            cmd,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        return True
    except PermissionError:
        if os.name == 'nt':
            subprocess.Popen(
                cmd,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
            )
            return True
        raise


def verify_staged_bundle(root, bridge_files, changed_relpaths, *, staged_exe=None):
    """Compile the complete proposed source tree before the first installation write."""
    import bridge_control
    with tempfile.TemporaryDirectory(prefix='feiyu-preflight-') as tmp:
        stage = Path(tmp) / 'bridge'
        stage.mkdir()
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith('.') and d.lower() not in PROTECTED_DIRS]
            for name in files:
                src = Path(folder) / name
                rel = src.relative_to(root)
                if not src.is_symlink() and is_safe_source_relpath(rel.as_posix()):
                    dest = stage / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
        for rel, data in bridge_files.items():
            if not is_safe_source_relpath(rel):
                raise ValueError('invalid preflight source')
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        env = {**os.environ, 'PYTHONPYCACHEPREFIX': str(Path(tmp) / 'cache')}
        def check(args):
            proc = subprocess.run(args, cwd=stage, env=env, capture_output=True, timeout=120,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if proc.returncode:
                raise ValueError((proc.stderr or proc.stdout).decode('utf-8', 'replace')[-1600:])
        files = sorted(p for p in stage.rglob('*') if p.is_file())
        python = [str(p.relative_to(stage)) for p in files if p.suffix.lower() == '.py']
        for idx in range(0, len(python), 64):
            check([sys.executable, '-m', 'py_compile', *python[idx:idx+64]])
        node = str(bridge_control.NODE) if Path(bridge_control.NODE).is_file() else shutil.which('node')
        for source in files:
            if source.suffix.lower() in ('.js','.cjs','.mjs'):
                if not node:
                    raise ValueError('node not found for syntax verification')
                check([node, '--check', str(source)])
        if os.name == 'nt' and 'WecomBridge.cs' in changed_relpaths and find_csc_exe():
            exe = stage / STAGED_TRAY_EXE
            res = compile_tray_exe(stage, exe)
            if not res['compiled']:
                raise ValueError(res['error'])
            if staged_exe:
                shutil.copyfile(exe, staged_exe)


def apply_update(
    root: Path = ROOT,
    *,
    zipball_url: str | None = None,
    local_zip_path: Path | None = None,
    target_version: str | None = None,
    restart_services: bool = True,
    tray_pid: int | None = None,
    restore_panel: bool = False,
    compile_tray: bool = True,
    http_download=None,
) -> dict:
    root = Path(root).resolve()
    local = read_local_version(root)
    cfg = read_update_config(root)
    state = read_state(root)
    old_ver = local['version']

    tmp_dir = Path(tempfile.mkdtemp(prefix='feiyu-update-'))
    try:
        if local_zip_path is not None:
            zip_path = Path(local_zip_path).resolve()
            if not zip_path.is_file():
                raise FileNotFoundError(f'local zip not found: {zip_path}')
        else:
            url = str(zipball_url or state.get('latest_zipball_url') or '').strip()
            if not url:
                url = f'https://github.com/{cfg["repo"]}/archive/refs/heads/main.zip'
            if not is_allowed_update_url(url, cfg['repo']):
                raise ValueError('untrusted_update_url')
            zip_path = tmp_dir / 'release.zip'
            downloader = http_download or _default_http_download
            downloader(url, zip_path, _github_headers(old_ver))

        source_files = _extract_bridge_files_from_zip(zip_path)
        remote_manifest = json.loads(source_files[VERSION_FILE].decode('utf-8-sig'))
        new_ver = normalize_version(target_version or remote_manifest.get('version') or remote_manifest.get('tag')) or old_ver

        # Plan changed files via SHA-256 comparison
        to_write: list[tuple[str, bytes]] = []
        unchanged = 0
        for rel_posix, payload in sorted(source_files.items()):
            dest = root / Path(*rel_posix.split('/'))
            if dest.is_file() and _sha256_file(dest) == _sha256_bytes(payload):
                unchanged += 1
                continue
            to_write.append((rel_posix, payload))

        prebuilt = tmp_dir / STAGED_TRAY_EXE
        try:
            if target_version and normalize_version(remote_manifest.get('version')) != normalize_version(target_version):
                raise ValueError('release manifest version differs from requested version')
            verify_staged_bundle(root, source_files, {rel for rel, _ in to_write}, staged_exe=prebuilt)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {'ok': False, 'updated': False, 'error': str(exc)}
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        backup_dir = root / 'backups' / f'pre-update-{old_ver}-to-{new_ver}-{stamp}'
        backup_created = False
        updated_files: list[str] = []

        for rel_posix, payload in to_write:
            dest = root / Path(*rel_posix.split('/'))
            if dest.is_file():
                bdest = backup_dir / Path(*rel_posix.split('/'))
                bdest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, bdest)
                backup_created = True
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix='.' + dest.name + '-', suffix='.upd')
            tmp_file = Path(tmp_name)
            try:
                with os.fdopen(fd, 'wb') as out:
                    out.write(payload)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp_file, dest)
            finally:
                tmp_file.unlink(missing_ok=True)
            updated_files.append(rel_posix)

        cs_changed = 'WecomBridge.cs' in updated_files or not (root / 'WecomBridge.exe').is_file()
        tray_rebuilt = False
        compile_error = ''
        staged_exe_name = ''
        if compile_tray and cs_changed and (root / 'WecomBridge.cs').is_file():
            staged_path = root / STAGED_TRAY_EXE
            if prebuilt.is_file():
                os.replace(prebuilt, staged_path)
                comp = {'compiled': True}
            else:
                comp = compile_tray_exe(root, staged_path)
            tray_rebuilt = bool(comp.get('compiled'))
            compile_error = str(comp.get('error') or '')
            if tray_rebuilt:
                staged_exe_name = STAGED_TRAY_EXE

        now_iso = _iso(_now())
        state.update(
            {
                'last_updated_at': now_iso,
                'last_updated_from': old_ver,
                'last_updated_to': new_ver,
                'last_backup_dir': str(backup_dir) if backup_created else '',
                'latest_version': new_ver,
                'latest_tag': str(remote_manifest.get('tag') or f'v{new_ver}'),
                'skipped_version': '',
                'remind_after_at': '',
            }
        )
        write_state(root, state)

        tray_restart_required = bool(tray_rebuilt and staged_exe_name)
        restart_scheduled = False
        if restart_services and (updated_files or tray_restart_required):
            restart_scheduled = _spawn_finalize_restart(
                root,
                old_tray_pid=tray_pid if tray_restart_required else None,
                staged_exe=staged_exe_name,
                restore_panel=restore_panel,
                backup_dir=backup_dir if backup_created else None,
            )

        msg = f'已更新至 v{new_ver}（变更 {len(updated_files)} 个源码文件，未改动 {unchanged} 个，个人配置与数据库均已保留）。'
        if tray_restart_required:
            msg += '托盘程序已重编译，正在平滑重启。'
        elif compile_error:
            msg += f'源码已更新，但托盘重编译失败：{compile_error}'

        return {
            'ok': True,
            'previous_version': old_ver,
            'new_version': new_ver,
            'updated_files': updated_files,
            'unchanged_count': unchanged,
            'backup_dir': str(backup_dir) if backup_created else '',
            'tray_rebuilt': tray_rebuilt,
            'tray_restart_required': tray_restart_required,
            'compile_error': compile_error,
            'restart_scheduled': restart_scheduled,
            'message': msg,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        from win_runtime import pid_alive

        return pid_alive(pid) is True
    except Exception:
        return False


def finalize_restart(
    root: Path = ROOT,
    *,
    old_tray_pid: int | None = None,
    staged_exe: str = '',
    restore_panel: bool = False,
    backup_dir: str = '',
) -> dict:
    """Detached post-update swapper: replaces WecomBridge.exe, reloads daemon, relaunches tray."""
    root = Path(root).resolve()
    result = {'swapped_exe': False, 'daemon_reloaded': False, 'tray_relaunched': False, 'errors': []}

    # 1. Wait briefly for old WecomBridge.exe to exit so the file lock clears.
    if old_tray_pid:
        deadline = time.time() + 12.0
        while time.time() < deadline and _pid_alive(old_tray_pid):
            time.sleep(0.25)

    # 2. Swap staged WecomBridge.exe.new -> WecomBridge.exe with backoff.
    if staged_exe:
        staged_path = root / staged_exe
        target_exe = root / 'WecomBridge.exe'
        if staged_path.is_file():
            if backup_dir and target_exe.is_file():
                try:
                    bdir = Path(backup_dir)
                    bdir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target_exe, bdir / 'WecomBridge.exe')
                except OSError:
                    pass
            for _ in range(25):
                try:
                    os.replace(staged_path, target_exe)
                    result['swapped_exe'] = True
                    break
                except OSError:
                    time.sleep(0.4)
            if not result['swapped_exe']:
                result['errors'].append('replace_tray_exe_locked')

    # 3. Gracefully reload bridge_daemon.py (active T3 jobs are independent & reconciled on boot).
    try:
        daemon_st = _read_json(root / 'bridge-daemon-status.json')
        daemon_pid = daemon_st.get('pid')
        if daemon_pid and _pid_alive(daemon_pid):
            _atomic_write_json(
                root / 'daemon-reload.request',
                {'pid': daemon_pid, 'reason': 'bridge_updater', 'at': _iso(_now())},
            )
            deadline = time.time() + 8.0
            while time.time() < deadline and _pid_alive(daemon_pid):
                time.sleep(0.25)
        env = dict(os.environ)
        env['FEIYU_INDEPENDENT_HOST'] = '1'
        proc = subprocess.run(
            [sys.executable, str(root / 'bridge_daemon.py'), 'start', '--root', str(root)],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            timeout=30,
            check=False,
        )
        result['daemon_reloaded'] = proc.returncode == 0
    except Exception as exc:
        result['errors'].append(f'daemon_reload:{type(exc).__name__}')

    # 4. Relaunch tray if we replaced or waited on the tray process.
    if old_tray_pid or staged_exe:
        exe = root / 'WecomBridge.exe'
        if exe.is_file():
            args = [str(exe), '--tray']
            if restore_panel:
                args.append('--restore-panel')
            flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if os.name == 'nt' else 0
            if os.name == 'nt':
                flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
            try:
                subprocess.Popen(
                    args,
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                )
                result['tray_relaunched'] = True
            except PermissionError:
                subprocess.Popen(
                    args,
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                )
                result['tray_relaunched'] = True
            except OSError as exc:
                result['errors'].append(f'tray_launch:{type(exc).__name__}')
    return result


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    p = argparse.ArgumentParser(description='Feiyu T3 Bridge auto-update CLI')
    sub = p.add_subparsers(dest='cmd', required=True)

    for name in ('status', 'check', 'skip', 'remind', 'set-interval', 'apply', 'finalize-restart'):
        sp = sub.add_parser(name)
        sp.add_argument('--root', default=str(ROOT))
        if name == 'check':
            sp.add_argument('--force', action='store_true')
        elif name == 'skip':
            sp.add_argument('version')
        elif name == 'remind':
            sp.add_argument('--hours', type=float, default=DEFAULT_REMIND_HOURS)
        elif name == 'set-interval':
            sp.add_argument('days', type=int)
        elif name == 'apply':
            sp.add_argument('--zip-url', default='')
            sp.add_argument('--zip-file', default='')
            sp.add_argument('--target-version', default='')
            sp.add_argument('--tray-pid', type=int, default=0)
            sp.add_argument('--restore-panel', action='store_true')
            sp.add_argument('--no-restart', action='store_true')
        elif name == 'finalize-restart':
            sp.add_argument('--old-tray-pid', type=int, default=0)
            sp.add_argument('--staged-exe', default='')
            sp.add_argument('--restore-panel', action='store_true')
            sp.add_argument('--backup-dir', default='')

    args = p.parse_args()
    root = Path(args.root)
    if args.cmd == 'status':
        res = get_update_snapshot(root)
    elif args.cmd == 'check':
        res = check_for_updates(root, force=args.force)
    elif args.cmd == 'skip':
        res = skip_version(root, args.version)
    elif args.cmd == 'remind':
        res = remind_later(root, hours=args.hours)
    elif args.cmd == 'set-interval':
        res = save_update_config(root, args.days)
    elif args.cmd == 'apply':
        res = apply_update(
            root,
            zipball_url=args.zip_url or None,
            local_zip_path=Path(args.zip_file) if args.zip_file else None,
            target_version=args.target_version or None,
            restart_services=not args.no_restart,
            tray_pid=args.tray_pid or None,
            restore_panel=args.restore_panel,
        )
    elif args.cmd == 'finalize-restart':
        res = finalize_restart(
            root,
            old_tray_pid=args.old_tray_pid or None,
            staged_exe=args.staged_exe,
            restore_panel=args.restore_panel,
            backup_dir=args.backup_dir,
        )
    else:
        raise ValueError('unknown_command')
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
