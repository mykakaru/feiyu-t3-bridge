"""401 OAuth auto-reconnect, all-project failure alerting, and stall watch for T3 threads."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import time

import private_bot_control
import t3_client
import t3_dispatch as dispatch
import t3_quota_relay as quota_relay

_VALIDATION_RE = re.compile(
    r'\bVALIDATION_REQUIRED\b|verify your account|browser verification',
    re.I,
)
_AUTH_401_RE = re.compile(
    r'\bUNAUTHENTICATED\b|invalid authentication credentials|'
    r'\b(?:code|status(?:[ _]code)?|http(?:/\d(?:\.\d)?)?)\s*[:=(]?\s*401\b|'
    r'\b401\s+unauthenticated\b',
    re.I,
)
_BANNER_PREFIX_RE = re.compile(
    r'^\s*(?:⚠\ufe0f?\s*)?(?:error(?:\s+\d{3})?\s*[:,]|unauthenticated\b|validation_required\b)',
    re.I,
)
_ACTIVE_STATUSES = {'running', 'starting', 'preparing', 'queued'}
_HEALTHY_STREAK_RESET_SECONDS = 1800.0
RECOVERY_JSON_START = '<<<RECOVERY_JSON>>>'
RECOVERY_JSON_END = '<<<END_RECOVERY_JSON>>>'
RECOVERY_TITLE_PREFIX = '【自动恢复】'

MANUAL_RESUME_PROMPT = (
    '【自动重连续跑】上一轮因 OAuth 凭证过期（401 UNAUTHENTICATED）中断，凭证已刷新。'
    '请从断点继续执行未完成的工作。'
)
FEIYU_RESUME_PROMPT = (
    '【自动重连续跑】上一轮因 OAuth 凭证过期（401 UNAUTHENTICATED）中断，凭证已刷新。'
    '请从断点继续执行未完成的工作，并在完成后按原协议输出结果（含更新 t3-response.json 与 <<<FEIYU_JSON>>>）。'
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_guard_meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS t3_auth_reconnects(
    id INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    project_id TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    outage_seconds REAL,
    notified INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    UNIQUE(thread_id, run_id)
);
CREATE TABLE IF NOT EXISTS t3_thread_alerts(
    id INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    alert_kind TEXT NOT NULL,
    project_id TEXT,
    summary TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    UNIQUE(thread_id, run_id, alert_kind)
);
CREATE TABLE IF NOT EXISTS t3_thread_recoveries(
    id INTEGER PRIMARY KEY,
    thread_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    incident_kind TEXT NOT NULL,
    project_id TEXT,
    summary TEXT,
    recovery_thread_id TEXT,
    recovery_provider TEXT,
    recovery_model TEXT,
    status TEXT NOT NULL,
    resolution_note TEXT,
    notified INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    UNIQUE(thread_id, run_id, incident_kind)
);
"""


def _stamp(now_ts=None):
    if now_ts is None:
        return dispatch.stamp()
    return datetime.fromtimestamp(float(now_ts), timezone.utc).isoformat()


def _db(root, *, now_ts=None):
    conn = sqlite3.connect(
        Path(root) / 'local-tasks.sqlite3',
        timeout=3,
        factory=dispatch.ClosingConnection,
    )
    conn.row_factory = sqlite3.Row
    try:
        tables = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN "
            "('thread_guard_meta','t3_auth_reconnects','t3_thread_alerts','t3_thread_recoveries')"
        ).fetchone()[0]
        if tables != 4 or not conn.execute(
            "SELECT 1 FROM thread_guard_meta WHERE key='guard_enabled_at'"
        ).fetchone():
            conn.executescript('BEGIN IMMEDIATE;\n' + _SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO thread_guard_meta VALUES('guard_enabled_at',?)",
                (_stamp(now_ts),),
            )
            conn.commit()
    except Exception:
        conn.close()
        raise
    return conn


def _error_fields(value):
    if isinstance(value, list):
        return '\n'.join(_error_fields(item) for item in value if item)
    if isinstance(value, dict):
        if value.get('class') in ('tool_error', 'tool_failure', 'user_cancelled', 'interrupted'):
            return ''
        fields = ['message', 'code', 'type', 'error', 'failure', 'detail', 'reason', 'title']
        lines = [_error_fields(value[k]) for k in fields if k in value]
        if any(str(value.get(k)) == '401' for k in ('code', 'status', 'statusCode', 'status_code')):
            lines.append('HTTP 401')
        return '\n'.join(line for line in lines if line)
    raw = str(value or '').strip()
    return 'HTTP 401' if raw == '401' else raw


def classify_auth_failure(status, error_text='', assistant_text='', error_items=None):
    """Classify terminal 401 UNAUTHENTICATED vs VALIDATION_REQUIRED vs unrelated errors."""
    result = dict(
        is_auth_401=False,
        validation_required=False,
        reason='',
        matched_text='',
    )
    if str(status or '').lower() not in ('failed', 'error'):
        return result

    errors = _error_fields([error_text, error_items])
    tail = str(assistant_text or '')[-800:].strip().splitlines()
    banners = [
        re.sub(r'^\s*(?:⚠\ufe0f?\s*)?(?:error\s*:\s*)?', '', line, flags=re.I)
        for line in tail[-3:]
        if _BANNER_PREFIX_RE.match(line)
    ]
    candidates = [c for c in (errors, *banners) if c]

    for candidate in candidates:
        if _VALIDATION_RE.search(candidate):
            return dict(
                is_auth_401=False,
                validation_required=True,
                reason='validation_required',
                matched_text=candidate.strip()[-600:],
            )
    for candidate in candidates:
        match = _AUTH_401_RE.search(candidate)
        if match:
            return dict(
                is_auth_401=True,
                validation_required=False,
                reason=match.group(0),
                matched_text=candidate.strip()[-600:],
            )
    return result


def _is_child_or_archived(meta):
    tid = str(meta.get('threadId') or meta.get('id') or '')
    title = str(meta.get('title') or '')
    return bool(
        meta.get('archived')
        or meta.get('archivedAt')
        or meta.get('deletedAt')
        or meta.get('parentThreadId')
        or meta.get('delegatedFrom')
        or meta.get('latestRunStopRequested')
        or (meta.get('lineage') or {}).get('parentThreadId')
        or tid.startswith(('thread:subagent:', 'thread:delegated-task:'))
        or title.startswith(RECOVERY_TITLE_PREFIX)
    )


def _is_recovery_thread(conn, tid):
    return bool(
        conn.execute('SELECT 1 FROM t3_thread_recoveries WHERE recovery_thread_id=? LIMIT 1', (tid,)).fetchone()
    )


def _has_active_mcp_creator(root, tid, meta):
    if str(tid or '').startswith('thread:mcp:') or (
        meta.get('createdBy') == 'agent' and meta.get('creationSource') == 'mcp'
    ):
        return bool(t3_client.inspect_mcp_creator_active(root, tid))
    return False


