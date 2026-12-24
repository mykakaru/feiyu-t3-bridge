"""Owner-private sticky active T3 thread / continuous chat ("切换对话 -> 免引用持续交流").

Allows the verified owner in private DM to list recent T3 threads, switch focus
into any thread (viewing recent context and auto-subscribing if active), send
plain follow-up messages without quoting, start new focused threads, interrupt
runs, and exit back to normal Feiyu task mode.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

import agent_relay
import antigravity_client
import business_queue as business
import engine_router
from identity import resolve
import model_catalog
import private_bot_control
import bridge_updater
import t3_client

wake_event = threading.Event()

WECOM_MARKDOWN_LIMIT = 20480
SAFE_CHUNK_BYTES = 18000
STALE_RUN_TIMEOUT_SECONDS = 45.0
SETTLE_DEBOUNCE_SECONDS = 2.0
PROGRESS_HEARTBEAT_SECONDS = 900.0
BRAND_NEW_IDLE_GRACE_SECONDS = 30.0
STREAM_MIN_INTERVAL_SECONDS = 3.0
STREAM_HEARTBEAT_BUCKET_SECONDS = 15.0
STREAM_MAX_DURATION_SECONDS = 540.0
TRANSIENT_ERRCODES = {-1, -2, -3, 429, 45009, 45011}

_ACTIVE_STATUSES = {'running', 'starting', 'preparing', 'queued'}
_TERMINAL_ERROR_STATUSES = {'failed', 'cancelled', 'interrupted', 'error'}

# --- Phone-friendly owner command patterns ---
_LIST_ARG_GROUP_RE = r'(?:(?:agy|t3|全部|all|[1-9]\d{0,2})(?:\s+(?:agy|t3|全部|all|[1-9]\d{0,2}))?)?'
_LIST_CMD_RE = re.compile(
    rf'^(?:'
    rf'【(?:对话|会话|列表|对话列表|会话列表)(?:\s*{_LIST_ARG_GROUP_RE})?】(?:\s*{_LIST_ARG_GROUP_RE})?'
    rf'|/(?:ls|list)(?:\s+{_LIST_ARG_GROUP_RE})?'
    rf')[。！!\s]*$',
    re.I,
)
_SWITCH_BRACKET_RE = re.compile(
    r'^【(?:切换?|进入|看)\s*([1-9]\d{0,2}|[A-Za-z0-9:._-]{8,})】$'
)
_SWITCH_SLASH_RE = re.compile(
    r'^/(?:use|switch|view)\s+([1-9]\d{0,2}|[A-Za-z0-9:._-]{8,})$',
    re.I,
)
_SWITCH_BARE_KAN_RE = re.compile(r'^看\s*([1-9]\d{0,2})$')
_SWITCH_BARE_QIE_RE = re.compile(r'^切(?:换)?\s*([1-9]\d{0,2}|[A-Za-z0-9:._-]{8,})$')

_LOG_ARGS_INNER_RE = r'(?:[1-9]\d?(?:\s*(?:完整|full))?|(?:完整|full)(?:\s*[1-9]\d?)?)'
_LOG_ARGS_SLASH_RE = r'(?:[1-9]\d?(?:\s+(?:完整|full))?|(?:完整|full)(?:\s+[1-9]\d?)?)'
_LOG_CMD_RE = re.compile(
    rf'^(?:【(?:记录|历史|上下文)(?:\s*{_LOG_ARGS_INNER_RE})?】(?:\s*{_LOG_ARGS_INNER_RE})?|/(?:log|history)(?:\s+{_LOG_ARGS_SLASH_RE})?)[。！!\s]*$',
    re.I,
)
_WHO_CMD_RE = re.compile(r'^(?:【(?:当前|当前对话)】|/who)[。！!\s]*$', re.I)
_STOP_CMD_RE = re.compile(r'^(?:【(?:停|停止|中断)】|/(?:stop|cancel))[。！!\s]*$', re.I)
_EXIT_CMD_RE = re.compile(r'^(?:【(?:退出|退出对话)】|/(?:exit|unfocus))[。！!\s]*$', re.I)
_HELP_CMD_RE = re.compile(r'^(?:【帮助】|/help)[。！!\s]*$', re.I)
_VERSION_CMD_RE = re.compile(r'^(?:【(?:桥版本|版本|当前版本)】|/(?:bridge-version|version|ver))[。！!\s]*$', re.I)
_UPDATE_CHECK_CMD_RE = re.compile(
    r'^(?:【(?:检查桥更新|检查更新)】|/update\s+(?:check|status))[。！!\s]*$',
    re.I,
)
_UPDATE_FORCE_CMD_RE = re.compile(
    r'^(?:【强制更新】|/update\s+force)[。！!\s]*$',
    re.I,
)
_UPDATE_APPLY_CMD_RE = re.compile(
    r'^(?:【(?:更新肥鱼桥|更新|更新版本)】|/update)[。！!\s]*$',
    re.I,
)
_STREAM_DEMO_CMD_RE = re.compile(
    r'^(?:【(?:测试流式|流式范例)】|测试流式|/(?:stream-demo|stream|demo))[。！!\s]*$',
    re.I,
)
_NEW_CMD_RE = re.compile(
    r'^(?:【(?:新对话|新开)(?:\s+(agy|t3))?】|新对话(?=$|[\s：:])|/new(?=$|\s))[\s：:]*(.*)$',
    re.I | re.S,
)


def install(c):
    cols = list(c.execute('PRAGMA table_info(focus_sessions)'))
    legacy = bool(cols and not any(col[1] == 'bot_channel' and col[5] for col in cols))
    session_schema = """CREATE TABLE IF NOT EXISTS focus_sessions(
        owner_chat TEXT NOT NULL,
        bot_channel TEXT NOT NULL,
        thread_id TEXT,
        thread_title TEXT,
        project_title TEXT,
        pending_new INTEGER NOT NULL DEFAULT 0,
        pending_new_spec_json TEXT,
        last_seen_run_id TEXT,
        updated_at REAL NOT NULL,
        PRIMARY KEY(bot_channel, owner_chat)
    )"""
    if legacy:
        c.execute('SAVEPOINT migrate_focus_sessions')
        try:
            c.execute('ALTER TABLE focus_sessions RENAME TO focus_sessions_legacy')
            c.execute(session_schema)
            new_columns = {row[1] for row in c.execute('PRAGMA table_info(focus_sessions)')}
            names = ','.join(col[1] for col in cols if col[1] in new_columns)
            c.execute(f'INSERT INTO focus_sessions({names}) SELECT {names} FROM focus_sessions_legacy')
            c.execute('DROP TABLE focus_sessions_legacy')
        except Exception:
            c.execute('ROLLBACK TO migrate_focus_sessions')
            raise
        finally:
            c.execute('RELEASE migrate_focus_sessions')
    else:
        c.execute(session_schema)
    c.execute("""CREATE TABLE IF NOT EXISTS focus_listings(
        owner_chat TEXT NOT NULL,
        slot INTEGER NOT NULL,
        thread_id TEXT NOT NULL,
        thread_title TEXT NOT NULL,
        project_title TEXT NOT NULL,
        listed_at REAL NOT NULL,
        PRIMARY KEY(owner_chat, slot)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS focus_commands(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat TEXT NOT NULL,
        bot_channel TEXT NOT NULL,
        action TEXT NOT NULL,
        arg TEXT,
        extra_json TEXT,
        msgid TEXT UNIQUE,
        state TEXT NOT NULL DEFAULT 'pending',
        created_at REAL NOT NULL,
        finished_at REAL,
        detail TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS focus_turns(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_chat TEXT NOT NULL,
        bot_channel TEXT NOT NULL,
        thread_id TEXT,
        thread_title TEXT,
        msgid TEXT UNIQUE,
        prompt TEXT,
        kind TEXT NOT NULL,
        start_spec_json TEXT,
        state TEXT NOT NULL DEFAULT 'queued',
        prev_run_id TEXT,
        prev_run_count INTEGER NOT NULL DEFAULT 0,
        target_run_id TEXT,
        settled_sig TEXT,
        settled_since REAL,
        last_progress_at REAL,
        reply_text TEXT,
        created_at REAL NOT NULL,
        sent_at REAL,
        finished_at REAL,
        error TEXT,
        stream_id TEXT,
        stream_started_at REAL,
        stream_last_push_at REAL,
        stream_last_sig TEXT,
        stream_closed INTEGER NOT NULL DEFAULT 0
    )""")
    existing_cols = {row[1] for row in c.execute('PRAGMA table_info(focus_turns)').fetchall()}
    for col_name, col_def in (
        ('t3_message_id', 'TEXT'),
        ('pending_baseline', 'INTEGER NOT NULL DEFAULT 0'),
        ('pending_notice_sig', 'TEXT'),
        ('stream_id', 'TEXT'),
        ('stream_started_at', 'REAL'),
        ('stream_last_push_at', 'REAL'),
        ('stream_last_sig', 'TEXT'),
        ('stream_closed', 'INTEGER NOT NULL DEFAULT 0'),
    ):
        if col_name not in existing_cols:
            c.execute(f'ALTER TABLE focus_turns ADD COLUMN {col_name} {col_def}')
    c.execute('CREATE INDEX IF NOT EXISTS focus_commands_state ON focus_commands(state, created_at)')
    c.execute('CREATE INDEX IF NOT EXISTS focus_turns_state ON focus_turns(state, created_at)')


def _is_owner_private(root, item):
    return (
        isinstance(item, dict)
        and item.get('chattype') == 'single'
        and bool(item.get('sender'))
        and item.get('sender') == item.get('chatid')
        and bool(resolve(root, item.get('sender'))['is_owner'])
    )


def is_focused(c, item, root=None):
    """Return True when the verified owner private chat is actively focused or awaiting /new."""
    if not isinstance(item, dict) or item.get('bot_channel') != 'private_bot':
        return False
    if item.get('chattype') != 'single' or not item.get('sender') or item.get('sender') != item.get('chatid'):
        return False
    if root is not None and not resolve(root, item.get('sender'))['is_owner']:
        return False
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='focus_sessions'").fetchone():
        return False
    row = c.execute(
        "SELECT thread_id, pending_new FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'",
        (item['chatid'],),
    ).fetchone()
    return bool(row and (row['thread_id'] or row['pending_new']))


def parse_command(text):
    """Parse phone-friendly focus commands. Returns (action, arg) or (None, None)."""
    s = (text or '').strip()
    if not s:
        return None, None

    m = _LIST_CMD_RE.fullmatch(s)
    if m:
        body_no_prefix = re.sub(
            r'^(?:【(?:对话|会话|列表|对话列表|会话列表)\s*|/(?:ls|list)\b)',
            '',
            s,
            flags=re.I,
        )
        body_no_prefix = body_no_prefix.replace('】', ' ')
        body_no_prefix = re.sub(r'[。！!]+$', '', body_no_prefix).strip()
        tokens = [t.lower() for t in body_no_prefix.split() if t]
        limit = 12
        eng = None
        for tok in tokens:
            if tok in ('agy', 't3'):
                eng = tok
            elif tok in ('全部', 'all'):
                limit = 25
            elif tok.isdigit():
                limit = max(1, min(25, int(tok)))
        return 'list', (f'{eng}:{limit}' if eng else str(limit))

    for rx in (_SWITCH_BRACKET_RE, _SWITCH_SLASH_RE, _SWITCH_BARE_KAN_RE, _SWITCH_BARE_QIE_RE):
        m = rx.fullmatch(s)
        if m:
            target = m.group(1).strip()
            if target.isdigit() and int(target) <= 0:
                return None, None
            return 'switch', target

    m = _LOG_CMD_RE.fullmatch(s)
    if m:
        is_full = bool(re.search(r'(?:完整|full)', s, re.I))
        cnt_m = re.search(r'([1-9]\d?)', s)
        cnt = max(1, min(16, int(cnt_m.group(1)))) if cnt_m else 4
        return 'log', (f'{cnt}:full' if is_full else str(cnt))

    if _WHO_CMD_RE.fullmatch(s):
        return 'who', ''

    if _STOP_CMD_RE.fullmatch(s):
        return 'stop', ''

    if _EXIT_CMD_RE.fullmatch(s):
        return 'exit', ''

    if _HELP_CMD_RE.fullmatch(s):
        return 'help', ''

    if _VERSION_CMD_RE.fullmatch(s):
        return 'version', ''

    if _UPDATE_CHECK_CMD_RE.fullmatch(s):
        return 'update', 'check'

    if _UPDATE_FORCE_CMD_RE.fullmatch(s):
        return 'update', 'force'

    if _UPDATE_APPLY_CMD_RE.fullmatch(s):
        return 'update', 'apply'

    if _STREAM_DEMO_CMD_RE.fullmatch(s):
        return 'stream_demo', ''

    m = _NEW_CMD_RE.fullmatch(s)
    if m:
        bracket_eng = (m.group(1) or '').strip().lower()
        rest = (m.group(2) or '').strip()
        if bracket_eng:
            combined = f'{bracket_eng} {rest}'.strip() if rest else bracket_eng
            return 'new', combined
        return 'new', rest

    return None, None


def _attachment_paths(item):
    paths = []
    for att in item.get('attachments') or []:
        if not isinstance(att, dict) or att.get('quoted'):
            continue
        p = att.get('local_path') or att.get('path')
        if p and (att.get('state') in (None, 'downloaded') or att.get('path')):
            paths.append(str(p))
    return paths


def _build_prompt(text, item):
    parts = []
    quotes = [q.strip() for q in (item.get('quotes') or []) if isinstance(q, str) and q.strip()]
    if quotes:
        quoted_lines = []
        for q in quotes:
            for line in q.splitlines():
                quoted_lines.append(f'> {line}')
        parts.append('[引用上下文]\n' + '\n'.join(quoted_lines))
    body = (text or '').strip()
    if body:
        parts.append(body)
    att_paths = _attachment_paths(item)
    if att_paths:
        parts.append('[附件]\n' + '\n'.join(f'- {p}' for p in att_paths))
    return '\n\n'.join(parts).strip()


_NEW_ENGINE_PREFIX_RE = re.compile(r'^(agy|t3)(?:$|[\s：:]+([\s\S]*))$', re.I)


def _parse_new_engine_and_prompt(arg):
    raw = str(arg or '').strip()
    if not raw:
        return None, ''
    m = _NEW_ENGINE_PREFIX_RE.fullmatch(raw)
    if m:
        return m.group(1).lower(), (m.group(2) or '').strip()
    return None, raw


def intake_command(c, root, item, epoch, bot_channel='private_bot'):
    """Consume an owner-private focus command when no quote is attached."""
    if bot_channel != 'private_bot' or item.get('bot_channel', bot_channel) != 'private_bot' or item.get('quotes') or not _is_owner_private(root, item):
        return False
    if item.get('quotes'):
        return False
    text = (item.get('direct') or '').strip()
    action, arg = parse_command(text)
    if not action:
        return False

    install(c)
    now = float(epoch) if epoch is not None else time.time()
    owner_chat = item['chatid']
    msgid = item.get('msgid')
    channel = bot_channel or item.get('bot_channel') or 'private_bot'

    if action == 'new':
        engine_hint, clean_arg = _parse_new_engine_and_prompt(arg)
        if not clean_arg and not _attachment_paths(item):
            pending_spec_json = json.dumps({'engine': engine_hint}) if engine_hint else None
            cur = c.execute(
                """INSERT OR IGNORE INTO focus_commands(
                       owner_chat, bot_channel, action, arg, msgid, state, created_at
                   ) VALUES(?, ?, 'new_ready', ?, ?, 'pending', ?)""",
                (owner_chat, channel, engine_hint or '', msgid, now),
            )
            if cur.rowcount > 0:
                c.execute(
                    """INSERT INTO focus_sessions(
                           owner_chat, bot_channel, thread_id, thread_title, project_title,
                           pending_new, pending_new_spec_json, last_seen_run_id, updated_at
                       ) VALUES(?, ?, NULL, NULL, NULL, 1, ?, NULL, ?)
                       ON CONFLICT(bot_channel, owner_chat) DO UPDATE SET
                           bot_channel=excluded.bot_channel,
                           thread_id=NULL,
                           thread_title=NULL,
                           project_title=NULL,
                           pending_new=1,
                           pending_new_spec_json=excluded.pending_new_spec_json,
                           last_seen_run_id=NULL,
                           updated_at=excluded.updated_at""",
                    (owner_chat, channel, pending_spec_json, now),
                )
        else:
            prompt = _build_prompt(clean_arg, {'attachments': item.get('attachments') or []})
            start_spec_json = json.dumps({'engine': engine_hint}) if engine_hint else None
            cur = c.execute(
                """INSERT OR IGNORE INTO focus_turns(
                       owner_chat, bot_channel, thread_id, thread_title, msgid, prompt,
                       kind, start_spec_json, state, created_at
                   ) VALUES(?, ?, NULL, NULL, ?, ?, 'start', ?, 'queued', ?)""",
                (owner_chat, channel, msgid, prompt, start_spec_json, now),
            )
            if cur.rowcount > 0:
                c.execute(
                    "UPDATE focus_sessions SET pending_new=0, pending_new_spec_json=NULL, updated_at=? WHERE owner_chat=? AND bot_channel='private_bot'",
                    (now, owner_chat),
                )
    else:
        c.execute(
            """INSERT OR IGNORE INTO focus_commands(
                   owner_chat, bot_channel, action, arg, msgid, state, created_at
               ) VALUES(?, ?, ?, ?, ?, 'pending', ?)""",
            (owner_chat, channel, action, arg, msgid, now),
        )

    wake_event.set()
    return True


def intake_focused_message(c, root, row, item, epoch, bot_channel='private_bot'):
    """Route plain owner-private messages to the active focused T3 thread (or pending /new)."""
    if bot_channel != 'private_bot' or item.get('bot_channel', bot_channel) != 'private_bot' or item.get('quotes') or not _is_owner_private(root, item):
        return False
    install(c)
    owner_chat = item['chatid']
    sess = c.execute(
        "SELECT * FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'",
        (owner_chat,),
    ).fetchone()
    if not sess or (not sess['thread_id'] and not sess['pending_new']):
        return False

    text = (item.get('direct') or '').strip()
    if text and agent_relay.FORCE_NEW_TASK_RE.match(text):
        return False

    now = float(epoch) if epoch is not None else time.time()
    ttl = t3_client.load_config(root).get('focus_idle_ttl_seconds', 2700)
    if ttl > 0 and now - sess['updated_at'] > ttl and not c.execute(
        "SELECT 1 FROM focus_turns WHERE bot_channel=? AND owner_chat=? AND state IN ('queued','waiting')",
        (bot_channel, owner_chat),
    ).fetchone():
        c.execute("UPDATE focus_sessions SET thread_id=NULL, pending_new=0, pending_new_spec_json=NULL "
                  "WHERE bot_channel=? AND owner_chat=?", (bot_channel, owner_chat))
        c.execute("INSERT OR IGNORE INTO focus_commands(owner_chat,bot_channel,action,arg,msgid,created_at) "
                  "VALUES(?,?,'notice',?,?,?)", (owner_chat, bot_channel,
                  f'ℹ️ 距上次专注对话已超 {ttl / 60:g} 分钟，已自动退出聚焦并按常规事项派单。',
                  'ttl:' + str(item['msgid']), now))
        wake_event.set()
        return False
    c.execute('UPDATE focus_sessions SET updated_at=? WHERE bot_channel=? AND owner_chat=?',
              (now, bot_channel, owner_chat))
    prompt = _build_prompt(text, item)
    if not prompt:
        return False

    now = float(epoch) if epoch is not None else time.time()
    msgid = item.get('msgid')
    channel = bot_channel or item.get('bot_channel') or sess['bot_channel'] or 'private_bot'

    if sess['pending_new']:
        start_spec_json = sess['pending_new_spec_json'] if 'pending_new_spec_json' in sess.keys() else None
        cur = c.execute(
            """INSERT OR IGNORE INTO focus_turns(
                   owner_chat, bot_channel, thread_id, thread_title, msgid, prompt,
                   kind, start_spec_json, state, created_at
               ) VALUES(?, ?, NULL, NULL, ?, ?, 'start', ?, 'queued', ?)""",
            (owner_chat, channel, msgid, prompt, start_spec_json, now),
        )
        if cur.rowcount > 0:
            c.execute(
                "UPDATE focus_sessions SET pending_new=0, pending_new_spec_json=NULL, updated_at=? WHERE owner_chat=? AND bot_channel='private_bot'",
                (now, owner_chat),
            )
    else:
        c.execute(
            """INSERT OR IGNORE INTO focus_turns(
                   owner_chat, bot_channel, thread_id, thread_title, msgid, prompt,
                   kind, state, created_at
               ) VALUES(?, ?, ?, ?, ?, ?, 'send', 'queued', ?)""",
            (owner_chat, channel, sess['thread_id'], sess['thread_title'], msgid, prompt, now),
        )

    wake_event.set()
    return True


def list_recent_threads(root, limit=12, *, engine_filter=None):
    """Query T3 and/or Antigravity recent top-level non-archived threads."""
    return engine_router.list_recent_threads(root, limit=limit, engine_filter=engine_filter)


def _parse_iso_epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def format_relative_age(updated_at, *, now=None):
    ts = _parse_iso_epoch(updated_at)
    if ts is None:
        return '未知时间'
    now_ts = time.time() if now is None else float(now)
    diff = max(0.0, now_ts - ts)
    if diff < 60:
        return '刚刚'
    if diff < 3600:
        return f'{int(diff // 60)}分钟前'
    if diff < 86400:
        return f'{int(diff // 3600)}小时前'
    return f'{int(diff // 86400)}天前'


def _status_badge(status, has_pending=False):
    st = str(status or '').lower()
    if st in _ACTIVE_STATUSES:
        return '⏳ 运行中'
    if st in _TERMINAL_ERROR_STATUSES:
        return '⚠️ 异常'
    if has_pending:
        return '❓ 待确认'
    return '✅ 空闲'


def _split_utf8_pieces(text, max_bytes):
    if len(text.encode('utf-8')) <= max_bytes:
        return [text]
    pieces = []
    cur = []
    cur_bytes = 0
    for ch in text:
        cb = len(ch.encode('utf-8'))
        if cur and cur_bytes + cb > max_bytes:
            pieces.append(''.join(cur))
            cur = [ch]
            cur_bytes = cb
        else:
            cur.append(ch)
            cur_bytes += cb
    if cur:
        pieces.append(''.join(cur))
    return pieces


def chunk_markdown(text, max_bytes=SAFE_CHUNK_BYTES):
    """Split markdown into UTF-8 chunks <= max_bytes, appending segment footers when >1 chunk."""
    raw = str(text or '')
    limit = min(int(max_bytes), WECOM_MARKDOWN_LIMIT - 128)
    if len(raw.encode('utf-8')) <= limit:
        return [raw]

    atoms = []
    paragraphs = raw.split('\n\n')
    for p_idx, para in enumerate(paragraphs):
        if p_idx > 0:
            atoms.append('\n\n')
        if len(para.encode('utf-8')) <= limit:
            atoms.append(para)
        else:
            lines = para.split('\n')
            for l_idx, line in enumerate(lines):
                if l_idx > 0:
                    atoms.append('\n')
                if len(line.encode('utf-8')) <= limit:
                    atoms.append(line)
                else:
                    atoms.extend(_split_utf8_pieces(line, limit))

    chunks = []
    buf = ''
    for atom in atoms:
        if not atom:
            continue
        candidate = buf + atom
        if len(candidate.encode('utf-8')) <= limit:
            buf = candidate
            continue
        if buf:
            cleaned = buf.strip('\n')
            if cleaned:
                chunks.append(cleaned)
            buf = '' if atom in ('\n', '\n\n') else atom
        else:
            buf = atom
    if buf.strip('\n'):
        chunks.append(buf.strip('\n'))
    if not chunks:
        chunks = [raw]

    if len(chunks) == 1:
        return chunks
    total = len(chunks)
    return [f'{chunk}\n\n（第 {idx}/{total} 段）' for idx, chunk in enumerate(chunks, 1)]


def _is_ok_res(res):
    return isinstance(res, dict) and (
        res.get('success') is not False and res.get('errcode', 0) == 0
        and (res.get('success') is True or 'errcode' in res)
    )


def _send_markdown_chunk_with_retry(root, chatid, chunk):
    last_res = {'success': False, 'errcode': -1}
    for attempt in range(3):
        try:
            res = private_bot_control.send_markdown(root, chatid, chunk)
        except Exception as exc:
            res = {'success': False, 'errcode': -1, 'errmsg': f'{type(exc).__name__}:{exc}'}
        last_res = res if isinstance(res, dict) else {'success': False, 'errcode': -1, 'errmsg': str(res)}
        if _is_ok_res(last_res):
            return last_res
        if last_res.get('errcode') in TRANSIENT_ERRCODES and attempt < 2:
            time.sleep(0.5 * (attempt + 1))
            continue
        break
    return last_res


def _send_chunks_active(root, owner_chat, chunks):
    for chunk in chunks:
        res = _send_markdown_chunk_with_retry(root, owner_chat, chunk)
        if not _is_ok_res(res):
            return False
    return True


def send_markdown_chunked(root, chatid, text):
    chunks = chunk_markdown(text, max_bytes=SAFE_CHUNK_BYTES)
    last_res = {'success': True, 'errcode': 0}
    for chunk in chunks:
        last_res = _send_markdown_chunk_with_retry(root, chatid, chunk)
        if not _is_ok_res(last_res):
            break
    return last_res


def _send_stream_once(root, msgid, stream_id, content, *, finish=False, feedback=None):
    try:
        res = private_bot_control.send_stream(
            root, msgid, stream_id, content, finish=finish, feedback=feedback,
        )
    except Exception as exc:
        res = {'success': False, 'errcode': -1, 'errmsg': f'{type(exc).__name__}:{exc}'}
    return res if isinstance(res, dict) else {'success': False, 'errcode': -1, 'errmsg': str(res)}


def _send_stream_with_retry(root, msgid, stream_id, content, *, finish=False, feedback=None):
    last_res = {'success': False, 'errcode': -1}
    for attempt in range(3):
        last_res = _send_stream_once(
            root, msgid, stream_id, content, finish=finish, feedback=feedback,
        )
        if _is_ok_res(last_res):
            return last_res
        if last_res.get('errcode') in TRANSIENT_ERRCODES and attempt < 2:
            time.sleep(0.5 * (attempt + 1))
            continue
        break
    return last_res


def _deliver_turn_result(root, turn, text):
    title = str(turn['thread_title'] or turn['thread_id'] or '新对话')[:48]
    text += f'\n\n—— 🎯 聚焦：{title}（/exit 退出 · 新开：另起）'
    chunks = chunk_markdown(text, max_bytes=SAFE_CHUNK_BYTES)
    if turn['stream_id'] and not turn['stream_closed'] and turn['msgid']:
        res = _send_stream_with_retry(
            root, turn['msgid'], turn['stream_id'], chunks[0], finish=True,
        )
        with business.db(root, True) as c:
            c.execute('UPDATE focus_turns SET stream_closed=1 WHERE id=?', (turn['id'],))
        if _is_ok_res(res):
            if len(chunks) > 1:
                return _send_chunks_active(root, turn['owner_chat'], chunks[1:])
            return True
        fallback_res = send_markdown_chunked(root, turn['owner_chat'], text)
        return _is_ok_res(fallback_res)
    res = send_markdown_chunked(root, turn['owner_chat'], text)
    return _is_ok_res(res)


def _send_template_card_with_retry(root, chatid, template_card):
    last_res = {'success': False, 'errcode': -1}
    for attempt in range(3):
        try:
            res = private_bot_control.send_template_card(root, chatid, template_card)
        except Exception as exc:
            res = {'success': False, 'errcode': -1, 'errmsg': f'{type(exc).__name__}:{exc}'}
        last_res = res if isinstance(res, dict) else {'success': False, 'errcode': -1, 'errmsg': str(res)}
        errcode = last_res.get('errcode')
        if last_res.get('success') is True or (errcode == 0 and last_res.get('success') is not False):
            return last_res
        if errcode in TRANSIENT_ERRCODES and attempt < 2:
            time.sleep(0.5 * (attempt + 1))
            continue
        break
    return last_res


_dedupe_turn_messages = engine_router.dedupe_turn_messages
_strip_protocol_noise = engine_router.strip_protocol_noise
_compact_history_text = engine_router.compact_history_text
_format_recent_messages = engine_router.format_recent_messages
_trim_text = engine_router._trim_text
_msg_run_id = engine_router._msg_run_id


def _lookup_project_title(root, project_id):
    if not project_id:
        return ''
    try:
        if engine_router.is_agy_project(project_id):
            projects = engine_router.list_active_projects(root, engine_filter='agy')
        else:
            projects = t3_client.list_active_projects(root)
        for proj in (projects or []):
            if proj.get('project_id') == project_id:
                return (proj.get('title') or '').strip()
    except Exception:
        pass
    return ''


def read_live_run_progress(root, thread_id, run_id=None, *, after_ordinal=None):
    """Read-only extraction of live run progress for T3 or Antigravity threads."""
    if after_ordinal is not None:
        return engine_router.read_live_run_progress(root, thread_id, run_id, after_ordinal=after_ordinal)
    return engine_router.read_live_run_progress(root, thread_id, run_id)


format_live_progress = engine_router.format_live_progress
_format_elapsed = engine_router._format_elapsed


def _extract_run_reply(info, target_run):
    messages = info.get('messages') if isinstance(info, dict) and isinstance(info.get('messages'), list) else []
    for m in reversed(messages):
        if not isinstance(m, dict) or (target_run and _msg_run_id(m) != target_run):
            continue
        if m.get('role') == 'user':
            break
        if m.get('role') == 'assistant' and m.get('phase') != 'commentary' and not m.get('streaming'):
            txt = m.get('text')
            if isinstance(txt, str) and txt.strip():
                return txt.strip()
    return ''


def _t3_turn_window(root, tid, run_id, message_id=None):
    """Use T3's ordered items to separate consecutive prompts within one run."""
    if engine_router.is_agy_thread(tid) or not (message_id or run_id):
        return None
    try:
        with closing(t3_client._projection(root)) as conn:
            if message_id:
                row = conn.execute(
                    """SELECT run_id FROM orchestration_v2_projection_messages
                       WHERE thread_id=? AND message_id=? AND role='user'""",
                    (tid, message_id),
                ).fetchone()
                if not row or not row[0]:
                    return {'ready': False}
                run_id = row[0]
            run = conn.execute(
                'SELECT status FROM orchestration_v2_projection_runs WHERE thread_id=? AND run_id=?',
                (tid, run_id),
            ).fetchone()
            rows = conn.execute(
                """SELECT ordinal, type, status, payload_json FROM orchestration_v2_projection_turn_items
                   WHERE thread_id=? AND run_id=? AND type IN
                   ('user_message','assistant_message','user_input_request','approval_request')
                   ORDER BY ordinal""",
                (tid, run_id),
            ).fetchall()
    except (OSError, sqlite3.Error):
        # Never downgrade an ID-bound send to an unscoped reply on a transient read error.
        return {'ready': False} if message_id else None

    anchor = None
    reply = ''
    requests = []
    for ordinal, kind, state, raw in rows:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if kind == 'user_message':
            if message_id and data.get('messageId') != message_id:
                if anchor is not None:
                    return {'ready': True, 'run_id': run_id, 'superseded': True}
                continue
            anchor = ordinal
            reply = ''
            requests = []
        elif anchor is not None:
            if kind == 'assistant_message':
                if (state == 'completed' and not data.get('streaming')
                        and data.get('phase') != 'commentary' and data.get('text')):
                    reply = str(data['text']).strip()
            elif state in ('waiting', 'pending'):
                requests.append(data)
    if anchor is None:
        return {'ready': False} if message_id else None
    return dict(ready=True, run_id=run_id, status=run[0] if run else None,
                ordinal=anchor, reply=reply, requests=requests)


def _notify_pending(root, turn, title, requests, count, fallback=''):
    """A question is a non-terminal notification, even when T3 is still running."""
    questions = []
    for request in requests:
        for q in request.get('questions') or []:
            if isinstance(q, dict) and q.get('question'):
                choices = [str(o['label']) for o in q.get('options') or [] if isinstance(o, dict) and o.get('label')]
                questions.append(str(q['question']) + ('（' + ' / '.join(choices) + '）' if choices else ''))
    ids = [r.get('requestId') or r.get('id') for r in requests]
    sig = hashlib.sha256(json.dumps(ids or count).encode()).hexdigest()[:16]
    if sig == turn['pending_notice_sig']:
        return
    detail = '\n'.join(questions) or fallback or '请在 T3 查看并处理本轮待确认请求。'
    body = f'❓ **「{title}」等待你的回复/确认：**\n\n{detail}'
    if _is_ok_res(send_markdown_chunked(root, turn['owner_chat'], body)):
        with business.db(root, True) as c:
            c.execute('UPDATE focus_turns SET pending_notice_sig=? WHERE id=?', (sig, turn['id']))


def _finish_merged_turn(root, turn, now):
    # Only the latest prompt owns the shared run's final answer.
    if turn['stream_id'] and not turn['stream_closed'] and turn['msgid']:
        _send_stream_with_retry(root, turn['msgid'], turn['stream_id'],
                                '已收到后续消息，本轮进度和答复合并到最新一条。', finish=True)
    with business.db(root, True) as c:
        c.execute("UPDATE focus_turns SET state='merged', stream_closed=1, finished_at=? WHERE id=?",
                  (now, turn['id']))


def _derive_thread_title(prompt):
    for line in (prompt or '').splitlines():
        cleaned = ' '.join(line.split()).strip()
        if cleaned:
            return cleaned[:40]
    return '新对话'


def _resolve_start_model(root, prompt, start_spec=None):
    cfg = t3_client.load_config(root) or {}
    esc = cfg.get('escalation_model') or {}
    spec_dict = start_spec if isinstance(start_spec, dict) else {}
    provider = str(spec_dict.get('provider') or esc.get('provider') or 'antigravity').strip()
    model = str(spec_dict.get('model') or esc.get('model') or 'gemini-4-neon').strip()
    if 'effort' in spec_dict:
        effort = str(spec_dict.get('effort') or '').strip()
    else:
        effort = str(esc.get('effort') or 'high').strip()
    project_id = str(spec_dict.get('project_id') or cfg.get('t3_project_id') or '').strip()
    if not project_id:
        projects = t3_client.list_active_projects(root)
        if projects:
            project_id = projects[0].get('project_id') or ''

    raw_prompt = (prompt or '').strip()
    tag_matches = model_catalog.TAG_SPEC.findall(raw_prompt)
    clean_prompt = model_catalog.TAG_SPEC.sub('', raw_prompt).strip()
    options = {}

    if tag_matches:
        raw_spec = tag_matches[-1].strip()
        try:
            spec = model_catalog.resolve_spec(root, raw_spec)
            provider = spec['provider']
            model = spec['model']
            options = dict(spec.get('options') or {})
        except model_catalog.UnavailableChoice as exc:
            catalog = (t3_client.live_catalog(root) or {}).get('models') or []
            if catalog:
                return project_id, provider, model, options, clean_prompt, str(exc)
            parsed = model_catalog._normalize_spec(raw_spec)
            if not parsed:
                return project_id, provider, model, options, clean_prompt, str(exc)
            model = parsed['model_id']
            provider = 'antigravity' if model.startswith(('gemini', 'claude')) else 'codex'
            effort = parsed.get('effort')
            extra = {'serviceTier': parsed['service_tier']} if parsed.get('service_tier') else None
            try:
                options = t3_client.resolve_model_options(root, provider, model, effort, extra)
            except ValueError:
                options = extra or {}
    else:
        eff_arg = None if (not effort or effort == 'default') else effort
        try:
            options = t3_client.resolve_model_options(root, provider, model, eff_arg)
        except ValueError:
            options = {}
            cat_models = (t3_client.live_catalog(root) or {}).get('models') or []
            entry = next(
                (r for r in cat_models if isinstance(r, dict) and r.get('provider') == provider and r.get('id') == model),
                None,
            )
            supported_efforts = [e for e in (entry.get('efforts') or []) if isinstance(e, str) and e] if entry else []
            if supported_efforts and 'high' in supported_efforts:
                try:
                    options = t3_client.resolve_model_options(root, provider, model, 'high')
                except ValueError:
                    options = {}

    return project_id, provider, model, options, clean_prompt, None


def _upsert_focus_session(c, owner_chat, bot_channel, thread_id, thread_title, project_title, last_seen_run_id, now):
    c.execute(
        """INSERT INTO focus_sessions(
               owner_chat, bot_channel, thread_id, thread_title, project_title,
               pending_new, pending_new_spec_json, last_seen_run_id, updated_at
           ) VALUES(?, ?, ?, ?, ?, 0, NULL, ?, ?)
           ON CONFLICT(bot_channel, owner_chat) DO UPDATE SET
               bot_channel=excluded.bot_channel,
               thread_id=excluded.thread_id,
               thread_title=excluded.thread_title,
               project_title=excluded.project_title,
               pending_new=0,
               pending_new_spec_json=NULL,
               last_seen_run_id=excluded.last_seen_run_id,
               updated_at=excluded.updated_at""",
        (owner_chat, bot_channel, thread_id, thread_title, project_title, last_seen_run_id, now),
    )


_LEGACY_TITLE_PREFIX_RE = re.compile(r'^\s*肥鱼〔[0-9a-fA-F]+〕\s*[·•]\s*')


def _clean_display_title(title):
    s = _LEGACY_TITLE_PREFIX_RE.sub('', str(title or ''))
    return ' '.join(s.split()).strip()


def _parse_list_arg(arg):
    raw = str(arg or '').strip().lower()
    engine_filter = None
    if ':' in raw:
        maybe_eng, maybe_lim = raw.split(':', 1)
        if maybe_eng in ('agy', 't3'):
            engine_filter = maybe_eng
            raw = maybe_lim
    try:
        limit = max(1, min(20, int(raw or 12)))
    except ValueError:
        limit = 12
    return engine_filter, limit


def _build_list_vote_card(threads, current_tid, now, *, show_engine_prefix=False, engine_filter=None):
    card_threads = list(threads[:20])
    has_current = any(item['thread_id'] == current_tid for item in card_threads)
    option_list = []
    used_ids = set()
    max_title_len = 22 if show_engine_prefix else 28
    for slot, item in enumerate(card_threads, 1):
        clean_t = (_clean_display_title(item['title']) or str(item['thread_id']))[:max_title_len]
        age = format_relative_age(item['updated_at'], now=now)
        st = (
            '运行中' if item['status'] in _ACTIVE_STATUSES
            else ('待确认' if item['has_pending']
                  else ('异常' if item['status'] in _TERMINAL_ERROR_STATUSES else '空闲'))
        )
        cur_tag = '[当前] ' if item['thread_id'] == current_tid else ''
        eng_tag = (
            f"{engine_router.engine_badge(item.get('engine') or item.get('thread_id'))} "
            if show_engine_prefix else ''
        )
        label = f'{slot}. {cur_tag}{eng_tag}{clean_t}（{st}·{age}）'
        raw_tid = str(item['thread_id'] or '')
        opt_id = raw_tid if (re.fullmatch(r'[A-Za-z0-9_.-]{1,120}', raw_tid) and raw_tid not in used_ids) else f'listing_{int(now * 1000)}_{slot}'
        while opt_id in used_ids:
            opt_id = f'{opt_id}_{slot}'
        used_ids.add(opt_id)
        is_checked = (item['thread_id'] == current_tid) if has_current else (slot == 1)
        option_list.append({
            'id': opt_id,
            'text': label,
            'is_checked': is_checked,
        })
    if engine_filter == 'agy':
        main_title = f'选择要切入的 Antigravity 对话（共 {len(card_threads)} 条）'
    elif show_engine_prefix:
        main_title = f'选择要切入的对话（T3 + AGY，共 {len(card_threads)} 条）'
    else:
        main_title = f'选择要切入的 T3 对话（共 {len(card_threads)} 条）'
    return {
        'card_type': 'vote_interaction',
        'task_id': f'focus_ls_{int(now * 1000)}_{secrets.token_hex(4)}',
        'main_title': {'title': main_title},
        'checkbox': {
            'question_key': 'focus_pick_thread',
            'mode': 0,
            'option_list': option_list,
        },
        'submit_button': {
            'text': '切入所选对话',
            'key': 'focus_switch_thread',
        },
    }


def _handle_list_command(root, cmd):
    owner_chat = cmd['owner_chat']
    engine_filter, limit = _parse_list_arg(cmd['arg'])

    if engine_filter == 'agy':
        agy_ok, agy_reason = engine_router.antigravity_available(root)
        if not agy_ok:
            send_markdown_chunked(
                root,
                owner_chat,
                f'⚠️ Antigravity 桌面端 / Sidecar 当前未在线（{agy_reason}），请确认 Antigravity 桌面端已启动且 Sidecar 已连接。',
            )
            return 'listed:agy_offline'

    threads = list_recent_threads(root, limit=limit, engine_filter=engine_filter)
    now = time.time()
    with business.db(root, True) as c:
        c.execute('DELETE FROM focus_listings WHERE owner_chat=?', (owner_chat,))
        for slot, item in enumerate(threads, 1):
            c.execute(
                """INSERT INTO focus_listings(owner_chat, slot, thread_id, thread_title, project_title, listed_at)
                   VALUES(?, ?, ?, ?, ?, ?)""",
                (owner_chat, slot, item['thread_id'], item['title'], item['project_title'], now),
            )
        sess = c.execute("SELECT thread_id FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'", (owner_chat,)).fetchone()
        current_tid = sess['thread_id'] if sess else None

    has_agy = any(
        (t.get('engine') == 'agy' or engine_router.is_agy_thread(t.get('thread_id')))
        for t in threads
    )
    show_engine_prefix = has_agy or (engine_filter == 'agy')

    if threads and cmd['bot_channel'] == 'private_bot':
        card = _build_list_vote_card(
            threads,
            current_tid,
            now,
            show_engine_prefix=show_engine_prefix,
            engine_filter=engine_filter,
        )
        import interactive_cards as cards
        listing = {opt['id']: t['thread_id'] for opt, t in zip(card['checkbox']['option_list'], threads)}
        card_res = cards.offer(root, 'focus_list', 'private_bot', owner_chat, card['task_id'], card, {'listing': listing})
        errcode = card_res.get('errcode')
        if card_res.get('success') is True or (errcode == 0 and card_res.get('success') is not False):
            return f'listed_card:{len(threads)}'
        logging.warning('focus_chat send_template_card failed, falling back to markdown: %s', card_res)

    if not threads:
        if engine_filter == 'agy':
            body = '📋 暂无可切换的 Antigravity 对话。发送 `/new agy 你的问题` 可新开对话。'
        else:
            body = '📋 暂无可切换的 T3 对话。发送 `/new 你的问题` 可新开对话。'
    else:
        if engine_filter == 'agy':
            header = f'📋 **最近 Antigravity 对话**（共 {len(threads)} 条）'
        elif show_engine_prefix:
            header = f'📋 **最近对话（T3 + Antigravity）**（共 {len(threads)} 条）'
        else:
            header = f'📋 **最近 T3 对话**（共 {len(threads)} 条）'
        lines = [header]
        for slot, item in enumerate(threads, 1):
            badge = _status_badge(item['status'], item['has_pending'])
            age = format_relative_age(item['updated_at'], now=now)
            marker = '👉 [当前] ' if item['thread_id'] == current_tid else ''
            eng_tag = (
                f"{engine_router.engine_badge(item.get('engine') or item.get('thread_id'))} "
                if show_engine_prefix else ''
            )
            title_s = ' '.join(item['title'].split())[:60]
            proj_s = ' '.join(item['project_title'].split())[:30]
            lines.append(f'\n**{slot}.** {marker}{eng_tag}**{title_s}**\n   {badge} · {proj_s} · {age}')
        body = '\n'.join(lines)

    send_markdown_chunked(root, owner_chat, body)
    return f'listed:{len(threads)}'


def _resolve_switch_target(root, owner_chat, arg):
    target = (arg or '').strip()
    if target.isdigit():
        slot = int(target)
        with business.db(root) as c:
            row = c.execute(
                'SELECT thread_id, thread_title, project_title FROM focus_listings WHERE owner_chat=? AND slot=?',
                (owner_chat, slot),
            ).fetchone()
        if row:
            return row['thread_id'], row['thread_title'], row['project_title'], None

        threads = list_recent_threads(root, limit=25)
        now = time.time()
        with business.db(root, True) as c:
            c.execute('DELETE FROM focus_listings WHERE owner_chat=?', (owner_chat,))
            for idx, item in enumerate(threads, 1):
                c.execute(
                    """INSERT INTO focus_listings(owner_chat, slot, thread_id, thread_title, project_title, listed_at)
                       VALUES(?, ?, ?, ?, ?, ?)""",
                    (owner_chat, idx, item['thread_id'], item['title'], item['project_title'], now),
                )
        for idx, item in enumerate(threads, 1):
            if idx == slot:
                return item['thread_id'], item['title'], item['project_title'], None
        return None, '', '', f'未找到序号 {slot} 对应的对话（当前共 {len(threads)} 条），请先发 `【对话】` 查看列表。'

    threads = list_recent_threads(root, limit=50)
    low = target.lower()
    exact = [t for t in threads if t['thread_id'].lower() == low]
    if len(exact) == 1:
        t = exact[0]
        return t['thread_id'], t['title'], t['project_title'], None

    prefixed = [t for t in threads if t['thread_id'].lower().startswith(low)]
    if not prefixed:
        with business.db(root) as c:
            for r in c.execute('SELECT thread_id, thread_title, project_title FROM focus_listings WHERE owner_chat=?', (owner_chat,)):
                if r['thread_id'].lower() == low or r['thread_id'].lower().startswith(low):
                    return r['thread_id'], r['thread_title'], r['project_title'], None
        return target, '', '', None
    if len(prefixed) == 1:
        t = prefixed[0]
        return t['thread_id'], t['title'], t['project_title'], None
    return None, '', '', f'前缀 `{target}` 匹配到 {len(prefixed)} 个对话，请使用序号或更完整 ID。'


def _handle_switch_command(root, cmd):
    owner_chat = cmd['owner_chat']
    channel = cmd['bot_channel']
    tid, listed_title, listed_proj, err = _resolve_switch_target(root, owner_chat, cmd['arg'])
    if err or not tid:
        send_markdown_chunked(root, owner_chat, f'⚠️ {err or "未指定目标对话。"}')
        return 'switch_not_found'

    try:
        info = engine_router.show_thread(root, tid, messages=12, timeout=20)
    except Exception as exc:
        send_markdown_chunked(root, owner_chat, f'⚠️ 无法读取对话 `{tid}`：{exc}')
        return f'switch_show_error:{type(exc).__name__}'

    th = info.get('thread') if isinstance(info, dict) else None
    if not isinstance(th, dict):
        send_markdown_chunked(root, owner_chat, f'⚠️ 对话 `{tid}` 不存在或无有效状态。')
        return 'switch_missing_thread'
    if th.get('archived') or th.get('archivedAt') or th.get('deletedAt'):
        send_markdown_chunked(root, owner_chat, f'⚠️ 对话 `{tid}` 已归档或删除。')
        return 'switch_archived'

    title = (th.get('title') or listed_title or tid).strip()
    project_title = listed_proj or th.get('projectTitle') or _lookup_project_title(root, th.get('projectId')) or ''
    status = str(th.get('status') or 'idle').lower()
    latest_run = th.get('latestRunId')
    active_run = th.get('activeRunId')
    pending_req = int(th.get('pendingRequestCount') or 0)
    is_active = status in _ACTIVE_STATUSES or bool(active_run)
    window = _t3_turn_window(root, tid, active_run or latest_run)
    if window:
        pending_req = len(window['requests'])
    now = time.time()

    with business.db(root, True) as c:
        _upsert_focus_session(c, owner_chat, channel, tid, title, project_title, latest_run, now)
        if is_active and not c.execute(
            """SELECT 1 FROM focus_turns WHERE owner_chat=? AND bot_channel=? AND thread_id=?
               AND state='waiting' AND target_run_id=?""",
            (owner_chat, channel, tid, active_run or latest_run),
        ).fetchone():
            sub_run = active_run or latest_run or ''
            sub_msgid = f'sub:{tid}:{sub_run}'
            c.execute(
                """INSERT OR IGNORE INTO focus_turns(
                       owner_chat, bot_channel, thread_id, thread_title, msgid, prompt,
                       kind, state, prev_run_id, prev_run_count, target_run_id, created_at, sent_at, pending_baseline
                   ) VALUES(?, ?, ?, ?, ?, '', 'subscribe', 'waiting', NULL, 0, ?, ?, ?, ?)""",
                (owner_chat, channel, tid, title, sub_msgid, sub_run or None, now, now, pending_req),
            )

    badge = _status_badge(status, pending_req > 0)
    meta_parts = [badge]
    if engine_router.is_agy_thread(tid):
        meta_parts.insert(0, engine_router.engine_badge(tid))
        short_tid = antigravity_client.strip_agy_thread_id(tid)[:8]
    else:
        short_tid = tid[:8]
    if project_title:
        meta_parts.append(project_title)
    meta_parts.append(f'`{short_tid}`')
    lines = [
        f'🎯 **已切入对话：{title}**',
        ' · '.join(meta_parts),
        '',
        _format_recent_messages(info.get('messages'), max_count=4, full=False, latest_limit=500),
    ]
    if is_active:
        lines.append('\n⏳ 该对话正在运行中，完成后会自动把回复推送给你。')
        lines.append(_live_status_text(root, tid, active_run or latest_run, title, window))
    elif pending_req > 0:
        lines.append('\n❓ 该对话当前有待确认请求，可直接回复内容或前往 T3 确认。')
    send_markdown_chunked(root, owner_chat, '\n'.join(lines))
    return f'switched:{tid}'


def _parse_log_arg(arg):
    raw = str(arg or '').strip().lower()
    full = False
    if raw.endswith(':full'):
        full = True
        raw = raw[:-5].strip()
    elif raw == 'full':
        full = True
        raw = ''
    try:
        cnt = max(1, min(16, int(raw or 4)))
    except ValueError:
        cnt = 4
    return cnt, full


def _handle_log_command(root, cmd):
    owner_chat = cmd['owner_chat']
    with business.db(root) as c:
        sess = c.execute("SELECT * FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'", (owner_chat,)).fetchone()
    if not sess or not sess['thread_id']:
        send_markdown_chunked(root, owner_chat, '当前未切入任何对话，请先发 `【对话】` 选择或 `/new 内容` 新开。')
        return 'no_focus'
    cnt, full = _parse_log_arg(cmd['arg'])
    tid = sess['thread_id']
    fetch_count = min(32, max(12, cnt * 3))
    try:
        info = engine_router.show_thread(root, tid, messages=fetch_count, timeout=20)
    except Exception as exc:
        send_markdown_chunked(root, owner_chat, f'⚠️ 读取对话记录失败：{exc}')
        return f'log_error:{type(exc).__name__}'
    th = info.get('thread') or {}
    title = (th.get('title') or sess['thread_title'] or tid).strip()
    rendered = _format_recent_messages(
        info.get('messages'),
        max_count=cnt,
        full=full,
        latest_limit=(4000 if full else 800),
    )
    mode_tag = '（完整）' if full else '（精简）'
    parts = [
        f'📜 **「{title}」最近 {cnt} 条{mode_tag}**',
        '',
        rendered,
    ]
    send_markdown_chunked(root, owner_chat, '\n'.join(parts))
    return f'log:{tid}:{cnt}:{"full" if full else "compact"}'


def _live_status_text(root, tid, run_id, title, window):
    progress = read_live_run_progress(root, tid, run_id, after_ordinal=(window or {}).get('ordinal'))
    return format_live_progress(title, None, progress)[0].partition('\n')[2]


def _handle_who_command(root, cmd):
    owner_chat = cmd['owner_chat']
    with business.db(root) as c:
        sess = c.execute("SELECT * FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'", (owner_chat,)).fetchone()
    if not sess or (not sess['thread_id'] and not sess['pending_new']):
        send_markdown_chunked(root, owner_chat, '当前未聚焦任何对话（处于默认派单模式）。发 `【对话】` 查看列表，或 `/new 内容` 新开对话。')
        return 'unfocused'
    if sess['pending_new']:
        pending_eng = 'T3 Code'
        raw_spec = sess['pending_new_spec_json'] if 'pending_new_spec_json' in sess.keys() else None
        if raw_spec:
            try:
                sp = json.loads(raw_spec)
                if isinstance(sp, dict) and sp.get('engine') == 'agy':
                    pending_eng = 'Antigravity 桌面端'
            except (ValueError, TypeError):
                pass
        send_markdown_chunked(root, owner_chat, f'🆕 当前处于「待新开对话」状态，下一条消息将自动新开一个 {pending_eng} 对话并切入。发 `/exit` 可取消。')
        return 'pending_new'
    tid = sess['thread_id']
    title = sess['thread_title'] or tid
    proj = sess['project_title'] or ''
    eng_label = 'Antigravity 桌面端' if engine_router.is_agy_thread(tid) else 'T3 Code'
    badge = '未知'
    live_text = ''
    try:
        info = engine_router.show_thread(root, tid, messages=1, timeout=15)
        th = info.get('thread') or {}
        title = (th.get('title') or title).strip()
        active = th.get('activeRunId')
        latest = active or th.get('latestRunId')
        window = _t3_turn_window(root, tid, latest)
        pending = bool(window['requests']) if window else int(th.get('pendingRequestCount') or 0) > 0
        badge = _status_badge(th.get('status'), pending)
        if active:
            live_text = _live_status_text(root, tid, active, title, window)
        if not proj:
            proj = th.get('projectTitle') or _lookup_project_title(root, th.get('projectId'))
    except Exception:
        pass
    lines = [
        f'🎯 **当前聚焦：{title}**',
        f'引擎：{eng_label} · 状态：{badge}' + (f' · 项目：{proj}' if proj else ''),
        f'会话 ID：`{tid}`',
    ]
    if live_text:
        lines.append(live_text)
    send_markdown_chunked(root, owner_chat, '\n'.join(lines))
    return f'who:{tid}'


def _handle_stop_command(root, cmd):
    owner_chat = cmd['owner_chat']
    with business.db(root) as c:
        sess = c.execute("SELECT * FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'", (owner_chat,)).fetchone()
    if not sess or not sess['thread_id']:
        send_markdown_chunked(root, owner_chat, '当前未切入任何对话，无运行中轮次可中断。')
        return 'no_focus'
    tid = sess['thread_id']
    title = sess['thread_title'] or tid
    run_id = None
    try:
        info = engine_router.show_thread(root, tid, messages=1, timeout=15)
        th = info.get('thread') or {}
        run_id = th.get('activeRunId') or th.get('latestRunId')
        status = str(th.get('status') or '').lower()
        if not th.get('activeRunId') and status not in _ACTIVE_STATUSES:
            send_markdown_chunked(root, owner_chat, f'ℹ️ 「{title}」当前未在运行中（状态：{status or "idle"}）。')
            return 'not_running'
    except Exception as exc:
        send_markdown_chunked(root, owner_chat, f'⚠️ 查询「{title}」状态失败：{exc}')
        return f'stop_show_error:{type(exc).__name__}'

    try:
        res = engine_router.interrupt_run(root, tid, run_id)
    except Exception as exc:
        res = {'ok': False, 'error': str(exc)}
    if isinstance(res, dict) and res.get('ok'):
        send_markdown_chunked(root, owner_chat, f'🛑 已请求中断「{title}」。')
        return f'stopped:{tid}'
    err = res.get('error') if isinstance(res, dict) else str(res)
    send_markdown_chunked(root, owner_chat, f'⚠️ 中断「{title}」失败：{err or "未知错误"}')
    return f'stop_failed:{tid}'


def _handle_exit_command(root, cmd):
    owner_chat = cmd['owner_chat']
    now = time.time()
    with business.db(root, True) as c:
        c.execute(
            """UPDATE focus_sessions
               SET thread_id=NULL, thread_title=NULL, project_title=NULL,
                   pending_new=0, pending_new_spec_json=NULL, last_seen_run_id=NULL, updated_at=?
               WHERE owner_chat=? AND bot_channel='private_bot'""",
            (now, owner_chat),
        )
    send_markdown_chunked(root, owner_chat, '👋 已退出当前对话聚焦，后续消息将恢复为默认派单模式。')
    return 'exited'


def _handle_help_command(root, cmd):
    body = '\n'.join([
        '📖 **专注对话指令速查**',
        '- `【对话】` / `/ls` / `/ls 全部` / `/ls [agy|t3]`：查看最近对话列表（支持按引擎过滤）',
        '- `切 1` / `【切 1】` / `/use 1`：切入对话并同步最近记录',
        '- 切入后直接发文字、图片或文件，无需引用即可持续交流',
        '- `【记录】` / `/log`：查看最近消息（精简模式，可跟条数 `/log 8`）；`/log 完整` 或 `【记录 完整】` 看原文',
        '- `【当前】` / `/who`：查看当前聚焦对话及所属引擎',
        '- `【停】` / `/stop`：中断当前正在运行的轮次',
        '- `【新对话】内容` / `/new 内容` / `/new agy 内容`：新开并切入对话（支持 `【模型：...】`）',
        '- 单独发 `/new` 或 `/new [agy|t3]`：弹出表单卡片选项目/模型/思考档位，确认后发消息即新开并切入',
        '- `【退出】` / `/exit`：退出聚焦，恢复默认任务模式',
        '- `【版本】` / `/version`：查看当前版本与源码状态',
        '- `【更新】` / `/update`：更新到最新版并热重载（`/update check` 仅检查）',
        '- 聚焦期间仍可用 `【看状态】`、`【新任务】...` 或引用 `A-XXXX` / `Q-XXXX` 逃逸',
    ])
    send_markdown_chunked(root, cmd['owner_chat'], body)
    return 'help'


_EFFORT_FRIENDLY_LABELS = {
    'default': '默认档位',
    'low': '低 (low)',
    'medium': '中 (medium)',
    'high': '高 (high)',
    'xhigh': '超高 (xhigh)',
    'max': '极高 (max)',
}


def _build_new_thread_card(root, now, *, engine_filter=None):
    cfg = t3_client.load_config(root) or {}
    default_pid = str(cfg.get('t3_project_id') or '').strip()
    esc = cfg.get('escalation_model') if isinstance(cfg.get('escalation_model'), dict) else {}
    ent = cfg.get('entry_model') if isinstance(cfg.get('entry_model'), dict) else {}

    if engine_filter == 'agy':
        agy_projects = engine_router.list_active_projects(root, engine_filter='agy')
        proj_options = []
        seen_agy_pids = set()
        for p in agy_projects:
            pid = str(p.get('project_id') or '').strip()
            if not pid or pid in seen_agy_pids:
                continue
            seen_agy_pids.add(pid)
            ptitle = str(p.get('title') or '').strip() or antigravity_client.strip_agy_project_id(pid)
            proj_options.append({'id': pid[:128], 'text': ptitle[:24]})
            if len(proj_options) >= 10:
                break
        model_options = [
            {'id': f"agy::{m['id']}", 'text': m['label'][:24]}
            for m in antigravity_client.AGY_MODELS
        ]
        select_list = []
        if proj_options:
            select_list.append({
                'question_key': 'new_project',
                'title': '项目',
                'selected_id': proj_options[0]['id'],
                'option_list': proj_options,
            })
        select_list.append({
            'question_key': 'new_model',
            'title': '模型',
            'selected_id': model_options[0]['id'],
            'option_list': model_options,
        })
        return {
            'card_type': 'multiple_interaction',
            'task_id': f'focus_new_{int(now * 1000)}_{secrets.token_hex(4)}',
            'main_title': {'title': '新建 Antigravity 对话'},
            'select_list': select_list,
            'submit_button': {'text': '确认并准备开聊', 'key': 'focus_new_submit'},
        }

    agy_online = False
    if engine_filter != 't3':
        agy_online, _ = engine_router.antigravity_available(root)

    # 1. Dropdown 1: new_project
    try:
        raw_projects = list(t3_client.list_active_projects(root) or [])
    except Exception:
        raw_projects = []
    if not raw_projects and default_pid:
        raw_projects = [{
            'project_id': default_pid,
            'title': cfg.get('t3_project_title') or default_pid,
        }]

    dedup_projects = []
    seen_pids = set()
    for p in raw_projects:
        if not isinstance(p, dict):
            continue
        pid = str(p.get('project_id') or '').strip()
        if not pid or pid in seen_pids:
            continue
        seen_pids.add(pid)
        title = str(p.get('title') or '').strip() or pid
        dedup_projects.append({'project_id': pid, 'title': title})

    if default_pid and any(p['project_id'] == default_pid for p in dedup_projects):
        ordered_t3_projects = (
            [p for p in dedup_projects if p['project_id'] == default_pid]
            + [p for p in dedup_projects if p['project_id'] != default_pid]
        )
    else:
        ordered_t3_projects = dedup_projects

    agy_projects = []
    if agy_online:
        for p in engine_router.list_active_projects(root, engine_filter='agy'):
            pid = str(p.get('project_id') or '').strip()
            if not pid or pid in seen_pids:
                continue
            seen_pids.add(pid)
            title = str(p.get('title') or '').strip() or antigravity_client.strip_agy_project_id(pid)
            agy_projects.append({'project_id': pid, 'title': title})

    proj_options = []
    if agy_online and agy_projects:
        t3_quota = max(5, 10 - len(agy_projects))
        agy_quota = max(5, 10 - len(ordered_t3_projects))
        chosen_t3 = ordered_t3_projects[:t3_quota]
        chosen_agy = agy_projects[:agy_quota]
        for p in chosen_t3:
            proj_options.append({'id': p['project_id'][:128], 'text': f"[T3] {p['title']}"[:24]})
        for p in chosen_agy:
            if len(proj_options) >= 10:
                break
            proj_options.append({'id': p['project_id'][:128], 'text': f"[AGY] {p['title']}"[:24]})
    else:
        for p in ordered_t3_projects[:10]:
            pid = p['project_id']
            proj_options.append({
                'id': pid[:128],
                'text': (p['title'][:24] or pid[:24]),
            })

    proj_selected_id = ''
    if proj_options:
        proj_selected_id = (
            default_pid if any(o['id'] == default_pid for o in proj_options) else proj_options[0]['id']
        )

    # 2. Dropdown 2: new_model
    esc_provider = str(esc.get('provider') or 'antigravity').strip()
    esc_model = str(esc.get('model') or 'gemini-4-neon').strip()
    ent_provider = str(ent.get('provider') or 'antigravity').strip()
    ent_model = str(ent.get('model') or 'gemini-4-hydrogen').strip()

    try:
        cat = t3_client.live_catalog(root)
    except Exception:
        cat = {}
    raw_models = (cat or {}).get('models') or []

    dedup_models = []
    seen_models = set()
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        prov = str(entry.get('provider') or '').strip()
        mid = str(entry.get('id') or entry.get('model') or entry.get('slug') or '').strip()
        if not prov or not mid:
            continue
        key = (prov, mid)
        if key in seen_models:
            continue
        seen_models.add(key)
        dedup_models.append((prov, mid))

    if not dedup_models:
        for prov, mid in ((esc_provider, esc_model), (ent_provider, ent_model)):
            if prov and mid and (prov, mid) not in seen_models:
                seen_models.add((prov, mid))
                dedup_models.append((prov, mid))

    by_key = {k: k for k in dedup_models}
    ordered_models = []
    used_models = set()
    for pk in ((esc_provider, esc_model), (ent_provider, ent_model)):
        if pk in by_key and pk not in used_models:
            used_models.add(pk)
            ordered_models.append(pk)
    for k in dedup_models:
        if k not in used_models:
            used_models.add(k)
            ordered_models.append(k)

    agy_model_options = []
    if agy_online:
        agy_model_options = [
            {'id': f"agy::{m['id']}", 'text': f"[AGY] {m['label']}"[:24]}
            for m in antigravity_client.AGY_MODELS
        ]

    t3_model_cap = max(0, 10 - len(agy_model_options))
    chosen_models = ordered_models[:t3_model_cap]
    multi_provider = len({prov for prov, _ in chosen_models}) > 1
    model_options = list(agy_model_options)
    for prov, mid in chosen_models:
        opt_id = f'{prov}::{mid}'
        if len(opt_id.encode('utf-8')) > 128:
            opt_id = opt_id[:128]
        opt_text = (f'{mid} ({prov})' if multi_provider else mid)[:24]
        model_options.append({'id': opt_id, 'text': opt_text})

    esc_opt_id = f'{esc_provider}::{esc_model}'
    model_selected_id = ''
    if model_options:
        model_selected_id = (
            esc_opt_id if any(o['id'] == esc_opt_id for o in model_options) else model_options[0]['id']
        )

    # 3. Dropdown 3: new_effort
    catalog_efforts = set()
    for entry in raw_models:
        if not isinstance(entry, dict):
            continue
        for eff in (entry.get('efforts') or []):
            if isinstance(eff, str) and eff.strip():
                catalog_efforts.add(eff.strip())

    canonical_efforts = ['default', 'low', 'medium', 'high', 'xhigh', 'max']
    if not catalog_efforts:
        effort_keys = ['default', 'low', 'medium', 'high']
    else:
        effort_keys = ['default'] + [e for e in canonical_efforts[1:] if e in catalog_efforts]
        for e in sorted(catalog_efforts):
            if e not in effort_keys:
                effort_keys.append(e)

    effort_options = [
        {'id': e, 'text': _EFFORT_FRIENDLY_LABELS.get(e, e)[:24]}
        for e in effort_keys
    ]
    esc_effort = str(esc.get('effort') or '').strip()
    effort_selected_id = esc_effort if esc_effort in effort_keys else 'default'

    select_list = []
    if proj_options:
        select_list.append({
            'question_key': 'new_project',
            'title': '项目',
            'selected_id': proj_selected_id,
            'option_list': proj_options,
        })
    if model_options:
        select_list.append({
            'question_key': 'new_model',
            'title': '模型',
            'selected_id': model_selected_id,
            'option_list': model_options,
        })
    if effort_options:
        select_list.append({
            'question_key': 'new_effort',
            'title': '思考档位',
            'selected_id': effort_selected_id,
            'option_list': effort_options,
        })

    return {
        'card_type': 'multiple_interaction',
        'task_id': f'focus_new_{int(now * 1000)}_{secrets.token_hex(4)}',
        'main_title': {'title': '新建对话（T3 / AGY）' if agy_online else '新建 T3 对话'},
        'select_list': select_list,
        'submit_button': {'text': '确认并准备开聊', 'key': 'focus_new_submit'},
    }


def _handle_new_ready_command(root, cmd):
    owner_chat = cmd['owner_chat']
    engine_hint = str(cmd['arg'] or '').strip().lower() or None
    if engine_hint == 'agy':
        agy_ok, agy_reason = engine_router.antigravity_available(root)
        if not agy_ok:
            with business.db(root, True) as c:
                c.execute(
                    "UPDATE focus_sessions SET pending_new=0, pending_new_spec_json=NULL, updated_at=? WHERE owner_chat=? AND bot_channel='private_bot'",
                    (time.time(), owner_chat),
                )
            send_markdown_chunked(
                root,
                owner_chat,
                f'⚠️ Antigravity 桌面端 / Sidecar 当前未在线（{agy_reason}），无法新建 Antigravity 对话。',
            )
            return 'new_ready:agy_offline'
    if cmd['bot_channel'] == 'private_bot':
        card = _build_new_thread_card(root, time.time(), engine_filter=engine_hint)
        import interactive_cards as cards
        res = cards.offer(root, 'focus_new', 'private_bot', owner_chat, card['task_id'], card)
        if _is_ok_res(res):
            return 'new_ready_card'
        logging.warning('focus_chat send_template_card (new_ready) failed, falling back to markdown: %s', res)
    eng_label = 'Antigravity' if engine_hint == 'agy' else 'T3'
    send_markdown_chunked(
        root,
        owner_chat,
        f'🆕 已就绪：你的下一条消息将自动新开一个 {eng_label} 对话并切入。发 `/exit` 可取消。',
    )
    return 'new_ready'


def _handle_new_config_command(root, cmd):
    owner_chat = cmd['owner_chat']
    channel = cmd['bot_channel']
    try:
        raw_extra = cmd['extra_json'] if 'extra_json' in cmd.keys() else ''
        selected_map = json.loads(raw_extra) if raw_extra else {}
    except (ValueError, TypeError):
        selected_map = {}
    if not isinstance(selected_map, dict):
        selected_map = {}

    cfg = t3_client.load_config(root) or {}
    esc = cfg.get('escalation_model') if isinstance(cfg.get('escalation_model'), dict) else {}

    prev_engine = None
    with business.db(root) as c:
        sess_prev = c.execute("SELECT pending_new_spec_json FROM focus_sessions WHERE owner_chat=? AND bot_channel='private_bot'", (owner_chat,)).fetchone()
        if sess_prev and sess_prev['pending_new_spec_json']:
            try:
                prev_spec = json.loads(sess_prev['pending_new_spec_json'])
                if isinstance(prev_spec, dict) and prev_spec.get('engine') in ('agy', 't3'):
                    prev_engine = prev_spec['engine']
            except (ValueError, TypeError):
                pass

    def _first_sel(key):
        val = selected_map.get(key)
        if isinstance(val, list) and val:
            return str(val[0]).strip()
        if isinstance(val, str):
            return val.strip()
        return ''

    raw_project = _first_sel('new_project')
    raw_model = _first_sel('new_model')
    is_agy_proj = engine_router.is_agy_project(raw_project)
    is_agy_model = engine_router.is_agy_project(raw_model)
    engine = 'agy' if (is_agy_proj or is_agy_model or prev_engine == 'agy') else 't3'

    if engine == 'agy':
        agy_projects = engine_router.list_active_projects(root, engine_filter='agy')
        if is_agy_proj:
            project_id = raw_project
        else:
            project_id = agy_projects[0]['project_id'] if agy_projects else ''
        if is_agy_model:
            model = antigravity_client.strip_agy_project_id(raw_model) or 'pro'
        elif raw_model:
            low_m = raw_model.lower()
            model = 'flash_lite' if 'lite' in low_m else ('flash' if 'flash' in low_m else 'pro')
        else:
            model = 'pro'
        provider = 'agy'
        effort = ''
        project_title = next(
            (str(p.get('title') or '').strip() for p in agy_projects if p.get('project_id') == project_id),
            '',
        ) or antigravity_client.strip_agy_project_id(project_id) or 'Antigravity'
        spec = {
            'engine': 'agy',
            'project_id': project_id,
            'provider': provider,
            'model': model,
            'effort': effort,
        }
        confirm_msg = f"🆕 已选定 [AGY]：{project_title} · `{model}`\n直接发第一句话即可开聊。"
    else:
        project_id = raw_project or str(cfg.get('t3_project_id') or '').strip()
        if '::' in raw_model:
            provider, model = raw_model.split('::', 1)
            provider, model = provider.strip(), model.strip()
        elif raw_model:
            model = raw_model
            provider = 'antigravity' if model.lower().startswith(('gemini', 'claude')) else 'codex'
        else:
            provider = str(esc.get('provider') or 'antigravity').strip()
            model = str(esc.get('model') or 'gemini-4-neon').strip()

        raw_effort = _first_sel('new_effort')
        effort = '' if (not raw_effort or raw_effort == 'default') else raw_effort

        project_title = _lookup_project_title(root, project_id) or (
            str(cfg.get('t3_project_title') or '').strip() if project_id and project_id == cfg.get('t3_project_id') else ''
        ) or project_id

        spec = {
            'project_id': project_id,
            'provider': provider,
            'model': model,
            'effort': effort,
        }
        effort_label = _EFFORT_FRIENDLY_LABELS.get(effort or 'default', effort)
        confirm_msg = f"🆕 已选定：**{project_title or '默认项目'}** · `{model}`（{effort_label}）\n直接发第一句话即可开聊。"

    spec_json = json.dumps(spec, ensure_ascii=False)
    now = time.time()
    with business.db(root, True) as c:
        install(c)
        c.execute(
            """INSERT INTO focus_sessions(
                   owner_chat, bot_channel, thread_id, thread_title, project_title,
                   pending_new, pending_new_spec_json, last_seen_run_id, updated_at
               ) VALUES(?, ?, NULL, NULL, ?, 1, ?, NULL, ?)
               ON CONFLICT(bot_channel, owner_chat) DO UPDATE SET
                   bot_channel=excluded.bot_channel,
                   thread_id=NULL,
                   thread_title=NULL,
                   project_title=excluded.project_title,
                   pending_new=1,
                   pending_new_spec_json=excluded.pending_new_spec_json,
                   last_seen_run_id=NULL,
                   updated_at=excluded.updated_at""",
            (owner_chat, channel, project_title, spec_json, now),
        )

    send_markdown_chunked(root, owner_chat, confirm_msg)
    return f'new_config:{engine}:{project_id}:{provider}/{model}:{effort or "default"}'


def _handle_version_command(root, cmd):
    snap = bridge_updater.get_update_snapshot(root)
    text = (f"肥鱼桥 v{snap['current_version']} · {snap['current_released_at']}\n"
            f"{snap['repo']} · 上次检查 {snap['last_checked_at'] or '尚未检查'}")
    repo = t3_client.load_config(root).get('source_repo_dir')
    if repo and Path(repo).is_dir():
        import subprocess
        rev = subprocess.run(['git', '-C', repo, 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True)
        if rev.returncode == 0:
            text += ' · ' + rev.stdout.strip()
    send_markdown_chunked(root, cmd['owner_chat'], text)
    return 'version'


def _handle_update_command(root, cmd):
    import interactive_cards as cards
    owner = cmd['owner_chat']
    snap = bridge_updater.check_for_updates(root, force=True, mark_prompted=False)
    version = snap['latest_version']
    if not snap['last_check_ok'] or not snap['update_available']:
        send_markdown_chunked(root, owner, snap['status_text'])
        return 'update_checked'
    if cmd['arg'] == 'check':
        send_markdown_chunked(root, owner, f"v{version}\n{snap['latest_notes']}")
        card = cards.buttons(f'更新肥鱼桥 v{version}', [('apply', '立即更新'), ('later', '稍后再说')], desc='预检通过后自动热重载')
        cards.offer(root, 'bridge_update', 'private_bot', owner, version, card)
        return 'update_checked'
    if cmd['arg'] not in ('apply', 'force', version):
        send_markdown_chunked(root, owner, '可用版本已变化，请重新检查更新。')
        return 'target_changed'
    def apply():
        import os
        notice = Path(root) / 'post-update-notice.json'
        bridge_updater._atomic_write_json(notice, dict(old_daemon_pid=os.getpid(),
            from_version=snap['current_version'], to_version=version, owner_chat=owner,
            bot_channel='private_bot', created_at=time.time()))
        try:
            send_markdown_chunked(root, owner, f'🔄 正在下载并预检 v{version}，校验通过后将自动热重载并回推确认...')
            res = bridge_updater.apply_update(root, zipball_url=snap['latest_zipball_url'],
                                               target_version=version, restart_services=True)
            if not res.get('ok') or not res.get('restart_scheduled'):
                raise RuntimeError(res.get('error') or '热重载未启动')
        except Exception as exc:
            notice.unlink(missing_ok=True)
            send_markdown_chunked(root, owner, f'更新失败：{exc}')
    return 'update', apply


def _handle_stream_demo_command(root, cmd):
    owner_chat = cmd['owner_chat']
    msgid = cmd['msgid']
    stream_id = 'stream_demo_' + secrets.token_hex(6)
    frames = [
        (False, '⏳ **步骤 1/3**：正在连接 T3 Agent，读取当前对话上下文...'),
        (False, '🔍 **步骤 2/3**：正在排查代码与运行状态...\n- 已读取核心桥接模块\n- 正在整理结果...'),
        (False, '✍️ **步骤 3/3**：正在生成回复...\n\n前两步的临时进度已经在**同一个气泡里原地替换**掉了，不会多发「处理中…」占位消息...'),
        (
            True,
            '✅ **流式单气泡范例演示完成**\n\n'
            '- **零多余气泡**：从「处理中 → 执行进度 → 最终答复」全程只在**同一条消息内实时刷新**\n'
            '- **支持完整 Markdown**：标题、加粗、列表、代码块均可动态更新\n'
            '- **超时自动兜底**：企微单次流式上限 10 分钟；超长任务超过 9 分钟自动收尾并无缝切为主动推送，不会丢结果\n\n'
            '如果你觉得这种体验顺手，直接回我一句「把日常对话改成流式」，我就给 `focus_chat` 正式接上！',
        ),
    ]
    for idx, (is_finish, content) in enumerate(frames):
        res = private_bot_control.send_stream(
            root,
            msgid,
            stream_id,
            content,
            finish=is_finish,
            feedback={'id': stream_id} if idx == 0 else None,
        )
        ok = isinstance(res, dict) and (res.get('success') is True or res.get('errcode') == 0)
        if not ok:
            send_markdown_chunked(
                root,
                owner_chat,
                f"⚠️ 流式回复测试失败（第 {idx + 1} 帧）：`{res}`",
            )
            return f'stream_demo_failed:{idx + 1}'
        if not is_finish:
            time.sleep(1.2)
    return f'stream_demo_ok:{stream_id}'


_COMMAND_HANDLERS = {
    'notice': lambda root, cmd: send_markdown_chunked(root, cmd['owner_chat'], cmd['arg']),
    'list': _handle_list_command,
    'switch': _handle_switch_command,
    'log': _handle_log_command,
    'who': _handle_who_command,
    'stop': _handle_stop_command,
    'exit': _handle_exit_command,
    'help': _handle_help_command,
    'new_ready': _handle_new_ready_command,
    'new_config': _handle_new_config_command,
    'version': _handle_version_command,
    'update': _handle_update_command,
    'stream_demo': _handle_stream_demo_command,
}


def _open_turn_stream(root, turn_id, channel, msgid, owner_chat, init_text, fallback_text, now):
    if channel == 'private_bot' and msgid and not str(msgid).startswith('sub:'):
        stream_id = f'fc_{turn_id}_{secrets.token_hex(4)}'
        sres = _send_stream_once(
            root, msgid, stream_id, init_text, finish=False, feedback={'id': stream_id},
        )
        if _is_ok_res(sres):
            with business.db(root, True) as c:
                c.execute(
                    """UPDATE focus_turns
                       SET stream_id=?, stream_started_at=?, stream_last_push_at=?,
                           stream_last_sig='init', stream_closed=0
                       WHERE id=?""",
                    (stream_id, now, now, turn_id),
                )
            return
    with business.db(root, True) as c:
        c.execute(
            'UPDATE focus_turns SET stream_id=NULL, stream_closed=1 WHERE id=?',
            (turn_id,),
        )
    send_markdown_chunked(root, owner_chat, fallback_text)


def _process_queued_turn(root, turn):
    owner_chat = turn['owner_chat']
    channel = turn['bot_channel']
    kind = turn['kind']
    turn_id = turn['id']

    if kind == 'send':
        tid = turn['thread_id']
        title = turn['thread_title'] or tid
        try:
            info = engine_router.show_thread(root, tid, messages=2, timeout=15)
        except Exception as exc:
            err = f'{type(exc).__name__}:{exc}'
            send_markdown_chunked(root, owner_chat, f'⚠️ 无法访问对话「{title}」：{exc}')
            with business.db(root, True) as c:
                c.execute(
                    "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                    (time.time(), err[:300], turn_id),
                )
            return

        th = info.get('thread') if isinstance(info, dict) else None
        if not isinstance(th, dict) or th.get('archived') or th.get('archivedAt') or th.get('deletedAt'):
            send_markdown_chunked(root, owner_chat, f'⚠️ 对话「{title}」已归档或不存在，请发 `【对话】` 切换或 `/new` 新开。')
            with business.db(root, True) as c:
                c.execute(
                    "UPDATE focus_turns SET state='error', finished_at=?, error='thread_unavailable' WHERE id=?",
                    (time.time(), turn_id),
                )
            return

        title = (th.get('title') or title or tid).strip()
        prev_run_id = th.get('latestRunId')
        prev_run_count = int(th.get('runCount') or 0)
        try:
            sent = engine_router.send_message(root, tid, turn['prompt'], wait=False, timeout=45)
        except Exception as exc:
            sent = {'exit_code': 1, 'error': f'{type(exc).__name__}:{exc}'}

        if not isinstance(sent, dict) or sent.get('exit_code') != 0 or sent.get('error'):
            err = (sent.get('error') if isinstance(sent, dict) else None) or f'send_exit_{sent.get("exit_code") if isinstance(sent, dict) else "unknown"}'
            send_markdown_chunked(root, owner_chat, f'⚠️ 发送到「{title}」失败：{err}')
            with business.db(root, True) as c:
                c.execute(
                    "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                    (time.time(), str(err)[:300], turn_id),
                )
            return

        now = time.time()
        new_run_id = sent.get('run_id')
        if new_run_id == prev_run_id and sent.get('status') != 'steered':
            new_run_id = None
        pending_baseline = int(th.get('pendingRequestCount') or 0)
        with business.db(root, True) as c:
            c.execute(
                """UPDATE focus_turns
                   SET state='waiting', thread_title=?, prev_run_id=?, prev_run_count=?,
                       target_run_id=?, sent_at=?, last_progress_at=?, t3_message_id=?, pending_baseline=?
                   WHERE id=?""",
                (title, prev_run_id, prev_run_count, new_run_id, now, now,
                 sent.get('message_id'), pending_baseline, turn_id),
            )
        _open_turn_stream(
            root,
            turn_id,
            channel,
            turn['msgid'],
            owner_chat,
            f'⏳ **「{title}」处理中...**',
            f'💬 已发至「{title}」，处理中...',
            now,
        )
        return

    if kind == 'start':
        start_spec = None
        raw_spec_json = turn['start_spec_json'] if 'start_spec_json' in turn.keys() else None
        if raw_spec_json:
            try:
                parsed_spec = json.loads(raw_spec_json)
                if isinstance(parsed_spec, dict):
                    start_spec = parsed_spec
            except (ValueError, TypeError):
                start_spec = None

        target_engine = str((start_spec or {}).get('engine') or '').strip().lower()
        if not target_engine and start_spec:
            if engine_router.is_agy_project(start_spec.get('project_id')) or start_spec.get('provider') == 'agy':
                target_engine = 'agy'
        if not target_engine:
            target_engine = 't3'

        if target_engine == 'agy':
            agy_ok, agy_reason = engine_router.antigravity_available(root)
            if not agy_ok:
                err = f'Antigravity 桌面端 / Sidecar 当前未在线（{agy_reason}）。'
                send_markdown_chunked(root, owner_chat, f'⚠️ {err}')
                with business.db(root, True) as c:
                    c.execute(
                        "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                        (time.time(), err[:300], turn_id),
                    )
                return
            clean_prompt = model_catalog.TAG_SPEC.sub('', turn['prompt'] or '').strip()
            if not clean_prompt:
                err = '请在 `/new agy` 或 `【新对话 agy】` 后填写具体内容。'
                send_markdown_chunked(root, owner_chat, f'⚠️ {err}')
                with business.db(root, True) as c:
                    c.execute(
                        "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                        (time.time(), err, turn_id),
                    )
                return
            project_id = str((start_spec or {}).get('project_id') or '').strip()
            agy_projs = engine_router.list_active_projects(root, engine_filter='agy')
            if not project_id and agy_projs:
                project_id = agy_projs[0].get('project_id') or ''
            provider = 'agy'
            model = str((start_spec or {}).get('model') or 'pro').strip() or 'pro'
            options = {}
            proj_title = next(
                (str(p.get('title') or '').strip() for p in agy_projs if p.get('project_id') == project_id),
                '',
            ) or antigravity_client.strip_agy_project_id(project_id) or 'Antigravity'
        else:
            project_id, provider, model, options, clean_prompt, model_err = _resolve_start_model(
                root, turn['prompt'], start_spec=start_spec,
            )
            if model_err:
                send_markdown_chunked(root, owner_chat, f'⚠️ {model_err}')
                with business.db(root, True) as c:
                    c.execute(
                        "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                        (time.time(), model_err[:300], turn_id),
                    )
                return
            if not project_id:
                err = '未配置默认 T3 项目（t3_project_id），无法新开对话。'
                send_markdown_chunked(root, owner_chat, f'⚠️ {err}')
                with business.db(root, True) as c:
                    c.execute(
                        "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                        (time.time(), err, turn_id),
                    )
                return
            if not clean_prompt:
                err = '请在 `/new` 或 `【新对话】` 后填写具体内容。'
                send_markdown_chunked(root, owner_chat, f'⚠️ {err}')
                with business.db(root, True) as c:
                    c.execute(
                        "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                        (time.time(), err, turn_id),
                    )
                return
            cfg_now = t3_client.load_config(root) or {}
            proj_title = _lookup_project_title(root, project_id) or (
                str(cfg_now.get('t3_project_title') or '').strip() if project_id == cfg_now.get('t3_project_id') else ''
            ) or ''

        title = _derive_thread_title(clean_prompt)
        try:
            res = engine_router.start_thread(
                root, target_engine, project_id, provider, model, title, clean_prompt, wait=False, options=options,
            )
        except Exception as exc:
            res = {'exit_code': 1, 'error': f'{type(exc).__name__}:{exc}'}

        if not isinstance(res, dict) or res.get('exit_code') != 0 or not res.get('thread_id'):
            err = (res.get('error') if isinstance(res, dict) else None) or 'start_thread_failed'
            send_markdown_chunked(root, owner_chat, f'⚠️ 新开对话失败：{err}')
            with business.db(root, True) as c:
                c.execute(
                    "UPDATE focus_turns SET state='error', finished_at=?, error=? WHERE id=?",
                    (time.time(), str(err)[:300], turn_id),
                )
            return

        new_tid = res['thread_id']
        now = time.time()
        with business.db(root, True) as c:
            _upsert_focus_session(c, owner_chat, channel, new_tid, title, proj_title, res.get('run_id'), now)
            c.execute(
                """UPDATE focus_turns
                   SET thread_id=?, thread_title=?, state='waiting', target_run_id=?,
                       sent_at=?, last_progress_at=?
                   WHERE id=?""",
                (new_tid, title, res.get('run_id'), now, now, turn_id),
            )
        eng_badge = '[AGY] ' if target_engine == 'agy' else ''
        _open_turn_stream(
            root,
            turn_id,
            channel,
            turn['msgid'],
            owner_chat,
            f'🆕 **已新开 {eng_badge}「{title}」，处理中...**',
            f'🆕 已新开并切入 {eng_badge}「{title}」，处理中...',
            now,
        )


def _poll_waiting_turn(root, turn):
    tid = turn['thread_id']
    turn_id = turn['id']
    owner_chat = turn['owner_chat']
    if not tid:
        return

    try:
        info = engine_router.show_thread(root, tid, messages=8, timeout=20)
    except Exception:
        logging.warning('focus_chat show_thread failed for %s', tid, exc_info=True)
        return

    th = info.get('thread') if isinstance(info, dict) else None
    if not isinstance(th, dict):
        return

    status = str(th.get('status') or '').lower()
    latest_run = th.get('latestRunId')
    active_run = th.get('activeRunId')
    run_count = int(th.get('runCount') or 0)
    pending_req = int(th.get('pendingRequestCount') or 0)
    raw_bg = th.get('pendingBackgroundTasks')
    bg_tasks = len(raw_bg) if isinstance(raw_bg, list) else int(raw_bg or 0)
    blocked = bool(th.get('blockedOnThreadWait'))
    title = (turn['thread_title'] or th.get('title') or tid).strip()
    now = time.time()
    sent_ts = float(turn['sent_at'] or turn['created_at'])
    elapsed = now - sent_ts

    # The dispatch message ID is authoritative, including a steer into the same run.
    target_run = turn['target_run_id']
    advanced = latest_run != turn['prev_run_id'] or run_count > int(turn['prev_run_count'] or 0)
    if not target_run and (advanced or turn['kind'] != 'send'):
        target_run = latest_run
    window = _t3_turn_window(root, tid, target_run, turn['t3_message_id'])
    if window and window.get('superseded'):
        _finish_merged_turn(root, turn, now)
        return
    if window:
        target_run = window.get('run_id')
    if target_run and target_run != turn['target_run_id']:
        with business.db(root, True) as c:
            c.execute('UPDATE focus_turns SET target_run_id=? WHERE id=?', (target_run, turn_id))
    if target_run and (not turn['t3_message_id'] or not window):
        # A subscription or legacy send has no per-message anchor. Hand off only
        # to a newer confirmed send for this owner, channel, thread and run.
        with business.db(root) as c:
            newer = c.execute(
                """SELECT 1 FROM focus_turns WHERE owner_chat=? AND bot_channel=? AND thread_id=?
                   AND target_run_id=? AND id>? AND kind='send' AND state IN ('waiting','delivered')""",
                (owner_chat, turn['bot_channel'], tid, target_run, turn_id),
            ).fetchone()
        if newer:
            _finish_merged_turn(root, turn, now)
            return
    if target_run and latest_run != target_run and not (window and window.get('status')):
        # The CLI can lag a dispatch. Leave the binding in the DB for the next poll.
        target_run = None
    if target_run and latest_run != target_run:
        # A later run may have started during the settle interval. Never borrow its state.
        status = str(window['status']).lower()
        latest_run = target_run
        active_run = target_run if status in _ACTIVE_STATUSES else None
        bg_tasks, blocked, pending_req = 0, False, 0
        info = {'thread': {}}
        th = {}

    if turn['kind'] == 'send' and not target_run and not active_run:
        if elapsed < STALE_RUN_TIMEOUT_SECONDS:
            return
        _deliver_turn_result(
            root,
            turn,
            f'⚠️ 消息已发至「{title}」，但超过 45 秒未检测到新轮次启动，请发【记录】确认。',
        )
        with business.db(root, True) as c:
            c.execute(
                "UPDATE focus_turns SET state='error', finished_at=?, error='stale_run_timeout' WHERE id=?",
                (now, turn_id),
            )
        return

    new_or_tracked = bool(target_run) or (turn['kind'] != 'send' and not turn['target_run_id'] and not window)
    reply = window.get('reply', '') if window else _extract_run_reply(info, target_run)
    # A thread-wide count includes outstanding questions from completed runs.
    requests = window.get('requests', []) if window else []
    fresh_request = bool(requests) if window else pending_req > turn['pending_baseline']
    if new_or_tracked and fresh_request and status not in ('completed', 'idle', *_TERMINAL_ERROR_STATUSES):
        fallback = reply if not window and reply.endswith(('?', '？')) else ''
        _notify_pending(root, turn, title, requests, pending_req, fallback)
    elif turn['pending_notice_sig'] and not fresh_request:
        with business.db(root, True) as c:
            c.execute('UPDATE focus_turns SET pending_notice_sig=NULL WHERE id=?', (turn_id,))

    # 3. Terminal error / interrupted / cancelled
    if status in _TERMINAL_ERROR_STATUSES and new_or_tracked:
        detail = info.get('error') or th.get('lastError') or reply or '无更多详情'
        if not _deliver_turn_result(root, turn, f'⚠️ **「{title}」已停止（{status}）**\n\n{detail}'):
            return
        with business.db(root, True) as c:
            c.execute(
                "UPDATE focus_turns SET state='delivered', reply_text=?, finished_at=?, error=? WHERE id=?",
                (reply, now, str(detail)[:300], turn_id),
            )
        return

    # 4. Brand-new thread briefly idle before run 1 registers
    if turn['kind'] == 'start' and status == 'idle' and run_count == 0 and not latest_run and elapsed < BRAND_NEW_IDLE_GRACE_SECONDS:
        return

    # 5. Completed / idle with 2.0s settle debounce
    if status in ('completed', 'idle') and not active_run and bg_tasks <= 0 and not blocked and new_or_tracked:
        sig = json.dumps(
            {
                'run': latest_run,
                'len': len(reply),
                'h': hashlib.sha256(reply.encode('utf-8')).hexdigest()[:16],
            },
            sort_keys=True,
        )
        if turn['settled_sig'] == sig and turn['settled_since'] is not None:
            if (now - float(turn['settled_since'])) >= SETTLE_DEBOUNCE_SECONDS:
                if not reply and th.get('lastError'):
                    body = f'⚠️ **「{title}」出现错误**\n\n{th["lastError"]}'
                else:
                    body = f'🤖 **「{title}」**\n\n{reply or "(本轮无文本输出)"}'
                if not _deliver_turn_result(root, turn, body):
                    logging.warning('focus_chat reply delivery deferred for turn %s', turn_id)
                    return
                with business.db(root, True) as c:
                    c.execute(
                        "UPDATE focus_turns SET state='delivered', reply_text=?, finished_at=? WHERE id=?",
                        (reply, now, turn_id),
                    )
                    if latest_run:
                        c.execute(
                            "UPDATE focus_sessions SET last_seen_run_id=?, updated_at=? WHERE owner_chat=? AND bot_channel='private_bot' AND thread_id=?",
                            (latest_run, now, owner_chat, tid),
                        )
            return
        with business.db(root, True) as c:
            c.execute(
                'UPDATE focus_turns SET settled_sig=?, settled_since=? WHERE id=?',
                (sig, now, turn_id),
            )
        return

    # 6. Still running: clear any prior settle signature and refresh stream / fallback heartbeat
    if turn['settled_sig'] is not None or turn['settled_since'] is not None:
        with business.db(root, True) as c:
            c.execute('UPDATE focus_turns SET settled_sig=NULL, settled_since=NULL WHERE id=?', (turn_id,))

    if turn['stream_id'] and not turn['stream_closed'] and turn['msgid']:
        stream_started = float(turn['stream_started_at'] or sent_ts)
        stream_elapsed = now - stream_started
        if stream_elapsed >= STREAM_MAX_DURATION_SECONDS:
            _send_stream_once(
                root,
                turn['msgid'],
                turn['stream_id'],
                f'⏳ **「{title}」已运行超 9 分钟**\n仍在后台继续执行，完成后会自动推送最终结果。',
                finish=True,
            )
            with business.db(root, True) as c:
                c.execute(
                    'UPDATE focus_turns SET stream_closed=1, last_progress_at=? WHERE id=?',
                    (now, turn_id),
                )
            return

        if (now - float(turn['stream_last_push_at'] or 0.0)) >= STREAM_MIN_INTERVAL_SECONDS:
            progress = read_live_run_progress(
                root, tid, target_run, after_ordinal=(window or {}).get('ordinal'),
            ) if new_or_tracked else {'latest_activity': '等待本条消息进入执行'}
            prog_text, prog_sig = format_live_progress(title, elapsed, progress)
            if prog_sig != turn['stream_last_sig']:
                sres = _send_stream_once(
                    root, turn['msgid'], turn['stream_id'], prog_text, finish=False,
                )
                if _is_ok_res(sres):
                    with business.db(root, True) as c:
                        c.execute(
                            """UPDATE focus_turns
                               SET stream_last_push_at=?, stream_last_sig=?, last_progress_at=?
                               WHERE id=?""",
                            (now, prog_sig, now, turn_id),
                        )
                elif sres.get('errcode') not in TRANSIENT_ERRCODES:
                    with business.db(root, True) as c:
                        c.execute('UPDATE focus_turns SET stream_closed=1 WHERE id=?', (turn_id,))
        return

    last_prog = float(turn['last_progress_at'] or sent_ts)
    if (now - last_prog) >= PROGRESS_HEARTBEAT_SECONDS:
        progress = read_live_run_progress(
            root, tid, target_run, after_ordinal=(window or {}).get('ordinal'),
        ) if new_or_tracked else {'latest_activity': '等待本条消息进入执行'}
        send_markdown_chunked(root, owner_chat, format_live_progress(title, elapsed, progress)[0])
        with business.db(root, True) as c:
            c.execute('UPDATE focus_turns SET last_progress_at=? WHERE id=?', (now, turn_id))


def process_once(root):
    """Process pending focus commands, queued turns, and waiting turns. Returns True if waiting rows exist."""
    root = Path(root)
    with business.db(root, True) as c:
        install(c)
        cmds = c.execute("SELECT * FROM focus_commands WHERE bot_channel='private_bot' AND state='pending' ORDER BY id ASC").fetchall()

    for cmd in cmds:
        with business.db(root, True) as c:
            claimed = c.execute(
                "UPDATE focus_commands SET state='working' WHERE id=? AND state='pending'",
                (cmd['id'],),
            ).rowcount
        if not claimed:
            continue
        handler = _COMMAND_HANDLERS.get(cmd['action'])
        state = 'done'
        detail = ''
        post_commit_fn = None
        try:
            result = handler(root, cmd) if handler else f'unknown_action:{cmd["action"]}'
            if isinstance(result, tuple) and len(result) == 2 and callable(result[1]):
                detail, post_commit_fn = result
            else:
                detail = result
        except Exception as exc:
            logging.exception('focus_chat command %s failed', cmd['action'])
            state = 'error'
            detail = f'{type(exc).__name__}:{exc}'
        with business.db(root, True) as c:
            c.execute(
                'UPDATE focus_commands SET state=?, finished_at=?, detail=? WHERE id=?',
                (state, time.time(), str(detail)[:300], cmd['id']),
            )
        if post_commit_fn is not None:
            post_commit_fn()
            return False

    with business.db(root) as c:
        queued = c.execute("SELECT * FROM focus_turns WHERE bot_channel='private_bot' AND state='queued' ORDER BY id ASC").fetchall()
    for turn in queued:
        try:
            _process_queued_turn(root, turn)
        except Exception:
            logging.exception('focus_chat queued turn %s failed', turn['id'])

    with business.db(root) as c:
        waiting = c.execute("SELECT * FROM focus_turns WHERE bot_channel='private_bot' AND state='waiting' ORDER BY id ASC").fetchall()
    for turn in waiting:
        try:
            _poll_waiting_turn(root, turn)
        except Exception:
            logging.exception('focus_chat waiting turn %s failed', turn['id'])

    with business.db(root) as c:
        return bool(c.execute("SELECT 1 FROM focus_turns WHERE bot_channel='private_bot' AND state='waiting' LIMIT 1").fetchone())


def serve(stop, root):
    while not stop.is_set():
        wake_event.clear()
        has_waiting = False
        try:
            import case_streams
            has_waiting = process_once(root)
            has_waiting = case_streams.refresh(root) or has_waiting
        except Exception:
            logging.exception('Focus chat worker failed')
        if not stop.is_set():
            wake_event.wait(2.0 if has_waiting else 5.0)
