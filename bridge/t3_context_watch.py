"""Passive T3 context observation. Only the bridge's two observer snapshots are writable."""
import base64
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time

import t3_client


MAX_FILES = 8
MAX_BYTES = 1_048_576
SECONDS = 0.10
STATE = 'context-watch-state.json'
STATUS = 'context-watch-status.json'
MARKER = re.compile(r'高保真|(?<!\w)high[- ]fidelity(?!\w)|\[protected\]', re.I)
MOTION = re.compile(r'动画|骨骼|曲线|蒙太奇|混合空间|走跑|停步|转身|落地|翻越|攀登|节奏|重量感|盲测|重定向|手感|'
                    r'\b(?:animation|locomotion|root\s*motion|ik|pivot|strafe|vault|mantle|climb)\b', re.I | re.ASCII)
STANDARD = re.compile(r'肥鱼桥|企微|桥接|文档|\b(?:issue|tracker|watchdog|quota|context|i?wiki|adb)\b', re.I | re.ASCII)
# Append project-specific skill names via FEIYU_CONTEXT_WATCH_EXTRA_SKILLS (comma-separated) if needed.
_BASE_SKILLS = ('animation-polish', 'jump-design', 'example-vault-planner', 'gemini-native-media', 'analyze-local-media')
_EXTRA_SKILLS = tuple(s.strip() for s in os.environ.get('FEIYU_CONTEXT_WATCH_EXTRA_SKILLS', '').split(',') if s.strip())
SKILLS = r'(?:' + '|'.join(re.escape(s) for s in (_BASE_SKILLS + _EXTRA_SKILLS)) + r')'
MEDIA = re.compile(r'\.(?:mp4|mov|mkv|avi|webm|m4v|mpg|mpeg)\b', re.I)
READ = re.compile(r'\b(?:read(?:_file)?|open|cat|type|Get-Content|ffprobe|ffmpeg)\b|\bread_bytes\b', re.I)
READ_TOOL = re.compile(r'(?:^|_)(?:read|view|inspect|analy[sz]e|load)(?:_|$)', re.I)
ANIM = re.compile(r'(?:^|[^a-z0-9])anim(?:ation|sequence|montage|blueprint|instance|notify|graph|asset|_|\b)', re.I)
NATIVE = re.compile(r'[\w-]+', re.ASCII)
ROLLOUT_ID = re.compile(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$', re.I)


def _load(path):
    try:
        data = json.loads(path.read_bytes())
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def _save(path, obj):
    from t3_dispatch import _atomic
    _atomic(path, json.dumps(obj, ensure_ascii=True, separators=(',', ':')))


def _snapshot(root):
    with closing(t3_client._projection(root)) as conn:
        conn.execute('PRAGMA busy_timeout=0')
        conn.execute('BEGIN')
        return conn.execute("""
            SELECT t.thread_id,t.title,t.updated_at,p.driver,
                   json_extract(p.payload_json,'$.nativeThreadRef.nativeId') native,
                   json_extract(p.payload_json,'$.contextUsage.usedTokens') used,
                   json_extract(p.payload_json,'$.contextUsage.maxTokens') window,
                   (SELECT coalesce(r.completed_at,r.requested_at)
                    FROM orchestration_v2_projection_runs r WHERE r.thread_id=t.thread_id
                    ORDER BY r.ordinal DESC LIMIT 1) run_at,
                   (SELECT json_extract(m.payload_json,'$.text')
                    FROM orchestration_v2_projection_messages m WHERE m.thread_id=t.thread_id
                    AND m.role='user' ORDER BY m.created_at LIMIT 1) first_user
            FROM orchestration_v2_projection_threads t
            LEFT JOIN orchestration_v2_projection_provider_threads p ON p.provider_thread_id=
                coalesce(t.active_provider_thread_id,(SELECT q.provider_thread_id
                  FROM orchestration_v2_projection_provider_threads q WHERE q.thread_id=t.thread_id
                  ORDER BY q.last_run_ordinal DESC,q.updated_at DESC LIMIT 1))
            WHERE t.archived_at IS NULL AND t.deleted_at IS NULL ORDER BY t.thread_id
        """).fetchall()


def _classify(previous, text):
    if previous == 'protected' or MARKER.search(text) or MOTION.search(text):
        return 'protected'
    return 'standard' if STANDARD.search(text) else 'unknown'


def _user_text(value):
    if not isinstance(value, str):
        return ''
    # Codex can present workspace instructions as a synthetic user message.
    if value.startswith('# AGENTS.md instructions') and '</INSTRUCTIONS>' in value:
        return value.partition('</INSTRUCTIONS>')[2].split('</environment_context>')[-1]
    return value


def _protected_call(name, args):
    name = str(name or '')
    args = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    text = name + ' ' + args
    if re.search(r'(?:load|read|use)[_-]skill', name, re.I) and re.search(SKILLS, args):
        return True
    if READ_TOOL.search(name) and re.search('(?:media|video)', name, re.I):
        return True
    if (READ.search(text) or READ_TOOL.search(name)) and (
            re.search(SKILLS + r'[/\\]+SKILL\.md', args, re.I) or MEDIA.search(args)):
        return True
    return bool(re.search(r'ue[_-]?bridge|unreal|mcp__ue|bridge\.py', text, re.I) and ANIM.search(text))


def _object(raw):
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _number(n):
    return n if type(n) is int and n >= 0 else None


def _record(cur, raw):
    obj = _object(raw)
    kind = obj.get('type')
    payload = obj.get('payload')
    payload = payload if isinstance(payload, dict) else {}
    if not cur['verified']:
        if kind != 'session_meta' or payload.get('id') != cur['native']:
            cur['rejected'] = True
        else:
            cur['verified'] = True
        return
    if cur['driver'] == 'antigravity':
        if kind == 'USER_INPUT' and isinstance(obj.get('content'), str):
            cur['protected'] |= _classify(None, _user_text(obj['content'])) == 'protected'
        calls = obj.get('tool_calls')
        for call in calls if isinstance(calls, list) else ():
            if isinstance(call, dict):
                cur['protected'] |= _protected_call(call.get('name'), call.get('args'))
        if kind != 'PLANNER_RESPONSE' or type(obj.get('step_index')) is not int:
            return
        key = str(obj['step_index'])
        uncached, cached = _number(obj.get('input_tokens')), _number(obj.get('cache_read_tokens', 0))
    else:
        if kind == 'response_item' and payload.get('type') in ('function_call', 'custom_tool_call'):
            cur['protected'] |= _protected_call(payload.get('name'), payload.get('arguments', payload.get('input')))
        if kind != 'event_msg':
            return
        if payload.get('type') == 'user_message':
            cur['protected'] |= _classify(None, _user_text(payload.get('message'))) == 'protected'
        if payload.get('type') != 'token_count' or not isinstance(payload.get('info'), dict):
            return
        info = payload['info']
        last, total = info.get('last_token_usage'), info.get('total_token_usage')
        if not isinstance(last, dict) or not isinstance(total, dict):
            return
        parts = [_number(total.get(k)) for k in ('input_tokens', 'output_tokens', 'total_tokens')]
        if None in parts:
            return
        key = ','.join(map(str, parts))
        used, cached = _number(last.get('input_tokens')), _number(last.get('cached_input_tokens', 0))
        if used is None or cached is None or key in cur['samples']:
            return
        uncached = max(0, used - cached)
        cur['current'] = used
        cur['window'] = _number(info.get('model_context_window')) or cur.get('window')
    if uncached is None or cached is None:
        return
    old = cur['samples'].get(key, (0, 0))
    cur['uncached'] += uncached - old[0]
    cur['cached'] += cached - old[1]
    cur['samples'][key] = [uncached, cached]


class _Rollouts:
    """Refresh the filename index only on a lookup miss, relisting changed directories."""
    def __init__(self):
        self.directories = {}
        self.paths = {}
        self.pending = []

    def refresh(self, root, deadline):
        if not self.pending:
            self.pending.append(root)
        while self.pending:
            self._list(self.pending.pop())
            if time.monotonic() >= deadline:
                break

    def _list(self, directory):
        try:
            stamp = directory.stat().st_mtime_ns
            old, children = self.directories.get(directory, (None, []))
            if old != stamp:
                children = []
                with os.scandir(directory) as items:
                    for item in items:
                        path = Path(item.path)
                        if item.is_dir(follow_symlinks=False):
                            children.append(path)
                        elif path.suffix == '.jsonl':
                            match = ROLLOUT_ID.search(path.stem)
                            self.paths[match[1] if match else path.stem] = path
                self.directories[directory] = stamp, children
            self.pending.extend(children)
        except OSError:
            pass


_indexes = {}


def _identity(st):
    return [st.st_dev, st.st_ino]


def _reset(cur, st):
    return (cur.get('file_id') != _identity(st) or st.st_size < cur['size']
            or (cur.get('rejected') and st.st_size != cur['size'])
            or (st.st_size == cur['size'] and st.st_mtime_ns != cur['mtime_ns']))


def _cursor(path, native, driver, st):
    return dict(path=str(path), native=native, driver=driver, file_id=_identity(st),
                mtime_ns=st.st_mtime_ns, size=st.st_size, offset=0, partial_tail='',
                verified=driver == 'antigravity', rejected=False, protected=False,
                samples={}, uncached=0, cached=0)


def _read(stream, amount):
    return stream.read(amount)


def _advance(path, cur, native, driver, allowance, deadline):
    with path.open('rb', buffering=0) as stream:
        st = os.fstat(stream.fileno())
        if _reset(cur, st):
            cur = _cursor(path, native, driver, st)
        cur.update(mtime_ns=st.st_mtime_ns, size=st.st_size)
        stream.seek(cur['offset'])
        consumed = 0
        tail = bytearray(base64.b64decode(cur['partial_tail']))
        while cur['offset'] < st.st_size and consumed < allowance and not cur['rejected']:
            try:
                chunk = _read(stream, min(65536, allowance - consumed, st.st_size - cur['offset']))
            except OSError:
                # Retain the last good offset and charge all earlier reads to this sweep.
                break
            if not chunk:
                break
            consumed += len(chunk)
            cur['offset'] += len(chunk)
            *lines, suffix = chunk.split(b'\n')
            for line in lines:
                if tail:
                    tail.extend(line)
                    line, tail = tail, bytearray()
                if line.strip():
                    _record(cur, line)
                    if cur['rejected']:
                        break
            if not cur['rejected']:
                tail.extend(suffix)
            if time.monotonic() >= deadline:
                break
        cur['partial_tail'] = base64.b64encode(tail).decode('ascii')
        return cur, consumed


def _epoch(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def _grade(mode, used, window, idle):
    ratio = used / window if used is not None and window else None
    remaining = window - used if ratio is not None else None
    standard = mode == 'standard'
    high = ratio >= (0.16 if standard else 0.30) if ratio is not None else (
        used is not None and used >= (160000 if standard else 300000))
    if high and idle is not None and idle >= (1500 if standard else 3600):
        risk = 'high_cold_risk'
    elif ratio is not None and (ratio >= (0.18 if standard else 0.30) or remaining <= 80000):
        risk = 'watch'
    else:
        risk = 'ok'
    return ratio, remaining, risk


def sweep(root):
    root = Path(root)
    deadline = time.monotonic() + SECONDS
    now = datetime.now(timezone.utc)
    try:
        rows = _snapshot(root)
    except (sqlite3.OperationalError, OSError) as exc:
        status = _load(root / STATUS) or dict(updated_at=None, backlog=0, counts={}, threads={})
        status['db_skipped_reason'] = str(exc)
        _save(root / STATUS, status)
        return status

    state = _load(root / STATE)
    modes = state.setdefault('classifications', {})
    if not modes:
        for tid, old in _load(root / STATUS).get('threads', {}).items():
            if old.get('classification') == 'protected':
                modes[tid] = 'protected'
    files = state.setdefault('files', {})
    inspected = {}
    active_files = set()
    home = t3_client.t3_home(root)
    sessions = Path.home() / '.codex/sessions'
    index = _indexes.setdefault(sessions, _Rollouts())
    refreshed = False
    profiles = home / 'userdata/providers/antigravity'
    brains = [p / 'antigravity-acp/brain' for p in profiles.glob('*')]
    status = dict(updated_at=now.isoformat(), db_skipped_reason=None, backlog=0, counts={}, threads={})
    consumed = changed = 0
    resume = state.get('next_thread', '')
    rows = sorted(rows, key=lambda r: (r['thread_id'] < resume, r['thread_id']))
    next_thread = None
    for row in rows:
        tid, native, driver = row['thread_id'], row['native'], row['driver']
        key = f'{driver}/{native}'
        cur = files.get(key, {})
        active_files.add(key)
        path = None
        complete = False
        if key in inspected:
            cur, complete = inspected[key]
        elif isinstance(native, str) and NATIVE.fullmatch(native):
            if cur and Path(cur['path']).is_file():
                path = Path(cur['path'])
            elif driver == 'codex':
                path = index.paths.get(native)
                if not refreshed and (path is None or not path.is_file()):
                    index.refresh(sessions, deadline)
                    refreshed = True
                    path = index.paths.get(native)
            elif driver == 'antigravity':
                candidates = (b / native / '.system_generated/logs/transcript.jsonl' for b in brains)
                path = next((p for p in candidates if p.is_file()), None)
        if path:
            try:
                st = path.stat()
                reset = _reset(cur, st)
                if reset or (not cur.get('rejected') and cur['offset'] < st.st_size):
                    if changed < MAX_FILES and consumed < MAX_BYTES and time.monotonic() < deadline:
                        changed += 1
                        cur, n = _advance(path, cur, native, driver, MAX_BYTES - consumed, deadline)
                        files[key] = cur
                        consumed += n
                        if not cur['rejected'] and cur['offset'] < cur['size']:
                            status['backlog'] += 1
                    else:
                        status['backlog'] += 1
                        if next_thread is None:
                            next_thread = tid
                        if reset:
                            cur = {}
                complete = bool(cur.get('verified') and cur['offset'] == st.st_size and not cur['partial_tail'])
            except OSError:
                cur = {}
        elif key not in inspected:
            cur = {}
        inspected[key] = cur, complete
        text = (row['title'] or '') + '\n' + _user_text(row['first_user'])
        mode = 'protected' if cur.get('protected') else _classify(modes.get(tid), text)
        modes[tid] = mode
        used = _number(row['used'])
        window = _number(row['window']) or cur.get('window') or (1048576 if driver == 'antigravity' else None)
        source = 'provider_context_usage' if used is not None else None
        if used is None and driver == 'codex' and cur.get('current') is not None:
            used, source = cur['current'], 'codex_rollout_last_request'
        stamps = [_epoch(row[k]) for k in ('updated_at', 'run_at')]
        last = max((s for s in stamps if s is not None), default=None)
        idle = max(0, int(now.timestamp() - last)) if last is not None else None
        ratio, remaining, risk = _grade(mode, used, window, idle)
        uncached, cached = cur.get('uncached', 0), cur.get('cached', 0)
        total = uncached + cached
        status['threads'][tid] = dict(thread_id=tid, provider=driver, classification=mode, risk_level=risk,
            current_tokens=used, used_tokens=used, token_source=source, context_window=window,
            window_ratio=ratio, remaining_tokens=remaining, idle_sec=idle, last_activity_at=last,
            uncached=uncached, cached=cached, total_input=total, cache_hit_ratio=cached / total if total else None,
            requests=len(cur.get('samples', ())), log_complete=complete)
    state['next_thread'] = next_thread or ''
    status['rollout_index_pending'] = bool(index.pending)
    state['files'] = {key: cur for key, cur in files.items() if key in active_files}
    status['counts'] = dict(Counter(t['risk_level'] for t in status['threads'].values()))
    _save(root / STATE, state)
    _save(root / STATUS, status)
    return status