def _owned_by_feiyu(conn, tid):
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='t3_quota_relays'").fetchone():
        if conn.execute(
            "SELECT 1 FROM t3_quota_relays WHERE scope='feiyu' AND (target_thread_id=? OR source_thread_id=?)",
            (tid, tid),
        ).fetchone():
            return True
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='t3_jobs'").fetchone():
        return bool(
            conn.execute(
                'SELECT 1 FROM t3_jobs WHERE t3_thread_id=? OR t3_triage_thread_id=? LIMIT 1',
                (tid, tid),
            ).fetchone()
        )
    return False


def _daily_reconnect_count(conn, now):
    day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return conn.execute(
        "SELECT count(*) FROM t3_auth_reconnects WHERE created>=? "
        "AND status IN ('sending','reconnected','send_failed')",
        (day.isoformat(),),
    ).fetchone()[0]


def _recent_streak_attempts(conn, tid, rt, now):
    """Count consecutive reconnect attempts since the last completed or long-running (>30m) run."""
    rows = conn.execute(
        "SELECT created, updated, status FROM t3_auth_reconnects "
        "WHERE thread_id=? AND status IN ('reconnected','sending') ORDER BY id DESC LIMIT 10",
        (tid,),
    ).fetchall()
    if not rows:
        return 0, None

    last_ts = dispatch._parse_iso_epoch(rows[0]['created']) or dispatch._parse_iso_epoch(rows[0]['updated'])
    last_completed_ts = dispatch._parse_iso_epoch(rt.get('last_completed_at')) or 0.0
    run_req_ts = dispatch._parse_iso_epoch(rt.get('run_requested_at'))
    run_comp_ts = dispatch._parse_iso_epoch(rt.get('completed_at'))
    long_healthy_run = (
        run_req_ts is not None
        and run_comp_ts is not None
        and (run_comp_ts - run_req_ts) >= _HEALTHY_STREAK_RESET_SECONDS
    )

    streak = 0
    for row in rows:
        ts = dispatch._parse_iso_epoch(row['created']) or 0.0
        if last_completed_ts and ts <= last_completed_ts:
            break
        if long_healthy_run and run_req_ts and ts <= run_req_ts:
            break
        if (now - ts) > 86400:
            break
        streak += 1
    return streak, last_ts


def _concise_error_summary(metadata, rt, last_reply, fallback_status):
    parts = []
    if metadata.get('lastError'):
        parts.append(str(metadata['lastError']))
    for item in rt.get('error_items') or []:
        if isinstance(item, dict) and item.get('message'):
            parts.append(str(item['message']))
    if not parts and last_reply:
        parts.append(str(last_reply).strip().splitlines()[-1])
    text = ' | '.join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))
    return (text or f'线程异常终止（{fallback_status}）')[:360]


def _send_owner_alert(root, thread_id, body, *, title):
    try:
        if not private_bot_control.status(root).get('authenticated'):
            return False
        reply = private_bot_control.ask_owner(root, thread_id, body, title=title)
        return bool(reply.get('success'))
    except Exception as exc:
        dispatch.log(root, '', 'thread_guard_notify_error', f'{type(exc).__name__}:{str(exc)[:180]}')
        return False


def _recent_owner_alert_at(conn, tid):
    row = conn.execute(
        'SELECT updated, created FROM t3_thread_alerts WHERE thread_id=? AND notified=1 ORDER BY id DESC LIMIT 1',
        (tid,),
    ).fetchone()
    if not row:
        return None
    return dispatch._parse_iso_epoch(row['updated']) or dispatch._parse_iso_epoch(row['created'])


def _record_alert(root, tid, rid, kind, project_id, summary, body, *, title, now_ts=None):
    cfg = t3_client.load_config(root)
    alert_cooldown = int(cfg.get('thread_alert_cooldown_seconds', 1800))
    now = time.time() if now_ts is None else float(now_ts)
    suppressed = False
    with _db(root, now_ts=now_ts) as conn:
        conn.execute('BEGIN IMMEDIATE')
        exists = conn.execute(
            'SELECT 1 FROM t3_thread_alerts WHERE thread_id=? AND run_id=? AND alert_kind=?',
            (tid, rid, kind),
        ).fetchone()
        if exists:
            return False
        last_alert = _recent_owner_alert_at(conn, tid)
        if last_alert is not None and alert_cooldown > 0 and (now - last_alert) < alert_cooldown:
            suppressed = True
        stamp = _stamp(now_ts)
        conn.execute(
            'INSERT INTO t3_thread_alerts(thread_id,run_id,alert_kind,project_id,summary,notified,created,updated) '
            'VALUES(?,?,?,?,?,0,?,?)',
            (tid, rid, kind, project_id, ('[suppressed] ' + summary)[:360] if suppressed else summary[:360], stamp, stamp),
        )
    if suppressed:
        dispatch.log(root, '', 'thread_guard_alert_suppressed', f'thread={tid} kind={kind}')
        return False
    sent = _send_owner_alert(root, tid, body, title=title)
    if sent:
        with _db(root, now_ts=now_ts) as conn:
            conn.execute(
                'UPDATE t3_thread_alerts SET notified=1, updated=? WHERE thread_id=? AND run_id=? AND alert_kind=?',
                (_stamp(now_ts), tid, rid, kind),
            )
    return True


def _daily_recovery_count(conn, now):
    day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return conn.execute(
        "SELECT count(*) FROM t3_thread_recoveries WHERE created>=? "
        "AND status IN ('launching','investigating','recovered','escalated','launch_failed')",
        (day.isoformat(),),
    ).fetchone()[0]


def _telemetry(root):
    try:
        with _db(root) as conn:
            now = time.time()
            watermark = conn.execute(
                "SELECT value FROM thread_guard_meta WHERE key='guard_enabled_at'"
            ).fetchone()[0]
            data = dict(
                updated=dispatch.stamp(),
                guard_enabled_at=watermark,
                daily_reconnects=_daily_reconnect_count(conn, now),
                daily_recoveries=_daily_recovery_count(conn, now),
                recent_reconnects=[
                    dict(r) for r in conn.execute('SELECT * FROM t3_auth_reconnects ORDER BY id DESC LIMIT 15')
                ],
                recent_recoveries=[
                    dict(r) for r in conn.execute('SELECT * FROM t3_thread_recoveries ORDER BY id DESC LIMIT 15')
                ],
                recent_alerts=[
                    dict(r) for r in conn.execute('SELECT * FROM t3_thread_alerts ORDER BY id DESC LIMIT 15')
                ],
            )
            dispatch._atomic(
                Path(root) / 'thread-guard-status.json',
                json.dumps(data, ensure_ascii=False, indent=2),
            )
    except (OSError, sqlite3.Error) as exc:
        dispatch.log(root, '', 'thread_guard_telemetry_error', str(exc))


