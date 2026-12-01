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
            "('thread_guard_meta','t3_auth_reconnects','t3_thread_alerts')"
        ).fetchone()[0]
        if tables != 3 or not conn.execute(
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
    return bool(
        meta.get('archived')
        or meta.get('archivedAt')
        or meta.get('deletedAt')
        or meta.get('parentThreadId')
        or meta.get('delegatedFrom')
        or meta.get('latestRunStopRequested')
        or (meta.get('lineage') or {}).get('parentThreadId')
    )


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


def _record_alert(root, tid, rid, kind, project_id, summary, body, *, title, now_ts=None):
    with _db(root, now_ts=now_ts) as conn:
        conn.execute('BEGIN IMMEDIATE')
        exists = conn.execute(
            'SELECT 1 FROM t3_thread_alerts WHERE thread_id=? AND run_id=? AND alert_kind=?',
            (tid, rid, kind),
        ).fetchone()
        if exists:
            return False
        stamp = _stamp(now_ts)
        conn.execute(
            'INSERT INTO t3_thread_alerts(thread_id,run_id,alert_kind,project_id,summary,notified,created,updated) '
            'VALUES(?,?,?,?,?,0,?,?)',
            (tid, rid, kind, project_id, summary[:360], stamp, stamp),
        )
    sent = _send_owner_alert(root, tid, body, title=title)
    if sent:
        with _db(root, now_ts=now_ts) as conn:
            conn.execute(
                'UPDATE t3_thread_alerts SET notified=1, updated=? WHERE thread_id=? AND run_id=? AND alert_kind=?',
                (_stamp(now_ts), tid, rid, kind),
            )
    return True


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
                recent_reconnects=[
                    dict(r) for r in conn.execute('SELECT * FROM t3_auth_reconnects ORDER BY id DESC LIMIT 15')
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


def _handle_manual_failed_thread(root, project, th, info, rt, cfg, now_ts, auth_cutoff, alert_cutoff):
    tid = th.get('threadId') or th.get('id')
    actual = info.get('thread') or {}
    rid = actual.get('latestRunId') or th.get('latestRunId') or ''
    if not rid or str(actual.get('status') or '').lower() not in ('failed', 'error'):
        return
    if _is_child_or_archived(actual) or actual.get('activeRunId') or rt.get('user_stopped'):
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
            if cfg.get('thread_failure_alert_enabled'):
                _record_alert(
                    root, tid, rid, 'auth_failed', project['project_id'],
                    auth_sig['matched_text'],
                    f'项目「{proj_title}」线程《{title}》401 自动重连已连续失败 {max_attempts} 次，已停止自动重试。\n'
                    f'原因：{auth_sig["matched_text"][:220]}\n引用本条回复可继续指挥该线程。',
                    title=f'重连超限·{title[:22]}',
                    now_ts=now_ts,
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
            if cfg.get('thread_failure_alert_enabled'):
                _record_alert(
                    root, tid, rid, 'auth_failed', project['project_id'],
                    str(exc),
                    f'项目「{proj_title}」线程《{title}》401 自动重连发送失败：{str(exc)[:200]}\n引用本条回复可继续指挥该线程。',
                    title=f'重连失败·{title[:22]}',
                    now_ts=now_ts,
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

    if cfg.get('thread_failure_alert_enabled'):
        if completed_ts is not None and completed_ts < alert_cutoff:
            return
        summary = _concise_error_summary(actual, rt, last_reply, actual.get('status'))
        _record_alert(
            root, tid, rid, 'failure', project['project_id'],
            summary,
            f'项目「{proj_title}」线程《{title}》异常终止。\n原因：{summary}\n引用本条回复即可直接向原线程续跑或调整。',
            title=f'任务中断·{title[:22]}',
            now_ts=now_ts,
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
    with _db(root) as conn:
        if conn.execute(
            "SELECT 1 FROM t3_thread_alerts WHERE thread_id=? AND run_id=? AND alert_kind='stall'",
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
    _record_alert(
        root,
        tid,
        rid,
        'stall',
        project['project_id'],
        f'stalled_{mins}m',
        f'项目「{proj_title}」线程《{title}》已连续约 {mins} 分钟无新进展（状态仍为 {fresh.get("status")}），疑似卡死。\n'
        f'引用本条回复可继续探测或重发指令。',
        title=f'疑似卡死·{title[:22]}',
        now_ts=now_ts,
    )


def sweep_all_threads(root, *, now=None):
    """Sweep all active T3 projects for 401 reconnects, non-quota failures, and stalled runs."""
    cfg = t3_client.load_config(root)
    auth_on = bool(cfg.get('auth_reconnect_enabled'))
    alert_on = bool(cfg.get('thread_failure_alert_enabled'))
    stall_on = bool(cfg.get('stall_watch_enabled'))
    if not (auth_on or alert_on or stall_on):
        return

    now_ts = time.time() if now is None else float(now)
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

            if status in ('failed', 'error') and (auth_on or alert_on):
                if not rid:
                    continue
                upd = dispatch._parse_iso_epoch(th.get('updatedAt'))
                if upd is not None and upd < min_cutoff:
                    continue
                try:
                    with _db(root) as conn:
                        if _owned_by_feiyu(conn, tid):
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
                    _check_stalled_thread(root, project, th, cfg, now_ts, guard_enabled_ts)
                except Exception as exc:
                    dispatch.log(root, '', 'thread_guard_stall_error', f'{tid} {exc}')

    _telemetry(root)