def try_reconnect_feiyu_job(root, job, context, work, res, *, defer_wait=False, now=None, sleep_fn=time.sleep):
    """Attempt 401 OAuth auto-reconnect for an in-flight Feiyu job before marking t3_failed.

    Returns:
      - {'reconnected': True, 'run_id': ..., 'prev_run_id': ..., 'prev_run_count': ...} on resume send
      - {'reconnected': False, 'deferred': True} if cooling down under defer_wait
      - {'reconnected': False, 'detail': '...'} when non-retryable (VALIDATION_REQUIRED / breaker tripped)
      - None if not an auth failure or feature disabled
    """
    cfg = t3_client.load_config(root)
    if not cfg.get('auth_reconnect_enabled'):
        return None
    status = str(res.get('status') or '').lower()
    if status not in ('failed', 'error'):
        return None

    tid = res.get('thread_id') or job['t3_thread_id']
    if not tid:
        return None
    info = res.get('raw') if isinstance(res.get('raw'), dict) and res['raw'].get('thread') else {}
    if not info:
        try:
            info = t3_client.show_thread(root, tid, messages=8)
        except Exception:
            info = {}
    thread = info.get('thread') or {}
    rid = res.get('run_id') or thread.get('latestRunId') or ''
    if not rid:
        return None

    rt = t3_client.inspect_thread_runtime(root, tid, run_id=rid)
    if rt.get('user_stopped') or thread.get('latestRunStopRequested'):
        return None

    last_reply = next(
        (m.get('text') for m in reversed(info.get('messages') or [])
         if m.get('role') == 'assistant' and m.get('runId') == rid),
        '',
    )
    signal = classify_auth_failure(
        status,
        [res.get('error'), thread.get('lastError')],
        rt.get('assistant_text') or last_reply or res.get('reply'),
        rt.get('error_items'),
    )
    if signal['validation_required']:
        stamp = dispatch.stamp()
        with _db(root) as conn:
            conn.execute(
                'INSERT OR IGNORE INTO t3_auth_reconnects'
                '(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,0,0,?,?)',
                (tid, rid, 'feiyu', dispatch._project_id(root, job), 'validation_required', signal['matched_text'][:240], stamp, stamp),
            )
        _telemetry(root)
        return {'reconnected': False, 'detail': '需人工浏览器验证(VALIDATION_REQUIRED)：' + signal['matched_text'][:180]}

    if not signal['is_auth_401']:
        return None

    now_ts = time.time() if now is None else float(now)
    completed_ts = dispatch._parse_iso_epoch(rt.get('completed_at'))
    outage_seconds = max(0.0, now_ts - completed_ts) if completed_ts is not None else 0.0
    max_attempts = int(cfg.get('auth_reconnect_max_attempts', 2))
    cooldown = int(cfg.get('auth_reconnect_cooldown_seconds', 60))
    daily_cap = int(cfg.get('auth_reconnect_daily_cap', 24))
    notify_after = int(cfg.get('auth_reconnect_notify_after_seconds', 1800))

    breaker_detail = None
    with _db(root) as conn:
        conn.execute('BEGIN IMMEDIATE')
        existing = conn.execute(
            'SELECT status FROM t3_auth_reconnects WHERE thread_id=? AND run_id=?',
            (tid, rid),
        ).fetchone()
        if existing:
            return None
        streak, last_ts = _recent_streak_attempts(conn, tid, rt, now_ts)
        if streak >= max_attempts:
            stamp = dispatch.stamp()
            conn.execute(
                'INSERT INTO t3_auth_reconnects(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                (tid, rid, 'feiyu', dispatch._project_id(root, job), 'breaker_tripped', 'max_attempts', outage_seconds, 0, stamp, stamp),
            )
            breaker_detail = f'401自动重连已达上限({max_attempts}次)：{signal["matched_text"][:160]}'
        elif _daily_reconnect_count(conn, now_ts) >= daily_cap:
            stamp = dispatch.stamp()
            conn.execute(
                'INSERT INTO t3_auth_reconnects(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                (tid, rid, 'feiyu', dispatch._project_id(root, job), 'daily_cap', 'daily_cap', outage_seconds, 0, stamp, stamp),
            )
            breaker_detail = f'401自动重连已达每日上限({daily_cap}次)'
    if breaker_detail is not None:
        _telemetry(root)
        return {'reconnected': False, 'detail': breaker_detail}

    if last_ts is not None and (now_ts - last_ts) < cooldown:
        if defer_wait:
            return {'reconnected': False, 'deferred': True}
        wait_sec = min(float(cooldown), max(0.0, cooldown - (now_ts - last_ts)))
        if wait_sec > 0:
            sleep_fn(wait_sec)
            now_ts = time.time() if now is None else float(now) + wait_sec

    cancels = [ch['change_id'] for ch in dispatch._sync_control_mailbox(root, job['msgid']) if ch['action'] == 'cancel']
    if cancels:
        return None

    with _db(root) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM t3_auth_reconnects WHERE thread_id=? AND run_id=?', (tid, rid)).fetchone():
            return None
        stamp = dispatch.stamp()
        conn.execute(
            'INSERT INTO t3_auth_reconnects(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
            'VALUES(?,?,?,?,?,?,?,?,?,?)',
            (tid, rid, 'feiyu', dispatch._project_id(root, job), 'sending', signal['reason'], outage_seconds, 0, stamp, stamp),
        )

    if work:
        try:
            (Path(work) / 't3-response.json').unlink(missing_ok=True)
        except OSError:
            pass

    prev_run_count = int(thread.get('runCount') or 0)
    try:
        sent = t3_client.send_message(root, tid, FEIYU_RESUME_PROMPT, wait=False)
        if sent.get('exit_code') != 0:
            raise RuntimeError(str(sent.get('error') or f'exit_{sent.get("exit_code")}')[:200])
    except Exception as exc:
        with _db(root) as conn:
            conn.execute(
                "UPDATE t3_auth_reconnects SET status='send_failed', reason=?, updated=? WHERE thread_id=? AND run_id=?",
                (str(exc)[:240], dispatch.stamp(), tid, rid),
            )
        _telemetry(root)
        dispatch.log(root, job['msgid'], 't3_auth_reconnect_failed', str(exc)[:200])
        return {'reconnected': False, 'detail': f'401自动重连发送失败：{str(exc)[:160]}'}

    with _db(root) as conn:
        conn.execute(
            "UPDATE t3_auth_reconnects SET status='reconnected', updated=? WHERE thread_id=? AND run_id=?",
            (dispatch.stamp(), tid, rid),
        )
    dispatch.update_state(
        root,
        job['msgid'],
        'running',
        last_event='t3_auth_reconnected',
        detail='401凭证过期已自动重连续跑',
    )
    dispatch.log(root, job['msgid'], 't3_auth_reconnected', f'thread={tid} outage={int(outage_seconds)}s')

    if outage_seconds > notify_after:
        mins = max(31, int(round(outage_seconds / 60.0)))
        case_tag = job['msgid'][-7:]
        notified = _send_owner_alert(
            root,
            tid,
            f'肥鱼事项〔{case_tag}〕此前断联约 {mins} 分钟（401 凭证过期），现已自动重连续跑。',
            title=f'断联重连·〔{case_tag}〕',
        )
        if notified:
            with _db(root) as conn:
                conn.execute(
                    'UPDATE t3_auth_reconnects SET notified=1, updated=? WHERE thread_id=? AND run_id=?',
                    (dispatch.stamp(), tid, rid),
                )
    _telemetry(root)
    return {
        'reconnected': True,
        'thread_id': tid,
        'run_id': sent.get('run_id'),
        'prev_run_id': rid,
        'prev_run_count': prev_run_count,
    }


def _choose_recovery_target(root, failing_provider=''):
    catalog = t3_client.live_catalog(root) or {}
    providers = catalog.get('providers') or {}
    models = catalog.get('models') or []
    candidates = [
        ('codex', 'gpt-6.2-sol', 'max', 'ultrafast'),
        ('antigravity', 'gemini-4-neon', 'high', None),
        ('codex', 'gpt-6.3-astra', 'high', 'default'),
        ('codex', 'gpt-6.2-astra', 'high', 'default'),
        ('opencode', 'openai/gpt-6.2-sol', None, None),
    ]
    fail_p = str(failing_provider or '').lower()
    ordered = sorted(
        candidates,
        key=lambda c: (1 if fail_p and c[0] == fail_p else 0),
    )
    for provider, model, effort, tier in ordered:
        pool = quota_relay.pool_for_model(provider, model)
        if pool != 'other' and quota_relay.is_pool_exhausted(root, pool):
            continue
        if providers and not providers.get(provider, {}).get('enabled'):
            continue
        entry = next((e for e in models if e.get('provider') == provider and e.get('id') == model), None)
        if models and entry is None:
            continue
        options = {}
        if entry:
            key = entry.get('option_id')
            if key and effort and effort in entry.get('efforts', []):
                options[key] = effort
            if tier and tier in entry.get('service_tiers', []):
                options['serviceTier'] = tier
        elif provider == 'codex':
            if effort:
                options['reasoningEffort'] = effort
            if tier:
                options['serviceTier'] = tier
        elif provider == 'antigravity' and effort:
            options['thought_level'] = effort
        return dict(provider=provider, model=model, effort=effort, options=options)
    return None


def parse_recovery_verdict(text):
    raw = str(text or '')
    match = re.search(
        re.escape(RECOVERY_JSON_START) + r'\s*(\{.*?\})\s*' + re.escape(RECOVERY_JSON_END),
        raw,
        re.S,
    )
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    outcome = str(data.get('outcome') or '').strip().lower()
    if outcome not in ('recovered', 'escalate'):
        return None
    return {
        'outcome': outcome,
        'root_cause': str(data.get('root_cause') or '').strip()[:300],
        'actions_taken': str(data.get('actions_taken') or '').strip()[:300],
        'needs_owner': str(data.get('needs_owner') or '').strip()[:300],
    }


def build_recovery_prompt(root, project, actual, rt, rid, kind, summary):
    tid = actual.get('threadId') or actual.get('id') or ''
    title = (actual.get('title') or tid)[:80]
    proj_title = project.get('title') or project['project_id']
    provider = rt.get('run_provider') or actual.get('providerInstanceId') or ''
    model = rt.get('run_model') or actual.get('model') or ''
    subagents = json.dumps(rt.get('subagents') or [], ensure_ascii=False)[:1200]
    err_items = json.dumps(rt.get('error_items') or [], ensure_ascii=False)[:1200]
    lines = [
        f'# 【自动中断/卡死恢复排查】线程《{title}》',
        '',
        '你是 T3 后台自动恢复 Agent。某个活跃线程刚刚发生中断或长时间卡死；在打扰主人之前，请先查明原因并尝试安全恢复。',
        '',
        '## 目标线程信息',
        f'- 项目：`{proj_title}` (`{project["project_id"]}`)',
        f'- 目标线程 ID：`{tid}`',
        f'- 异常 Run ID：`{rid}`',
        f'- 异常类型：`{kind}` (`failure` / `stall` / `auth_failed`)',
        f'- 当前配置：`{provider}` / `{model}`',
        f'- 摘要/错误：`{summary}`',
        f'- 最近活跃时间：turn_item=`{rt.get("last_turn_item_at")}` | subagent=`{rt.get("subagent_last_activity_at")}`',
        f'- Error Items：`{err_items}`',
        f'- Subagents：`{subagents}`',
        '',
        '## 排查与恢复步骤',
        f'1. 调用 `t3_thread_read(threadId="{tid}", view="activity")` 查看最近几轮对话、工具调用、子线程与报错详情；如原线程还在等待子任务，可一并检查对应子线程或本机相关进程。',
        '2. **判断原因并尝试安全恢复**：',
        '   - **模型/通道配置错误**（如误用了 `opencode/big-pickle`、`opencode/*-free` 报 `Free usage limit reached`，或某供应商报地区/额度/model_not_found）：调用 `orchestrator_capabilities` 确认可用模型，再用 `t3_thread_configure` 将目标线程切换到可用模型（注意：**绝不要**切给 `opencode/*` 免费模型；若要用 OpenCode Pro Credits 请明确指定 `openai/gpt-6.2-sol` / `openai/gpt-6.2-astra` / `openai/gpt-5.4-mini`，或切回 `codex:gpt-6.2-sol` / `antigravity:gemini-4-neon`），随后用 `t3_thread_send` 发送续跑指令。',
        '   - **瞬时流断/工具偶发报错/401 恢复**：检查无残留死锁后，通过 `t3_thread_send` 给出简短断点续跑指令重试一轮。',
        '   - **运行中假死 (`stall`)**：确认是仍在健康跑长耗时编译/烘焙，还是子进程/唤醒丢失卡住。若健康运行中，无需打断，直接判定 `recovered` 并说明；若确已卡死，可先 `t3_thread_interrupt` 再发 `t3_thread_send` 恢复。',
        '   - **必须人工介入 / 无法自愈**：例如需要主人提供决策/审批/浏览器验证码、反复切换或重试仍立刻报错、或存在需要人工确认的破坏性风险。',
        '3. **核实结果**：若执行了 `t3_thread_send`，等 8~15 秒后调用 `t3_thread_read` 核对目标线程确实已经跑出新 Run 且没有立刻再次失败。',
        '4. **严格禁令**：**不要**自己调用 `private_bot_control.py`、`bridge_control.py` 或 `wecom-cli` 给主人发企微消息！由 `t3_thread_guard` 统一控制去重、冷却与带原线程路由的告警投递。',
        '',
        '## 必须输出的结尾结论块（严格保留定界符）',
        RECOVERY_JSON_START,
        '{"outcome":"recovered 或 escalate","root_cause":"一句话说清根因","actions_taken":"你实际做了什么恢复及核对结果","needs_owner":"若 escalate 写清需要主人做什么，recovered 留空"}',
        RECOVERY_JSON_END,
    ]
    return '\n'.join(lines)


def _active_recovery_count(conn, now, timeout_sec):
    rows = conn.execute(
        "SELECT created, updated FROM t3_thread_recoveries WHERE status IN ('launching','investigating')"
    ).fetchall()
    count = 0
    for r in rows:
        ts = dispatch._parse_iso_epoch(r['updated']) or dispatch._parse_iso_epoch(r['created']) or 0.0
        if (now - ts) < timeout_sec:
            count += 1
    return count


def _thread_has_active_recovery(conn, tid, now, timeout_sec):
    rows = conn.execute(
        "SELECT created, updated FROM t3_thread_recoveries "
        "WHERE thread_id=? AND status IN ('launching','investigating')",
        (tid,),
    ).fetchall()
    for r in rows:
        ts = dispatch._parse_iso_epoch(r['updated']) or dispatch._parse_iso_epoch(r['created']) or 0.0
        if (now - ts) < timeout_sec:
            return True
    return False


def _recent_recovery_streak(conn, tid, rt, now):
    rows = conn.execute(
        "SELECT created, updated, status FROM t3_thread_recoveries "
        "WHERE thread_id=? AND status IN ('launching','investigating','recovered','escalated') "
        "ORDER BY id DESC LIMIT 10",
        (tid,),
    ).fetchall()
    if not rows:
        return 0, None
    last_ts = dispatch._parse_iso_epoch(rows[0]['created']) or dispatch._parse_iso_epoch(rows[0]['updated'])
    last_completed_ts = dispatch._parse_iso_epoch(rt.get('last_completed_at')) or 0.0
    streak = 0
    for row in rows:
        ts = dispatch._parse_iso_epoch(row['created']) or 0.0
        if last_completed_ts and ts <= last_completed_ts:
            break
        if (now - ts) > 86400:
            break
        streak += 1
    return streak, last_ts


def _format_escalated_alert(proj_title, title, kind, summary, verdict=None, fallback_note=''):
    v = verdict or {}
    root_cause = v.get('root_cause') or summary
    actions = v.get('actions_taken') or fallback_note
    needs = v.get('needs_owner') or '请排查后回复本条指令继续该线程。'
    header = '疑似卡死且自动恢复未解决' if kind == 'stall' else '任务异常中断且自动恢复未解决'
    lines = [
        f'项目「{proj_title}」线程《{title}》{header}。',
        f'根因：{root_cause}',
    ]
    if actions:
        lines.append(f'已尝试：{actions}')
    lines.append(f'需处理：{needs}')
    lines.append('引用本条回复即可直接向原线程续跑或调整。')
    return '\n'.join(lines)


def _poll_active_recoveries(root, cfg, now_ts):
    timeout_sec = int(cfg.get('thread_recovery_timeout_seconds', 600))
    alert_on = bool(cfg.get('thread_failure_alert_enabled', True))
    with _db(root, now_ts=now_ts) as conn:
        pending = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM t3_thread_recoveries WHERE status IN ('launching','investigating') ORDER BY id ASC"
            ).fetchall()
        ]
    if not pending:
        return

    projects_by_id = {p['project_id']: p for p in t3_client.list_active_projects(root)}
    for row in pending:
        rec_tid = row.get('recovery_thread_id')
        orig_tid = row['thread_id']
        orig_rid = row['run_id']
        kind = row['incident_kind']
        proj_id = row.get('project_id') or ''
        proj_title = (projects_by_id.get(proj_id) or {}).get('title') or proj_id
        created_ts = dispatch._parse_iso_epoch(row['created']) or now_ts
        elapsed = max(0.0, now_ts - created_ts)
        alert_kind = 'stall' if kind == 'stall' else ('auth_failed' if kind == 'auth_failed' else 'failure')

        if not rec_tid:
            if elapsed < 60.0:
                continue
            verdict = None
            outcome = 'escalate'
            note = '恢复线程未返回 thread_id'
        else:
            try:
                rec_info = t3_client.show_thread(root, rec_tid, messages=8)
            except Exception as exc:
                if elapsed < timeout_sec:
                    continue
                rec_info = {}
                note = f'读取恢复线程失败：{type(exc).__name__}'
            rec_thread = rec_info.get('thread') or {}
            rec_status = str(rec_thread.get('status') or '').lower()
            if rec_status in _ACTIVE_STATUSES | {'waiting'} or rec_thread.get('activeRunId'):
                if elapsed < timeout_sec:
                    continue
                verdict = None
                outcome = 'escalate'
                note = f'自动恢复线程超时（>{int(timeout_sec)}s）'
            elif rec_status in ('failed', 'error', 'cancelled', 'interrupted'):
                verdict = None
                outcome = 'escalate'
                note = f'自动恢复线程自身异常（{rec_status}）：{str(rec_thread.get("lastError") or "")[:160]}'
            elif rec_status in ('completed', 'idle'):
                msgs = rec_info.get('messages') or []
                reply = '\n'.join(
                    str(m.get('text') or '')
                    for m in msgs
                    if m.get('role') == 'assistant' and m.get('text')
                )[-4000:]
                verdict = parse_recovery_verdict(reply)
                orig_actual = {}
                try:
                    orig_actual = (t3_client.show_thread(root, orig_tid, messages=1) or {}).get('thread') or {}
                except Exception:
                    orig_actual = {}
                orig_status = str(orig_actual.get('status') or '').lower()
                orig_latest_rid = orig_actual.get('latestRunId') or ''
                if verdict:
                    if verdict['outcome'] == 'recovered':
                        still_dead = (
                            kind != 'stall'
                            and orig_latest_rid == orig_rid
                            and orig_status in ('failed', 'error')
                        )
                        if still_dead:
                            outcome = 'escalate'
                            note = '恢复 Agent 报告已恢复，但原线程仍处于失败状态'
                        else:
                            outcome = 'recovered'
                            note = verdict.get('actions_taken') or verdict.get('root_cause') or 'recovered'
                    else:
                        outcome = 'escalate'
                        note = verdict.get('actions_taken') or 'escalated'
                else:
                    if orig_latest_rid and orig_latest_rid != orig_rid and orig_status in (*_ACTIVE_STATUSES, 'completed', 'idle'):
                        outcome = 'recovered'
                        note = '原线程已推进至新 run'
                    else:
                        outcome = 'escalate'
                        note = '恢复线程未输出结构化恢复结论'
            else:
                if elapsed < timeout_sec:
                    continue
                verdict = None
                outcome = 'escalate'
                note = f'恢复线程状态异常（{rec_status or "unknown"}）'

        orig_title = orig_tid
        try:
            th_obj = (t3_client.show_thread(root, orig_tid, messages=1) or {}).get('thread') or {}
            orig_title = (th_obj.get('title') or orig_tid)[:60]
        except Exception:
            pass

        if outcome == 'recovered':
            with _db(root, now_ts=now_ts) as conn:
                conn.execute(
                    "UPDATE t3_thread_recoveries SET status='recovered', resolution_note=?, updated=? "
                    "WHERE id=?",
                    (note[:360], _stamp(now_ts), row['id']),
                )
            dispatch.log(root, '', 'thread_guard_recovered', f'thread={orig_tid} rec={rec_tid}')
            continue

        notified = 0
        if alert_on:
            body = _format_escalated_alert(
                proj_title, orig_title, kind, row.get('summary') or '',
                verdict=verdict, fallback_note=note,
            )
            tag = '卡死未解' if kind == 'stall' else '恢复未果'
            if _record_alert(
                root, orig_tid, orig_rid, alert_kind, proj_id,
                (verdict or {}).get('root_cause') or row.get('summary') or note,
                body,
                title=f'{tag}·{orig_title[:20]}',
                now_ts=now_ts,
            ):
                notified = 1
        with _db(root, now_ts=now_ts) as conn:
            conn.execute(
                "UPDATE t3_thread_recoveries SET status='escalated', resolution_note=?, notified=?, updated=? "
                "WHERE id=?",
                (note[:360], notified, _stamp(now_ts), row['id']),
            )


def _handle_recoverable_incident(
    root, project, actual, rt, rid, kind, summary, cfg, now_ts, *, alert_title, alert_body, alert_kind=None,
):
    tid = actual.get('threadId') or actual.get('id')
    proj_id = project['project_id']
    eff_alert_kind = alert_kind or ('stall' if kind == 'stall' else 'failure')
    if not cfg.get('thread_recovery_enabled'):
        if cfg.get('thread_failure_alert_enabled'):
            _record_alert(
                root, tid, rid, eff_alert_kind, proj_id,
                summary, alert_body, title=alert_title, now_ts=now_ts,
            )
        return

    max_attempts = int(cfg.get('thread_recovery_max_attempts', 2))
    cooldown = int(cfg.get('thread_recovery_cooldown_seconds', 300))
    timeout_sec = int(cfg.get('thread_recovery_timeout_seconds', 600))
    daily_cap = int(cfg.get('thread_recovery_daily_cap', 20))
    max_concurrent = int(cfg.get('thread_recovery_max_concurrent', 2))
    failing_provider = '' if kind == 'stall' else (rt.get('run_provider') or actual.get('providerInstanceId') or '')
    target = _choose_recovery_target(root, failing_provider=failing_provider)

    skip_reason = None
    with _db(root, now_ts=now_ts) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute(
            'SELECT 1 FROM t3_thread_recoveries WHERE thread_id=? AND run_id=? AND incident_kind=?',
            (tid, rid, kind),
        ).fetchone():
            return
        if _thread_has_active_recovery(conn, tid, now_ts, timeout_sec):
            return
        streak, last_ts = _recent_recovery_streak(conn, tid, rt, now_ts)
        if streak >= max_attempts:
            skip_reason = f'max_attempts_{max_attempts}'
        elif last_ts is not None and (now_ts - last_ts) < cooldown:
            skip_reason = 'thread_cooldown'
        elif _daily_recovery_count(conn, now_ts) >= daily_cap:
            skip_reason = 'daily_cap'
        elif _active_recovery_count(conn, now_ts, timeout_sec) >= max_concurrent:
            skip_reason = 'max_concurrent'

        if not skip_reason and not target:
            skip_reason = 'no_recovery_model'

        stamp = _stamp(now_ts)
        if skip_reason:
            conn.execute(
                'INSERT INTO t3_thread_recoveries'
                '(thread_id,run_id,incident_kind,project_id,summary,status,resolution_note,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                (tid, rid, kind, proj_id, summary[:360], 'suppressed', skip_reason, 0, stamp, stamp),
            )
        else:
            conn.execute(
                'INSERT INTO t3_thread_recoveries'
                '(thread_id,run_id,incident_kind,project_id,summary,recovery_provider,recovery_model,status,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,?,?,0,?,?)',
                (tid, rid, kind, proj_id, summary[:360], target['provider'], target['model'], 'launching', stamp, stamp),
            )

    if skip_reason:
        if cfg.get('thread_failure_alert_enabled') and skip_reason not in ('thread_cooldown', 'max_concurrent'):
            _record_alert(
                root, tid, rid, eff_alert_kind, proj_id,
                summary, alert_body, title=alert_title, now_ts=now_ts,
            )
        return

    title = (actual.get('title') or tid)[:60]
    launch_project = cfg.get('t3_project_id') or proj_id
    prompt = build_recovery_prompt(root, project, actual, rt, rid, kind, summary)
    try:
        launched = t3_client.start_thread(
            root,
            launch_project,
            target['provider'],
            target['model'],
            f'{RECOVERY_TITLE_PREFIX}{title[:24]}',
            prompt,
            wait=False,
            options=target.get('options') or None,
        )
        rec_tid = launched.get('thread_id')
        if launched.get('exit_code') != 0 or not rec_tid:
            raise RuntimeError(str(launched.get('error') or 'missing_recovery_thread_id')[:200])
        with _db(root, now_ts=now_ts) as conn:
            conn.execute(
                "UPDATE t3_thread_recoveries SET status='investigating', recovery_thread_id=?, updated=? "
                "WHERE thread_id=? AND run_id=? AND incident_kind=?",
                (rec_tid, _stamp(now_ts), tid, rid, kind),
            )
    except Exception as exc:
        err = f'{type(exc).__name__}:{str(exc)[:180]}'
        with _db(root, now_ts=now_ts) as conn:
            conn.execute(
                "UPDATE t3_thread_recoveries SET status='launch_failed', resolution_note=?, updated=? "
                "WHERE thread_id=? AND run_id=? AND incident_kind=?",
                (err, _stamp(now_ts), tid, rid, kind),
            )
        if cfg.get('thread_failure_alert_enabled'):
            _record_alert(
                root, tid, rid, eff_alert_kind, proj_id,
                summary,
                f'{alert_body}\n（另：拉起自动恢复 Agent 失败：{err}）',
                title=alert_title,
                now_ts=now_ts,
            )


def _handle_manual_failed_thread(root, project, th, info, rt, cfg, now_ts, auth_cutoff, alert_cutoff):
    tid = th.get('threadId') or th.get('id')
    actual = info.get('thread') or {}
    rid = actual.get('latestRunId') or th.get('latestRunId') or ''
    if not rid or str(actual.get('status') or '').lower() not in ('failed', 'error'):
        return
    if _is_child_or_archived(actual) or actual.get('activeRunId') or rt.get('user_stopped'):
        return
    if _has_active_mcp_creator(root, tid, actual):
        return

    completed_ts = dispatch._parse_iso_epoch(rt.get('completed_at')) or dispatch._parse_iso_epoch(actual.get('updatedAt'))
    last_reply = next(
        (m.get('text') for m in reversed(info.get('messages') or [])
         if m.get('role') == 'assistant' and m.get('runId') == rid),
        '',
    )
    quota_sig = quota_relay.classify_quota_failure(
        actual.get('status'),
        rt.get('run_provider') or actual.get('providerInstanceId'),
        rt.get('run_model') or actual.get('model'),
        [actual.get('lastError')],
        rt.get('assistant_text') or last_reply,
        rt.get('error_items'),
        failure_time=completed_ts,
    )
    if quota_sig['is_quota']:
        return

    auth_sig = classify_auth_failure(
        actual.get('status'),
        [actual.get('lastError')],
        rt.get('assistant_text') or last_reply,
        rt.get('error_items'),
    )
    title = (actual.get('title') or th.get('title') or tid)[:60]
    proj_title = project.get('title') or project['project_id']

    if auth_sig['validation_required']:
        if completed_ts is not None and completed_ts < alert_cutoff:
            return
        with _db(root, now_ts=now_ts) as conn:
            stamp = _stamp(now_ts)
            conn.execute(
                'INSERT OR IGNORE INTO t3_auth_reconnects'
                '(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,0,0,?,?)',
                (tid, rid, 'manual', project['project_id'], 'validation_required', auth_sig['matched_text'][:240], stamp, stamp),
            )
        if cfg.get('thread_failure_alert_enabled'):
            _record_alert(
                root, tid, rid, 'validation_required', project['project_id'],
                auth_sig['matched_text'],
                f'项目「{proj_title}」线程《{title}》触发人工验证（VALIDATION_REQUIRED），无法自动重连：\n'
                f'{auth_sig["matched_text"][:240]}\n完成浏览器验证后可直接引用本条回复继续。',
                title=f'需人工验证·{title[:22]}',
                now_ts=now_ts,
            )
        return

    if auth_sig['is_auth_401'] and cfg.get('auth_reconnect_enabled'):
        if completed_ts is not None and completed_ts < auth_cutoff:
            return
        outage_seconds = max(0.0, now_ts - completed_ts) if completed_ts is not None else 0.0
        max_attempts = int(cfg.get('auth_reconnect_max_attempts', 2))
        cooldown = int(cfg.get('auth_reconnect_cooldown_seconds', 60))
        daily_cap = int(cfg.get('auth_reconnect_daily_cap', 24))
        notify_after = int(cfg.get('auth_reconnect_notify_after_seconds', 1800))

        gate_action = None
        with _db(root, now_ts=now_ts) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT 1 FROM t3_auth_reconnects WHERE thread_id=? AND run_id=?', (tid, rid)).fetchone():
                return
            streak, last_ts = _recent_streak_attempts(conn, tid, rt, now_ts)
            if streak >= max_attempts:
                stamp = _stamp(now_ts)
                conn.execute(
                    'INSERT INTO t3_auth_reconnects(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (tid, rid, 'manual', project['project_id'], 'breaker_tripped', 'max_attempts', outage_seconds, 0, stamp, stamp),
                )
                gate_action = 'breaker'
            elif _daily_reconnect_count(conn, now_ts) >= daily_cap:
                stamp = _stamp(now_ts)
                conn.execute(
                    'INSERT INTO t3_auth_reconnects(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (tid, rid, 'manual', project['project_id'], 'daily_cap', 'daily_cap', outage_seconds, 0, stamp, stamp),
                )
                gate_action = 'daily_cap'
            elif last_ts is not None and (now_ts - last_ts) < cooldown:
                gate_action = 'cooldown'
        if gate_action == 'breaker':
            _handle_recoverable_incident(
                root, project, actual, rt, rid, 'auth_failed', auth_sig['matched_text'][:240], cfg, now_ts,
                alert_title=f'重连超限·{title[:22]}',
                alert_body=(
                    f'项目「{proj_title}」线程《{title}》401 自动重连已连续失败 {max_attempts} 次，已停止自动重试。\n'
                    f'原因：{auth_sig["matched_text"][:220]}\n引用本条回复可继续指挥该线程。'
                ),
                alert_kind='auth_failed',
            )
            return
        if gate_action in ('daily_cap', 'cooldown'):
            return

        fresh = t3_client.show_thread(root, tid, messages=1)['thread']
        if (
            fresh.get('latestRunId') != rid
            or str(fresh.get('status') or '').lower() not in ('failed', 'error')
            or fresh.get('activeRunId')
            or _is_child_or_archived(fresh)
        ):
            return

        with _db(root, now_ts=now_ts) as conn:
            conn.execute('BEGIN IMMEDIATE')
            if conn.execute('SELECT 1 FROM t3_auth_reconnects WHERE thread_id=? AND run_id=?', (tid, rid)).fetchone():
                return
            stamp = _stamp(now_ts)
            conn.execute(
                'INSERT INTO t3_auth_reconnects(thread_id,run_id,scope,project_id,status,reason,outage_seconds,notified,created,updated) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                (tid, rid, 'manual', project['project_id'], 'sending', auth_sig['reason'], outage_seconds, 0, stamp, stamp),
            )

        try:
            sent = t3_client.send_message(root, tid, MANUAL_RESUME_PROMPT, wait=False)
            if sent.get('exit_code') != 0:
                raise RuntimeError(str(sent.get('error') or f'exit_{sent.get("exit_code")}')[:200])
        except Exception as exc:
            with _db(root, now_ts=now_ts) as conn:
                conn.execute(
                    "UPDATE t3_auth_reconnects SET status='send_failed', reason=?, updated=? WHERE thread_id=? AND run_id=?",
                    (str(exc)[:240], _stamp(now_ts), tid, rid),
                )
            _handle_recoverable_incident(
                root, project, actual, rt, rid, 'auth_failed', str(exc)[:240], cfg, now_ts,
                alert_title=f'重连失败·{title[:22]}',
                alert_body=f'项目「{proj_title}」线程《{title}》401 自动重连发送失败：{str(exc)[:200]}\n引用本条回复可继续指挥该线程。',
                alert_kind='auth_failed',
            )
            return

        with _db(root, now_ts=now_ts) as conn:
            conn.execute(
                "UPDATE t3_auth_reconnects SET status='reconnected', updated=? WHERE thread_id=? AND run_id=?",
                (_stamp(now_ts), tid, rid),
            )
        if outage_seconds > notify_after:
            mins = max(31, int(round(outage_seconds / 60.0)))
            notified = _send_owner_alert(
                root,
                tid,
                f'项目「{proj_title}」线程《{title}》断联约 {mins} 分钟（401 凭证过期），现已自动重连续跑。引用本条可继续指挥。',
                title=f'断联重连·{title[:22]}',
            )
            if notified:
                with _db(root, now_ts=now_ts) as conn:
                    conn.execute(
                        'UPDATE t3_auth_reconnects SET notified=1, updated=? WHERE thread_id=? AND run_id=?',
                        (_stamp(now_ts), tid, rid),
                    )
        return

    if cfg.get('thread_failure_alert_enabled') or cfg.get('thread_recovery_enabled'):
        if completed_ts is not None and completed_ts < alert_cutoff:
            return
        summary = _concise_error_summary(actual, rt, last_reply, actual.get('status'))
        _handle_recoverable_incident(
            root, project, actual, rt, rid, 'failure', summary, cfg, now_ts,
            alert_title=f'任务中断·{title[:22]}',
            alert_body=f'项目「{proj_title}」线程《{title}》异常终止。\n原因：{summary}\n引用本条回复即可直接向原线程续跑或调整。',
            alert_kind='failure',
        )


def _check_stalled_thread(root, project, th, cfg, now_ts, guard_enabled_ts):
    tid = th.get('threadId') or th.get('id')
    rid = th.get('latestRunId') or ''
    if not tid or not rid:
        return
    exempt = {str(x).strip() for x in (cfg.get('stall_watch_exempt_threads') or []) if str(x).strip()}
    if tid in exempt:
        return
    if th.get('blockedOnThreadWait') or int(th.get('pendingRequestCount') or 0) > 0:
        return
    if _has_active_mcp_creator(root, tid, th):
        return
    with _db(root) as conn:
        if conn.execute(
            "SELECT 1 FROM t3_thread_alerts WHERE thread_id=? AND run_id=? AND alert_kind='stall'",
            (tid, rid),
        ).fetchone():
            return
        if conn.execute(
            "SELECT 1 FROM t3_thread_recoveries WHERE thread_id=? AND run_id=? AND incident_kind='stall'",
            (tid, rid),
        ).fetchone():
            return

    rt = t3_client.inspect_thread_runtime(root, tid, run_id=rid)
    if rt.get('user_stopped'):
        return
    run_status = str(rt.get('run_status') or th.get('status') or '').lower()
    if run_status not in _ACTIVE_STATUSES:
        return

    candidates = [
        dispatch._parse_iso_epoch(rt.get('last_turn_item_at')),
        dispatch._parse_iso_epoch(rt.get('run_requested_at')),
        dispatch._parse_iso_epoch(rt.get('subagent_last_activity_at')),
    ]
    valid = [ts for ts in candidates if ts is not None]
    if not valid:
        fallback = dispatch._parse_iso_epoch(th.get('updatedAt'))
        if fallback is not None:
            valid.append(fallback)
    if not valid:
        return

    last_activity = max(valid)
    threshold = int(cfg.get('stall_watch_threshold_seconds', 1800))
    silent_seconds = now_ts - last_activity
    if silent_seconds < threshold:
        return
    if guard_enabled_ts and last_activity < (guard_enabled_ts - 86400):
        return

    fresh = t3_client.show_thread(root, tid, messages=1).get('thread') or {}
    if (
        fresh.get('latestRunId') != rid
        or str(fresh.get('status') or '').lower() not in _ACTIVE_STATUSES
        or int(fresh.get('pendingRequestCount') or 0) > 0
        or fresh.get('blockedOnThreadWait')
        or _is_child_or_archived(fresh)
    ):
        return

    title = (fresh.get('title') or th.get('title') or tid)[:60]
    proj_title = project.get('title') or project['project_id']
    mins = max(1, int(round(silent_seconds / 60.0)))
    _handle_recoverable_incident(
        root, project, fresh, rt, rid, 'stall', f'stalled_{mins}m', cfg, now_ts,
        alert_title=f'疑似卡死·{title[:22]}',
        alert_body=(
            f'项目「{proj_title}」线程《{title}》已连续约 {mins} 分钟无新进展（状态仍为 {fresh.get("status")}），疑似卡死。\n'
            f'引用本条回复可继续探测或重发指令。'
        ),
        alert_kind='stall',
    )


def sweep_all_threads(root, *, now=None):
    """Sweep all active T3 projects for 401 reconnects, recovery agents, failure alerts, and stalled runs."""
    cfg = t3_client.load_config(root)
    auth_on = bool(cfg.get('auth_reconnect_enabled'))
    alert_on = bool(cfg.get('thread_failure_alert_enabled'))
    recovery_on = bool(cfg.get('thread_recovery_enabled'))
    stall_on = bool(cfg.get('stall_watch_enabled'))
    if not (auth_on or alert_on or recovery_on or stall_on):
        return

    now_ts = time.time() if now is None else float(now)
    if recovery_on:
        try:
            _poll_active_recoveries(root, cfg, now_ts)
        except Exception as exc:
            dispatch.log(root, '', 'thread_guard_recovery_poll_error', str(exc))

    with _db(root) as conn:
        enabled_iso = conn.execute(
            "SELECT value FROM thread_guard_meta WHERE key='guard_enabled_at'"
        ).fetchone()[0]
    guard_enabled_ts = dispatch._parse_iso_epoch(enabled_iso) or now_ts
    auth_cutoff = max(guard_enabled_ts, now_ts - int(cfg.get('auth_reconnect_recency_seconds', 7200)))
    alert_cutoff = max(guard_enabled_ts, now_ts - int(cfg.get('thread_failure_alert_recency_seconds', 7200)))
    min_cutoff = min(auth_cutoff, alert_cutoff)

    for project in t3_client.list_active_projects(root):
        try:
            threads = t3_client.list_threads(root, project['project_id'], timeout=6)
        except Exception as exc:
            dispatch.log(root, '', 'thread_guard_project_read_error', str(exc))
            continue

        for th in threads:
            tid = th.get('threadId') or th.get('id')
            rid = th.get('latestRunId') or ''
            if not tid or _is_child_or_archived(th):
                continue
            status = str(th.get('status') or '').lower()

            if status in ('failed', 'error') and (auth_on or alert_on or recovery_on):
                if not rid:
                    continue
                upd = dispatch._parse_iso_epoch(th.get('updatedAt'))
                if upd is not None and upd < min_cutoff:
                    continue
                try:
                    with _db(root) as conn:
                        if _owned_by_feiyu(conn, tid) or _is_recovery_thread(conn, tid):
                            continue
                        if conn.execute(
                            'SELECT 1 FROM t3_auth_reconnects WHERE thread_id=? AND run_id=?',
                            (tid, rid),
                        ).fetchone():
                            continue
                        if conn.execute(
                            "SELECT 1 FROM t3_thread_alerts WHERE thread_id=? AND run_id=? AND alert_kind IN ('failure','validation_required','auth_failed')",
                            (tid, rid),
                        ).fetchone():
                            continue
                        if conn.execute(
                            "SELECT 1 FROM t3_thread_recoveries WHERE thread_id=? AND run_id=? AND incident_kind IN ('failure','auth_failed')",
                            (tid, rid),
                        ).fetchone():
                            continue
                        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='t3_quota_relays'").fetchone():
                            qrow = conn.execute(
                                'SELECT status FROM t3_quota_relays WHERE source_thread_id=? AND source_run_id=?',
                                (tid, rid),
                            ).fetchone()
                            if qrow and qrow['status'] in ('relayed', 'launching', 'exhausted_all'):
                                continue
                    info = t3_client.show_thread(root, tid, messages=16)
                    actual = info.get('thread') or {}
                    actual_rid = actual.get('latestRunId') or rid
                    rt = t3_client.inspect_thread_runtime(root, tid, run_id=actual_rid)
                    _handle_manual_failed_thread(root, project, th, info, rt, cfg, now_ts, auth_cutoff, alert_cutoff)
                except Exception as exc:
                    dispatch.log(root, '', 'thread_guard_failed_inspect_error', f'{tid} {exc}')

            elif status in _ACTIVE_STATUSES and stall_on:
                try:
                    with _db(root) as conn:
                        if _is_recovery_thread(conn, tid):
                            continue
                    _check_stalled_thread(root, project, th, cfg, now_ts, guard_enabled_ts)
                except Exception as exc:
                    dispatch.log(root, '', 'thread_guard_stall_error', f'{tid} {exc}')

    _telemetry(root)
