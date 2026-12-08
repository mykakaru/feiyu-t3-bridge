"""Agent-to-Owner WeCom ask registry and zero-LLM reply relay back to originating T3 threads.

Enables any local T3 Agent (including threads outside the Feiyu project) to message the owner
via Claude (`private_bot`) or Feiyu (`feiyu`) with an embedded Agent identity footer, and routes
the owner's quoted or session-code replies directly back into the originating T3 thread via `t3 thread send`.
If the originating thread is archived or no longer exists, cleanly falls back to the normal
Feiyu new-task pipeline and states the reason in the owner receipt.
"""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sys
import time

from identity import resolve
import t3_client

THREAD_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9:._-]{3,127}$')
SESSION_CODE_RE = re.compile(r'(?<![A-Za-z0-9_-])(A-[0-9a-f]{4,8})(?![A-Za-z0-9_-])', re.I)
STRONG_THREAD_ID_RE = re.compile(
    r'(?<![A-Za-z0-9:._/-])('
    r'mcp:[0-9a-f-]{8,64}'
    r'|(?:thread|import):[A-Za-z0-9:._-]{8,127}'
    r'|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
    r')(?![A-Za-z0-9:._/-])',
    re.I,
)
BRACKETED_SEGMENT_RE = re.compile(r'[（(]([^()（）\r\n]{4,240})[）)]')
EXPLICIT_ID_TOKEN_RE = re.compile(
    r'(?:agent\s*id|agent_id|thread\s*id|会话\s*id)\s*[：:=＝]\s*([A-Za-z0-9][A-Za-z0-9:._-]{3,127})',
    re.I,
)
ASSIGNED_TARGET_RE = re.compile(
    r'(?:(?:agent\s*id|agent_id|thread\s*id)\s*[：:=＝]\s*|会话\s*id\s*[：:=＝]\s*)([A-Za-z0-9][A-Za-z0-9:._-]{3,127})',
    re.I,
)
LOOKUP_HISTORY_RE = re.compile(
    r'(?:查一下|查看|翻看|读取|回顾).{0,96}(?:之前|以前|历史|聊了什么|说了什么|记录|上下文|内容|结果)'
)
EXEC_ASSIGN_HINT_RE = re.compile(
    r'(?:agent\s*id|agent_id|thread\s*id|执行|接手|继续|处理|回复|转交|传话|交给|发给|推给|给\s*[A-Za-z0-9]|在\s*[A-Za-z0-9]|让\s*[A-Za-z0-9]|做\b)',
    re.I,
)

AGENT_FOOTER_SESSION_RE = re.compile(r'来自\s*Agent〔(A-[0-9a-f]{4,8})〕', re.I)
AGENT_FOOTER_TITLE_RE = re.compile(
    r'来自\s*Agent〔A-[0-9a-f]{4,8}〕\s*[·•]\s*([^|\r\n]{1,60}?)\s*(?:\||threadId|会话\s*ID|$)',
    re.I,
)
AGENT_FOOTER_THREAD_RE = re.compile(
    r'(?:\bthreadId|会话\s*ID)\s*[：:]\s*([A-Za-z0-9][A-Za-z0-9:._-]{3,127})',
    re.I,
)
AGENT_FOOTER_LINE_RE = re.compile(
    r'^\s*(?:——|--|—)\s*来自\s*Agent〔A-[0-9a-f]{4,8}〕.*$',
    re.I | re.M,
)
AGENT_CARD_HEADER_SESSION_RE = re.compile(
    r'^(?:\[(?:卡片|模板卡片)\]\s*)?(?:〔)?(A-[0-9a-f]{4,8})(?:〕)?(?:\s*[·•]|$)',
    re.I,
)

# Never hijack Feiyu task receipts, clarification cards, group drafts, or colleague pushes.
FEIYU_CARD_QUOTE_RE = re.compile(
    r'^(?:Windows 接手 · [^\n]*\n)?'
    r'(?:(?:(?:追加|补发)?办理结果|已收到(?:确认)?|已收齐|正在收集|需要确认|断点确认|追问|提醒[：:]\s*事项|事项|已授权|进展通报|思路同步|卡点同步)〔[0-9a-f]{7}〕'
    r'|【(?:待确认群答复|群友提问待处理)\s*·)',
    re.I,
)

# Reserved bridge commands that must never be swallowed by agent relay.
RESERVED_BRIDGE_CMD_RE = re.compile(
    r'^(?:[@＠]大肥鱼[\s\u2005\u200b]*)?'
    r'【(?:看状态|看额度|看版本|开始收集|收集|合并|合并处理|合批|开始合并|批量开始|合并开始|收尾|结束|取消收集|要求|'
    r'追加(?:任务)?|取消(?:任务)?|确认追加|确认取消|模型|回报|'
    r'发布说明|补充说明|更新说明|删除说明|说明|进度|'
    r'直回|直发群|发群|改发|修改并发送|不发|忽略|跳过|无需处理|不用管|作废|'
    r'新任务|新指令|新开|'
    r'答复\s+Q-[0-9a-f]{4,8}|回复\s+Q-[0-9a-f]{4,8}|确认回复)',
    re.I,
)
FORCE_NEW_TASK_RE = re.compile(
    r'^(?:[@＠]大肥鱼[\s\u2005\u200b]*)?'
    r'(?:【(?:新任务|新指令|新开)】|(?:新开|新任务|新指令)\s*[：:])[\s：:]*([\s\S]*)$',
    re.I,
)
CHECKPOINT_CMD_RE = re.compile(r'^(?:出检查点|整理检查点)[。！!\s]*$')
COLD_RELAY_BODY_RE = re.compile(
    r'^(?:(?:参考|基于|继承|沿用)\s*)?(?:从\s*检查点\s*接力|检查点\s*接力|从\s*检查点\s*继续|检查点\s*继续|出\s*检查点|接力)'
    r'(?:[\s：:,，。！!]+([\s\S]*))?$',
    re.I,
)
CHECKPOINT_INSTRUCTION = (
    '出检查点：请立即按 `context-engineering-and-compaction` 的 `references/checkpoint-template.md` '
    '在当前工作区落盘 `checkpoint.md`（不重读已看文件、不展开闲聊，未核实项填 `unknown`），'
    '完整保留授权边界、P4/UE 锁与脏包状态、已否决废案、外部证据/原片路径；'
    '并在回复末尾给出一份可直接复制喂给新线程的精简开局提示词。'
)

EXPLICIT_AGENT_CMD_RE = re.compile(
    r'^【(?:回复|答复|转交|传话|发给)(?:[\s：:]+(?:(A-[0-9a-f]{4,8})|(?:threadId[\s：:]*)?([A-Za-z0-9][A-Za-z0-9:._-]{7,127})))?】'
    r'[\s：:]*(?:(A-[0-9a-f]{4,8})|(?:threadId[\s：:]*)?(mcp:[0-9a-f-]{8,64}))?[\s：:]*([\s\S]*)$',
    re.I,
)
LEADING_SESSION_CODE_RE = re.compile(
    r'^(?:(?:回复|答复|转交|传话|发给|给)\s*)?(?:〔)?(A-[0-9a-f]{4,8})(?:〕)?(?:[\s：:,，]+([\s\S]*))?$',
    re.I,
)
LEADING_THREAD_ID_RE = re.compile(
    r'^(?:(?:回复|答复|转交|传话|发给)\s*)?(?:thread\s*id|agent\s*id|agent_id)[\s：:=＝]+([A-Za-z0-9][A-Za-z0-9:._-]{3,127})(?:[\s：:,，]+([\s\S]*))?$',
    re.I,
)

WECOM_MARKDOWN_LIMIT = 20480
MAX_FORWARD_RETRIES = 3
ATTACHMENT_SETTLE_GRACE_SECONDS = 30.0
STALE_SENDING_SECONDS = 120.0


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS agent_outbound_asks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        req_id TEXT UNIQUE,
        ws_req_id TEXT,
        msgid TEXT,
        session_code TEXT NOT NULL,
        thread_id TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        chatid TEXT NOT NULL,
        bot_channel TEXT NOT NULL DEFAULT 'private_bot',
        body TEXT NOT NULL,
        body_sha256 TEXT NOT NULL,
        created_at REAL NOT NULL
    )""")
    if 'options_json' not in {r[1] for r in c.execute('PRAGMA table_info(agent_outbound_asks)')}:
        c.execute("ALTER TABLE agent_outbound_asks ADD COLUMN options_json TEXT NOT NULL DEFAULT '[]'")
    c.execute('CREATE INDEX IF NOT EXISTS agent_asks_session ON agent_outbound_asks(session_code, created_at DESC)')
    c.execute('CREATE INDEX IF NOT EXISTS agent_asks_thread ON agent_outbound_asks(thread_id, created_at DESC)')
    c.execute('CREATE INDEX IF NOT EXISTS agent_asks_chat ON agent_outbound_asks(chatid, created_at DESC)')

    c.execute("""CREATE TABLE IF NOT EXISTS agent_relay_forwards(
        mid TEXT PRIMARY KEY,
        case_id TEXT NOT NULL,
        session_code TEXT NOT NULL DEFAULT '',
        thread_id TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        ask_id INTEGER,
        match_kind TEXT NOT NULL,
        reply_text TEXT NOT NULL,
        quoted_summary TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        due REAL NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        sent_at REAL,
        detail TEXT NOT NULL DEFAULT ''
    )""")
    c.execute('CREATE INDEX IF NOT EXISTS agent_forwards_state ON agent_relay_forwards(state, due)')


def valid_thread_id(thread_id):
    return isinstance(thread_id, str) and bool(THREAD_ID_RE.fullmatch(thread_id.strip()))


def resolve_thread_id(explicit='', *, allow_env=True):
    """Return explicit thread_id or auto-detected valid T3CODE_THREAD_ID from environment."""
    raw = str(explicit or '').strip()
    if raw:
        return raw
    if not allow_env:
        return ''
    env_tid = str(os.environ.get('T3CODE_THREAD_ID') or '').strip()
    return env_tid if valid_thread_id(env_tid) else ''


def read_cli_text(args):
    """Read CLI message text from --text-file, --stdin / '-', or --text."""
    if getattr(args, 'text_file', ''):
        return Path(args.text_file).read_text(encoding='utf-8-sig')
    if getattr(args, 'stdin', False) or getattr(args, 'text', '') == '-':
        if sys.stdin is None:
            return ''
        try:
            sys.stdin.reconfigure(encoding='utf-8')
        except Exception:
            pass
        return sys.stdin.read()
    return getattr(args, 'text', '') or ''


def clean_title(title):
    if not isinstance(title, str):
        return ''
    cleaned = ' '.join(title.replace('|', ' ').split()).strip()
    return cleaned[:40]


def derive_session_code(thread_id, *, salt=0):
    raw = str(thread_id).strip() if salt == 0 else f'{str(thread_id).strip()}:{salt}'
    return 'A-' + sha256(raw.encode('utf-8')).hexdigest()[:4].upper()


def allocate_session_code(c, thread_id):
    """Reuse an existing session code for `thread_id`, or allocate a collision-free A-XXXX."""
    install(c)
    tid = str(thread_id).strip()
    existing = c.execute(
        'SELECT session_code FROM agent_outbound_asks WHERE thread_id=? ORDER BY id DESC LIMIT 1',
        (tid,),
    ).fetchone()
    if existing and existing['session_code']:
        return existing['session_code'].upper()
    for salt in range(64):
        code = derive_session_code(tid, salt=salt)
        conflict = c.execute(
            'SELECT thread_id FROM agent_outbound_asks WHERE upper(session_code)=? AND thread_id<>? LIMIT 1',
            (code, tid),
        ).fetchone()
        if not conflict:
            return code
    return 'A-' + sha256(f'{tid}:{time.time_ns()}'.encode('utf-8')).hexdigest()[:6].upper()


def format_footer(session_code, thread_id, title=''):
    code = str(session_code).strip().upper()
    tid = str(thread_id).strip()
    t = clean_title(title)
    if t:
        return f'—— 来自 Agent〔{code}〕· {t} | threadId: {tid}'
    return f'—— 来自 Agent〔{code}〕 threadId: {tid}'


def decorate_message(text, session_code, thread_id, *, title='', limit=WECOM_MARKDOWN_LIMIT):
    """Append the canonical human-friendly Agent identity footer while respecting WeCom byte limit."""
    body = str(text or '').rstrip()
    footer_line = format_footer(session_code, thread_id, title=title)
    last_line = ''
    for line in reversed(body.splitlines()):
        if line.strip():
            last_line = line.strip()
            break
    if session_code.upper() in last_line.upper() and thread_id in last_line and '来自 Agent' in last_line:
        full = body
        footer_block = '\n' + last_line
    else:
        footer_block = '\n\n' + footer_line
        full = body + footer_block

    if len(full.encode('utf-8')) <= limit:
        return full, footer_line

    notice = '\n（消息过长已截断）'
    tail = notice + footer_block
    budget = max(0, limit - len(tail.encode('utf-8')) - 64)
    base = full[:-len(footer_block)] if full.endswith(footer_block) else body
    trimmed = base.encode('utf-8')[:budget].decode('utf-8', errors='ignore').rstrip()
    return trimmed + tail, footer_line


def prepare_outbound_ask(root, thread_id, text, *, title='', dry_run=False):
    """Validate inputs, allocate/preview A-XXXX session code, and format outbound ask footer."""
    from business_queue import db

    root = Path(root)
    tid = str(thread_id or '').strip()
    if not valid_thread_id(tid):
        return False, {'success': False, 'errcode': -10, 'errmsg': 'invalid_thread_id'}
    body_text = str(text or '').strip()
    if not body_text:
        return False, {'success': False, 'errcode': -11, 'errmsg': 'empty_text'}

    clean_t = clean_title(title)
    if dry_run:
        code = derive_session_code(tid)
        if (root / 'business.sqlite3').is_file():
            try:
                with db(root) as c:
                    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_outbound_asks'").fetchone():
                        row = c.execute(
                            'SELECT session_code FROM agent_outbound_asks WHERE thread_id=? ORDER BY id DESC LIMIT 1',
                            (tid,),
                        ).fetchone()
                        if row and row['session_code']:
                            code = row['session_code'].upper()
            except Exception:
                pass
    else:
        with db(root, True) as c:
            code = allocate_session_code(c, tid)
    full_text, footer = decorate_message(body_text, code, tid, title=clean_t)
    return True, {
        'thread_id': tid,
        'title': clean_t,
        'session_code': code,
        'full_text': full_text,
        'footer': footer,
    }


def send_checkpoint(text, attachments, options, checkpoint, dry_run, send_card, send_file):
    """Validate the bundle before sending. Keep prepared files alive through IPC."""
    from tempfile import TemporaryDirectory
    from subprocess import SubprocessError
    import private_files

    options = [str(o).strip() for o in (options or ())]
    if len(options) > 3 or any(not o or len(o) > 300 or '\n' in o for o in options):
        return {'success': False, 'errmsg': '请给出最多三个单行选项，每项不超过 300 字。'}
    if checkpoint or options:
        text = '\n'.join(['断点确认', text, *(f'[{chr(65+i)}] {o}' for i, o in enumerate(options))])
        if len(text.encode()) > WECOM_MARKDOWN_LIMIT - 1000:
            return {'success': False, 'errmsg': '断点问题过长，请缩短正文。'}
    sent = []
    try:
        with TemporaryDirectory(prefix='agent-attachments-') as tmp:
            prepared = []
            for i, path in enumerate(attachments or ()):
                folder = Path(tmp, str(i))
                folder.mkdir()
                source = Path(path).resolve(strict=True)
                if not source.is_file():
                    raise private_files.FileIssue(f'附件不是普通文件：{source.name}')
                prepared.append(private_files.prepare_deliverable(source, folder))
            if not dry_run:
                for path, kind, _ in prepared:
                    response = send_file(path, kind)
                    if not response.get('success') or response.get('errcode', 0):
                        return {**response, 'success': False, 'sent_files': sent}
                    sent.append(path.name)
            return {**send_card(text, options), 'sent_files': sent}
    except (OSError, ValueError, RuntimeError, SubprocessError, private_files.FileIssue) as exc:
        return {'success': False, 'errmsg': str(exc), 'sent_files': sent}


def expand_selection(text, options_json):
    options = json.loads(options_json)
    match = re.fullmatch(r'(?:选\s*)?([A-C1-3])(?:[，,。\s]+(.*))?', text.strip(), re.I | re.S)
    if not options or not match:
        return text
    index = 'ABC'.find(match[1].upper()) if match[1].isalpha() else int(match[1])-1
    if index >= len(options):
        return text
    return f'主人选择：{chr(65+index)}（{options[index]}）' + ('，' + match[2] if match[2] else '')


def register_ask(
    root,
    *,
    thread_id,
    body,
    chatid,
    session_code=None,
    title='',
    req_id=None,
    ws_req_id=None,
    msgid=None,
    bot_channel='private_bot',
    options=None,
    now=None,
):
    from business_queue import db

    ts = time.time() if now is None else float(now)
    tid = str(thread_id).strip()
    t = clean_title(title)
    text = str(body or '')
    digest = sha256(text.encode('utf-8')).hexdigest()
    with db(root, True) as c:
        install(c)
        code = (session_code or allocate_session_code(c, tid)).strip().upper()
        cur = c.execute(
            """INSERT OR REPLACE INTO agent_outbound_asks(
                   req_id, ws_req_id, msgid, session_code, thread_id, title,
                   chatid, bot_channel, body, body_sha256, created_at, options_json
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                req_id or None,
                ws_req_id or None,
                msgid or None,
                code,
                tid,
                t,
                str(chatid),
                bot_channel or 'private_bot',
                text,
                digest,
                ts,
                json.dumps(options or [], ensure_ascii=False),
            ),
        )
        return {
            'id': cur.lastrowid,
            'session_code': code,
            'thread_id': tid,
            'title': t,
            'req_id': req_id,
        }


def extract_quoted_thread_ids(quotes):
    """Extract distinct valid T3 thread IDs from quoted non-Feiyu-card messages."""
    tids = []
    for quote in (quotes or ()):
        if not isinstance(quote, str):
            continue
        q = quote.strip()
        if not q or FEIYU_CARD_QUOTE_RE.match(q):
            continue
        for m in AGENT_FOOTER_THREAD_RE.finditer(q):
            tid = m.group(1).strip()
            if valid_thread_id(tid) and tid not in tids:
                tids.append(tid)
    return tids


def is_agent_ask_quote(quote):
    """Return True if a quoted message carries an Agent-ask identity footer or card header (never Feiyu receipts)."""
    if not isinstance(quote, str):
        return False
    q = quote.strip()
    if not q or FEIYU_CARD_QUOTE_RE.match(q):
        return False
    return bool(
        _is_checkpoint(q)
        or AGENT_FOOTER_SESSION_RE.search(q)
        or AGENT_FOOTER_THREAD_RE.search(q)
        or AGENT_CARD_HEADER_SESSION_RE.match(q)
    )


def _extract_ids_from_fragment(fragment):
    """Return ordered unique Agent session codes / thread IDs found inside a fragment."""
    hits = []
    seen = set()

    def _add(val, *, upper=False):
        norm = val.strip().upper() if upper else val.strip()
        key = norm.lower()
        if norm and key not in seen:
            seen.add(key)
            hits.append(norm)

    for m in EXPLICIT_ID_TOKEN_RE.finditer(fragment):
        val = m.group(1).strip()
        if valid_thread_id(val):
            _add(val, upper=bool(SESSION_CODE_RE.fullmatch(val)))
    for m in SESSION_CODE_RE.finditer(fragment):
        _add(m.group(1), upper=True)
    for m in STRONG_THREAD_ID_RE.finditer(fragment):
        val = m.group(1).strip()
        if valid_thread_id(val):
            _add(val)
    return hits


def parse_bracketed_agent_refs(text):
    """Extract Agent IDs inside (...) / （...） as read/reference-only and return (refs, stripped_text)."""
    s = str(text or '')
    if not s:
        return [], ''
    refs = []
    seen = set()

    def _replace(match):
        inner = match.group(1)
        hits = _extract_ids_from_fragment(inner)
        if not hits:
            return match.group(0)
        for val in hits:
            key = val.lower()
            if key not in seen:
                seen.add(key)
                refs.append(val)
        cleaned = EXPLICIT_ID_TOKEN_RE.sub(' ', inner)
        cleaned = SESSION_CODE_RE.sub(' ', cleaned)
        cleaned = STRONG_THREAD_ID_RE.sub(' ', cleaned)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        # If only punctuation/delimiters or trivial connector words remain inside parens, drop parens cleanly.
        if not cleaned or re.fullmatch(r'[\s,，、;；:：/|\-~·•]+', cleaned):
            return ' '
        open_ch = match.group(0)[0]
        close_ch = match.group(0)[-1]
        return f'{open_ch}{cleaned}{close_ch}'

    stripped = BRACKETED_SEGMENT_RE.sub(_replace, s)
    stripped = re.sub(r'[ \t]{2,}', ' ', stripped).strip()
    return refs, stripped


def extract_bracketed_agent_refs(text):
    """Return ordered unique Agent session codes / thread IDs enclosed in (...) or （...）."""
    refs, _ = parse_bracketed_agent_refs(text)
    return refs


def strip_bracketed_agent_refs(text):
    """Return text with Agent IDs inside (...) / （...） stripped for target routing."""
    _, stripped = parse_bracketed_agent_refs(text)
    return stripped


def _lookup_projection_thread(root, thread_id):
    """Best-effort read-only lookup of a T3 thread's existence and title from local projection DB."""
    if not root or not thread_id:
        return None
    conn = None
    try:
        conn = t3_client._projection(root)
        row = conn.execute(
            'SELECT thread_id, title, archived_at FROM orchestration_v2_projection_threads WHERE thread_id=? LIMIT 1',
            (str(thread_id).strip(),),
        ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _is_known_thread_id(c, root, thread_id, chatid=''):
    tid = str(thread_id or '').strip()
    if not tid:
        return False
    if c is not None and _lookup_ask_by_thread(c, tid, chatid):
        return True
    if root:
        lt_path = Path(root) / 'local-tasks.sqlite3'
        if lt_path.is_file():
            try:
                import contextlib
                import sqlite3
                with contextlib.closing(sqlite3.connect(lt_path, timeout=2)) as tc:
                    hit = tc.execute(
                        'SELECT 1 FROM t3_jobs WHERE t3_thread_id=? OR t3_triage_thread_id=? LIMIT 1',
                        (tid, tid),
                    ).fetchone()
                    if hit:
                        return True
            except Exception:
                pass
        if _lookup_projection_thread(root, tid):
            return True
    return False


def resolve_agent_references(c, root, text, chatid=''):
    """Resolve bracketed Agent IDs into thread metadata for downstream read/notify guidance."""
    refs = extract_bracketed_agent_refs(text)
    resolved = []
    for ref in refs:
        entry = {'ref': ref, 'thread_id': '', 'session_code': '', 'title': ''}
        if SESSION_CODE_RE.fullmatch(ref):
            code = ref.upper()
            entry['session_code'] = code
            row = _lookup_ask_by_session(c, code, chatid) if c is not None else None
            if row:
                entry['thread_id'] = row['thread_id']
                entry['title'] = row['title'] or ''
        else:
            entry['thread_id'] = ref
            row = _lookup_ask_by_thread(c, ref, chatid) if c is not None else None
            if row:
                entry['session_code'] = (row['session_code'] or '').upper()
                entry['title'] = row['title'] or ''
        if entry['thread_id'] and not entry['title'] and root:
            proj = _lookup_projection_thread(root, entry['thread_id'])
            if proj:
                entry['title'] = clean_title(proj.get('title') or '')
        resolved.append(entry)
    return resolved


def format_reference_guidance(references):
    """Render concise guidance for bracket-referenced Agent IDs (never auto-routed)."""
    if not references:
        return ''
    lines = ['【括号内引用的参考 Agent 会话（非当前执行目标）】']
    for item in references:
        ref = item.get('ref') or ''
        tid = item.get('thread_id') or ''
        code = item.get('session_code') or ''
        title = item.get('title') or ''
        parts = []
        if tid and tid != ref:
            parts.append(f'threadId: `{tid}`')
        elif tid:
            parts.append(f'threadId: `{tid}`')
        if code and code != ref:
            parts.append(f'会话码: {code}')
        if title:
            parts.append(f'标题: {title}')
        meta = '，'.join(parts) if parts else '（本地未查到历史映射，请按编号或上下文核对）'
        lines.append(f'- （{ref}）-> {meta}')
    lines.append(
        '规则：圆括号 `(...)` / `（...）` 内的 Agent ID 仅作引用，不代表你处于该线程；'
        '如需翻看前文/找条件，请调用 `t3_thread_read(threadId="...")`（只读）；'
        '仅当主人正文明确指示向其推送/告知/通知时，再按指令调用 `t3_thread_send`。'
    )
    return '\n'.join(lines)


def has_explicit_agent_target(text):
    """Return True if owner direct text explicitly addresses an Agent relay target (outside brackets)."""
    if not isinstance(text, str):
        return False
    s = strip_bracketed_agent_refs(text).strip()
    if not s or RESERVED_BRIDGE_CMD_RE.match(s) or FORCE_NEW_TASK_RE.match(s):
        return False
    m_cmd = EXPLICIT_AGENT_CMD_RE.fullmatch(s)
    if m_cmd and (m_cmd.group(1) or m_cmd.group(2) or m_cmd.group(3) or m_cmd.group(4)):
        return True
    if LEADING_SESSION_CODE_RE.fullmatch(s) or LEADING_THREAD_ID_RE.fullmatch(s):
        return True
    if len(list(ASSIGNED_TARGET_RE.finditer(s))) == 1:
        return True
    return False


def _strip_wecom_markdown(text):
    """Normalize WeCom Markdown-to-quoted-plaintext rendering without corrupting technical tokens."""
    s = str(text or '')
    s = re.sub(r'(?m)^[ \t]*`{3,}[^\r\n]*$', '', s)
    s = re.sub(r'(?m)^[ \t]*#{1,6}[ \t]+', '', s)
    s = re.sub(r'(?m)^[ \t]*>[ \t]*', '', s)
    s = re.sub(r'(?m)^[ \t]*[-*+·•][ \t]+', '', s)
    s = re.sub(r'</?font\b[^>]*>', '', s, flags=re.I)
    s = re.sub(r'\[([^\]\r\n]+)\]\((?:https?://[^)\s]+|mailto:[^)\s]+|<[^>\r\n]+>)\)', r'\1', s)
    s = s.replace('~~', '')
    s = re.sub(r'[*_`]', '', s)
    return s


def _normalize_for_match(text):
    s = _strip_wecom_markdown(text)
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def _strip_footer(text):
    s = AGENT_FOOTER_LINE_RE.sub('', str(text or '')).strip()
    return s


def _summarize_quote(quote, max_chars=600):
    clean = _strip_footer(quote)
    if len(clean) <= max_chars:
        return clean
    return clean[:max_chars].rstrip() + '…'


def _lookup_ask_by_thread(c, thread_id, chatid):
    return c.execute(
        """SELECT * FROM agent_outbound_asks
           WHERE thread_id=? AND chatid=?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (thread_id, chatid),
    ).fetchone() or c.execute(
        """SELECT * FROM agent_outbound_asks
           WHERE thread_id=?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (thread_id,),
    ).fetchone()


def _lookup_ask_by_session(c, session_code, chatid):
    code = str(session_code).strip().upper()
    return c.execute(
        """SELECT * FROM agent_outbound_asks
           WHERE upper(session_code)=? AND chatid=?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (code, chatid),
    ).fetchone() or c.execute(
        """SELECT * FROM agent_outbound_asks
           WHERE upper(session_code)=?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (code,),
    ).fetchone()


def _is_checkpoint(text):
    return text.partition('\n')[0].strip() == '断点确认'


def _checkpoint_text(text):
    # WeCom renders Markdown headings, quotes, links, list markers, and emphasis in quoted plain text.
    # Preserve technical punctuation (e.g. C#, ~6,600) and literal thread IDs.
    identity = ''
    footer = AGENT_FOOTER_LINE_RE.search(text)
    if footer:
        thread = AGENT_FOOTER_THREAD_RE.search(text, footer.start())
        if thread:
            text, identity = text[:thread.start(1)], text[thread.start(1):]
    text = _strip_wecom_markdown(text)
    return ' '.join((text + identity).split())


def _checkpoint_first_line(text):
    body = _strip_footer(text)
    for line in body.splitlines()[1:]:
        norm = _normalize_for_match(line)
        if norm:
            return norm
    return ''


def _match_checkpoint_by_footer(quote, cards):
    """Strict identity fallback when WeCom alters unexpected body formatting but preserves the footer."""
    footer = AGENT_FOOTER_LINE_RE.search(quote)
    if not footer:
        return set()
    foot_text = footer.group(0)
    m_code = AGENT_FOOTER_SESSION_RE.search(foot_text)
    m_tid = AGENT_FOOTER_THREAD_RE.search(foot_text)
    if not m_code and not m_tid:
        return set()
    q_code = m_code.group(1).upper() if m_code else ''
    q_tid = m_tid.group(1).strip() if m_tid else ''
    hits = set()
    for key, row in cards.items():
        if q_tid and row['thread_id'] != q_tid:
            continue
        if q_code and (row['session_code'] or '').upper() != q_code:
            continue
        hits.add(key)
    if len(hits) <= 1:
        return hits
    q_first = _checkpoint_first_line(quote)
    if q_first:
        narrowed = {k for k in hits if _checkpoint_first_line(cards[k]['body']) == q_first}
        if narrowed:
            return narrowed
    return hits


def _match_checkpoint(c, quotes, chatid, channel, reply):
    rows = c.execute(
        """SELECT * FROM agent_outbound_asks WHERE chatid=? AND bot_channel=?
           AND body LIKE '断点确认%' ORDER BY id DESC""", (chatid, channel))
    cards = {}
    for row in rows:
        if _is_checkpoint(row['body']):
            # A retransmission of the identical card carries the same answer semantics.
            key = (row['thread_id'], row['body'], row['options_json'])
            cards.setdefault(key, row)
    rendered = {key: _checkpoint_text(row['body']) for key, row in cards.items()}
    candidates = set(cards)
    has_card_text = False
    for quote in dict.fromkeys(quotes):
        if not _is_checkpoint(quote):
            # Mixed-message callbacks can contain a separate identity line.
            if is_agent_ask_quote(quote) or FEIYU_CARD_QUOTE_RE.match(quote):
                fragment = _checkpoint_text(quote)
                candidates.intersection_update(k for k, body in rendered.items() if fragment in body)
            continue
        normalized = _checkpoint_text(quote)
        hits = {key for key, body in rendered.items() if body == normalized}
        if not hits:
            prefix = normalized.removesuffix('…').removesuffix('...').rstrip()
            if prefix == '断点确认':
                continue
            hits = {key for key, body in rendered.items() if body.startswith(prefix)}
        if not hits:
            hits = _match_checkpoint_by_footer(quote, cards)
        if not hits:
            return {'error': 'unknown_checkpoint'}
        has_card_text = True
        candidates.intersection_update(hits)
    if len(candidates) != 1 or not has_card_text:
        return {'error': 'ambiguous_checkpoint'}
    row = cards[candidates.pop()]
    return dict(thread_id=row['thread_id'], session_code=row['session_code'], title=row['title'],
                ask_id=row['id'], match_kind='quote_registered_body',
                reply_text=expand_selection(reply, row['options_json']), quoted_summary=_summarize_quote(row['body']))


def _match_quote_in_db(c, quote, chatid, channel):
    q = quote.strip()
    if len(q) < 20:
        return None
    q_hash = sha256(q.encode('utf-8')).hexdigest()
    exact = c.execute(
        'SELECT * FROM agent_outbound_asks WHERE chatid=? AND bot_channel=? AND body_sha256=? ORDER BY created_at DESC LIMIT 1',
        (chatid, channel, q_hash),
    ).fetchone()
    if exact:
        return exact
    q_norm = _normalize_for_match(q).removesuffix('…').removesuffix('...').rstrip()
    if len(q_norm) < 20:
        return None
    rows = c.execute(
        'SELECT * FROM agent_outbound_asks WHERE chatid=? AND bot_channel=? ORDER BY created_at DESC, id DESC LIMIT 50',
        (chatid, channel),
    ).fetchall()
    prefix = q_norm[:120]
    matched = []
    seen_threads = set()
    for r in rows:
        b_norm = _normalize_for_match(r['body'])
        if b_norm == q_norm or (len(prefix) >= 20 and b_norm.startswith(prefix)):
            if r['thread_id'] not in seen_threads:
                seen_threads.add(r['thread_id'])
                matched.append(r)
    return matched[0] if len(matched) == 1 else None


def _owner_private_ok(root, item):
    return (
        item.get('chattype') == 'single'
        and item.get('sender') == item.get('chatid')
        and bool(resolve(root, item.get('sender'))['is_owner'])
    )


def _match_multi_thread_quote(c, identity, chatid, text):
    """Resolve a quoted receipt carrying 2+ distinct thread IDs via slot, session code, or threadId."""
    slot_to_tid = {}
    all_tids = []
    for line in identity.splitlines():
        line_tids = [
            m.group(1).strip()
            for m in AGENT_FOOTER_THREAD_RE.finditer(line)
            if valid_thread_id(m.group(1).strip())
        ]
        for tid in line_tids:
            if tid not in all_tids:
                all_tids.append(tid)
        m_slot = re.match(r'^\s*\[([A-Z])\]', line)
        if m_slot and len(line_tids) == 1:
            slot_to_tid[m_slot.group(1).upper()] = line_tids[0]
    if len(all_tids) <= 1:
        return None

    s = text.strip()
    selected_tid = ''
    reply_body = ''

    m_cmd = EXPLICIT_AGENT_CMD_RE.fullmatch(s)
    if m_cmd:
        code_arg = m_cmd.group(1) or m_cmd.group(3)
        tid_arg = m_cmd.group(2) or m_cmd.group(4)
        body = (m_cmd.group(5) or '').strip()
        if tid_arg and tid_arg.strip() in all_tids:
            selected_tid, reply_body = tid_arg.strip(), body
        elif code_arg:
            code_u = code_arg.upper()
            ask_row = _lookup_ask_by_session(c, code_u, chatid)
            if ask_row and ask_row['thread_id'] in all_tids:
                selected_tid, reply_body = ask_row['thread_id'], body
            else:
                hits = [t for t in all_tids if derive_session_code(t) == code_u]
                if len(hits) == 1:
                    selected_tid, reply_body = hits[0], body

    if not selected_tid and slot_to_tid:
        m_slot = re.match(r'^(?:给\s*)?\[?([A-Z])\]?(?:\s*发\s*[:：]\s*|\s*[:：]\s*|\s+|$)([\s\S]*)$', s, re.I)
        if m_slot and m_slot.group(1).upper() in slot_to_tid:
            selected_tid = slot_to_tid[m_slot.group(1).upper()]
            reply_body = (m_slot.group(2) or '').strip()

    if not selected_tid:
        m_lead_code = LEADING_SESSION_CODE_RE.fullmatch(s)
        if m_lead_code:
            code_u = m_lead_code.group(1).upper()
            ask_row = _lookup_ask_by_session(c, code_u, chatid)
            if ask_row and ask_row['thread_id'] in all_tids:
                selected_tid, reply_body = ask_row['thread_id'], (m_lead_code.group(2) or '').strip()
            else:
                hits = [t for t in all_tids if derive_session_code(t) == code_u]
                if len(hits) == 1:
                    selected_tid, reply_body = hits[0], (m_lead_code.group(2) or '').strip()

    if not selected_tid:
        m_lead_tid = LEADING_THREAD_ID_RE.fullmatch(s)
        if m_lead_tid and m_lead_tid.group(1).strip() in all_tids:
            selected_tid, reply_body = m_lead_tid.group(1).strip(), (m_lead_tid.group(2) or '').strip()

    if not selected_tid:
        return {'error': 'ambiguous_quoted_threads', 'slots': sorted(slot_to_tid)}

    ask_row = _lookup_ask_by_thread(c, selected_tid, chatid)
    code = ask_row['session_code'].upper() if ask_row else derive_session_code(selected_tid)
    if not reply_body:
        return {'error': 'empty_reply', 'session_code': code}
    return {
        'thread_id': selected_tid,
        'session_code': code,
        'title': ask_row['title'] if ask_row else '',
        'ask_id': ask_row['id'] if ask_row else None,
        'match_kind': 'quote_footer',
        'reply_text': reply_body,
        'quoted_summary': _summarize_quote(identity),
    }


def _match_agent_quote(c, q, chatid, channel, text):
    if FEIYU_CARD_QUOTE_RE.match(q):
        return None
    footer = AGENT_FOOTER_LINE_RE.search(q)
    identity = footer.group(0) if footer else q
    multi = _match_multi_thread_quote(c, identity, chatid, text)
    if multi is not None:
        return multi
    m_tid = AGENT_FOOTER_THREAD_RE.search(identity)
    m_code = AGENT_FOOTER_SESSION_RE.search(identity)
    if not m_code and not footer:
        m_code = AGENT_CARD_HEADER_SESSION_RE.match(q.strip())
    m_title = AGENT_FOOTER_TITLE_RE.search(identity)
    exact = c.execute(
        'SELECT * FROM agent_outbound_asks WHERE chatid=? AND bot_channel=? AND body_sha256=? ORDER BY id DESC LIMIT 1',
        (chatid, channel, sha256(q.encode()).hexdigest()),
    ).fetchone()
    if exact:
        return dict(thread_id=exact['thread_id'], session_code=exact['session_code'], title=exact['title'],
                    ask_id=exact['id'], match_kind='quote_registered_body',
                    reply_text=expand_selection(text, exact['options_json']), quoted_summary=_summarize_quote(q))
    if m_tid or m_code:
        tid = m_tid.group(1).strip() if m_tid else ''
        code = m_code.group(1).upper() if m_code else ''
        title = clean_title(m_title.group(1)) if m_title else ''
        ask_row = None
        if tid:
            ask_row = _lookup_ask_by_thread(c, tid, chatid)
        elif code:
            ask_row = _lookup_ask_by_session(c, code, chatid)
        if not tid and ask_row:
            tid = ask_row['thread_id']
        if not code:
            code = (ask_row['session_code'].upper() if ask_row else derive_session_code(tid)) if tid else ''
        if not title and ask_row:
            title = ask_row['title'] or ''
        if tid and valid_thread_id(tid):
            return {
                'thread_id': tid,
                'session_code': code or derive_session_code(tid),
                'title': title,
                'ask_id': ask_row['id'] if ask_row else None,
                'match_kind': 'quote_footer',
                'reply_text': expand_selection(text, ask_row['options_json']) if ask_row else text,
                'quoted_summary': _summarize_quote(q),
            }
        if code:
            return {'error': 'unknown_session', 'session_code': code}
    else:
        db_hit = _match_quote_in_db(c, q, chatid, channel)
        if db_hit:
            return {
                'thread_id': db_hit['thread_id'],
                'session_code': db_hit['session_code'].upper(),
                'title': db_hit['title'] or '',
                'ask_id': db_hit['id'],
                'match_kind': 'quote_registered_body',
                'reply_text': text,
                'quoted_summary': _summarize_quote(q),
            }
    return None


def _build_session_match(c, code, chatid, reply_body, match_kind, *, require_known=True):
    code_u = str(code).strip().upper()
    ask_row = _lookup_ask_by_session(c, code_u, chatid)
    if not ask_row:
        return {'error': 'unknown_session', 'session_code': code_u} if require_known else None
    if not reply_body:
        return {'error': 'empty_reply', 'session_code': code_u}
    return {
        'thread_id': ask_row['thread_id'],
        'session_code': code_u,
        'title': ask_row['title'] or '',
        'ask_id': ask_row['id'],
        'match_kind': match_kind,
        'reply_text': reply_body,
        'quoted_summary': _summarize_quote(ask_row['body'], max_chars=360),
    }


def _build_thread_match(c, tid, chatid, reply_body, match_kind):
    tid_s = str(tid).strip()
    ask_row = _lookup_ask_by_thread(c, tid_s, chatid)
    code = ask_row['session_code'].upper() if ask_row else derive_session_code(tid_s)
    if not reply_body:
        return {'error': 'empty_reply', 'session_code': code}
    return {
        'thread_id': tid_s,
        'session_code': code,
        'title': ask_row['title'] if ask_row else '',
        'ask_id': ask_row['id'] if ask_row else None,
        'match_kind': match_kind,
        'reply_text': reply_body,
        'quoted_summary': _summarize_quote(ask_row['body'], max_chars=360) if ask_row else '',
    }


def match_reply(c, root, item):
    """Resolve an owner private reply to an Agent-ask target, or return None.

    Returns a dict:
      - {'error': 'empty_reply' | 'unknown_session', 'session_code': ...}
      - {'thread_id', 'session_code', 'title', 'ask_id', 'match_kind', 'reply_text', 'quoted_summary'}
      - or None if this message is not an Agent relay reply.
    """
    if not _owner_private_ok(root, item):
        return None
    if item.get('msgtype') not in ('text', 'voice', 'mixed'):
        return None
    text = (item.get('direct') or '').strip()
    if not text or RESERVED_BRIDGE_CMD_RE.match(text) or FORCE_NEW_TASK_RE.match(text):
        return None

    install(c)
    chatid = item['chatid']
    quotes = [q.strip() for q in (item.get('quotes') or []) if isinstance(q, str) and q.strip()]
    channel = item.get('bot_channel') or 'feiyu'
    if any(_is_checkpoint(q) for q in quotes):
        return _match_checkpoint(c, quotes, chatid, channel, text)

    matches = []
    for quote in dict.fromkeys(quotes):
        hit = _match_agent_quote(c, quote, chatid, channel, text)
        if hit:
            matches.append(hit)
    if matches:
        if len(matches) == 1:
            return matches[0]
        registered = [hit for hit in matches if hit.get('match_kind') == 'quote_registered_body']
        if (any('error' in hit for hit in matches)
                or len({hit['thread_id'] for hit in matches}) > 1
                or len({hit['ask_id'] for hit in registered}) > 1):
            return {'error': 'conflicting_quotes'}
        return registered[0] if registered else matches[0]

    # Strip bracketed Agent IDs ((id) / （id）) so referenced Agents are never treated as the target executor.
    bracket_refs, target_text = parse_bracketed_agent_refs(text)
    if not target_text:
        return None

    # If quoting a Feiyu card (e.g. 办理结果〔...〕), never hijack unless owner explicitly used 【回复/转交/传话 A-xxxx】.
    quoting_feiyu_card = any(FEIYU_CARD_QUOTE_RE.match(q) for q in quotes)

    # 2. Explicit bracketed command: 【回复/转交/传话 A-XXXX】内容 or 【转交 mcp:...】内容
    m_cmd = EXPLICIT_AGENT_CMD_RE.fullmatch(target_text)
    if m_cmd:
        code_arg = m_cmd.group(1) or m_cmd.group(3)
        tid_arg = m_cmd.group(2) or m_cmd.group(4)
        m_orig_cmd = EXPLICIT_AGENT_CMD_RE.fullmatch(text)
        body = ((m_orig_cmd.group(5) if m_orig_cmd else m_cmd.group(5)) or '').strip()
        if code_arg:
            return _build_session_match(c, code_arg, chatid, body, 'explicit_cmd_session', require_known=True)
        if tid_arg and valid_thread_id(tid_arg):
            return _build_thread_match(c, tid_arg, chatid, body, 'explicit_cmd_thread')

    if quoting_feiyu_card:
        return None

    # 2.5 Explicit inline assignment: e.g. "... 最后要在D做 agentid=xxx" or "threadId=mcp:..."
    assigned_vals = []
    seen_assigned = set()
    for m in ASSIGNED_TARGET_RE.finditer(target_text):
        val = m.group(1).strip()
        if val.lower() not in seen_assigned:
            seen_assigned.add(val.lower())
            assigned_vals.append(val)
    if len(assigned_vals) == 1:
        val = assigned_vals[0]
        remaining = ASSIGNED_TARGET_RE.sub('', target_text).strip(' ,，。;；:：')
        reply_body = text if (remaining or bracket_refs) else ''
        if SESSION_CODE_RE.fullmatch(val):
            return _build_session_match(c, val, chatid, reply_body, 'explicit_assign_session', require_known=True)
        if valid_thread_id(val) and (STRONG_THREAD_ID_RE.fullmatch(val) or _is_known_thread_id(c, root, val, chatid)):
            return _build_thread_match(c, val, chatid, reply_body, 'explicit_assign_thread')

    # 3. Leading session code: "A-EBB0 同意按A做" / "回复 A-EBB0：同意"
    m_lead_code = LEADING_SESSION_CODE_RE.fullmatch(target_text)
    if m_lead_code:
        code = m_lead_code.group(1).upper()
        m_orig_lead = LEADING_SESSION_CODE_RE.fullmatch(text)
        if m_orig_lead and m_orig_lead.group(1).upper() == code:
            body = (m_orig_lead.group(2) or '').strip()
        else:
            body = text if ((m_lead_code.group(2) or '').strip() or bracket_refs) else ''
        hit = _build_session_match(c, code, chatid, body, 'leading_session_code', require_known=False)
        if hit is not None:
            return hit

    # 4. Leading threadId / agentid: "threadId: mcp:xxxx 同意按A做"
    m_lead_tid = LEADING_THREAD_ID_RE.fullmatch(target_text)
    if m_lead_tid:
        tid = m_lead_tid.group(1).strip()
        if valid_thread_id(tid):
            m_orig_tid = LEADING_THREAD_ID_RE.fullmatch(text)
            if m_orig_tid and m_orig_tid.group(1).strip() == tid:
                body = (m_orig_tid.group(2) or '').strip()
            else:
                body = text if ((m_lead_tid.group(2) or '').strip() or bracket_refs) else ''
            return _build_thread_match(c, tid, chatid, body, 'leading_thread_id')

    # 5. Unbracketed inline target ID (unique A-XXXX in DB, or unique non-lookup thread ID)
    candidates = {}
    for m in SESSION_CODE_RE.finditer(target_text):
        code = m.group(1).upper()
        ask_row = _lookup_ask_by_session(c, code, chatid)
        if ask_row:
            candidates[ask_row['thread_id']] = ('session', code, ask_row)

    skip_bare_tid = bool(LOOKUP_HISTORY_RE.search(target_text) and not EXEC_ASSIGN_HINT_RE.search(target_text))
    if not skip_bare_tid:
        has_exec_hint = bool(bracket_refs or EXEC_ASSIGN_HINT_RE.search(target_text))
        for m in STRONG_THREAD_ID_RE.finditer(target_text):
            tid = m.group(1).strip()
            if not valid_thread_id(tid):
                continue
            prefixed = tid.lower().startswith(('mcp:', 'thread:', 'import:'))
            if prefixed or _is_known_thread_id(c, root, tid, chatid) or has_exec_hint:
                if tid not in candidates:
                    candidates[tid] = ('thread', tid, _lookup_ask_by_thread(c, tid, chatid))

    if len(candidates) == 1:
        tid, (kind, ident, ask_row) = next(iter(candidates.items()))
        if kind == 'session':
            return {
                'thread_id': ask_row['thread_id'],
                'session_code': ident,
                'title': ask_row['title'] or '',
                'ask_id': ask_row['id'],
                'match_kind': 'inline_registered_session',
                'reply_text': text,
                'quoted_summary': _summarize_quote(ask_row['body'], max_chars=360),
            }
        return _build_thread_match(c, tid, chatid, text, 'inline_thread_id')

    return None


def _queue_control_receipt(c, cid, text, epoch):
    c.execute('INSERT OR IGNORE INTO request_routes VALUES(?,?,?)', (cid, 'control', 'private'))
    c.execute(
        "INSERT OR IGNORE INTO chat_receipts(case_id,phase,state,due,body) VALUES(?,?,'ready',?,?)",
        (cid, 'first', epoch, text),
    )


def intake_reply(c, root, item, epoch):
    """Consume an owner private reply meant for an existing T3 Agent and stage it for forwarding."""
    from business_queue import make_case

    matched = match_reply(c, root, item)
    if not matched:
        return False

    bot_channel = item.get('bot_channel') or 'feiyu'
    if 'error' in matched:
        code = matched.get('session_code') or ''
        if matched['error'] == 'ambiguous_checkpoint':
            msg = '引用内容无法唯一对应断点，请在原私聊引用含选项的完整问题卡。'
        elif matched['error'] == 'conflicting_quotes':
            msg = '引用了多条不同的断点或问题卡，请单独引用其中一条再回复。'
        elif matched['error'] == 'unknown_checkpoint':
            msg = '在当前私聊未找到这张断点卡，请引用原问题卡回复。'
        elif matched['error'] == 'empty_reply':
            msg = f'请在编号后填写要转交原 Agent〔{code}〕的回复内容。'
        elif matched['error'] == 'ambiguous_quoted_threads':
            slots_hint = '、'.join(matched.get('slots') or ())
            if slots_hint:
                msg = f'引用的消息包含多个 Agent 会话（{slots_hint}），请在回复开头指定目标槽位或会话码（例如「{matched["slots"][0]} 继续…」）。'
            else:
                msg = '引用的消息包含多个 Agent 会话，请在回复开头指定目标会话码或会话ID。'
        else:
            msg = f'未找到 Agent 会话码 {code}，请核对编号或直接引用原 Agent 消息回复。'
        cid = make_case(c, item, 'control', category='control', note=msg, bot_channel=bot_channel)
        _queue_control_receipt(c, cid, msg, epoch)
        return True

    # Idempotency check
    if c.execute('SELECT 1 FROM agent_relay_forwards WHERE mid=?', (item['msgid'],)).fetchone():
        return True

    import interactive_cards
    interactive_cards.supersede(c, 'agent_ask', matched['thread_id'])
    interactive_cards.clear_pending_custom_reply(c, bot_channel, item['chatid'], target_ref=matched['thread_id'])
    cid = make_case(
        c, item, 'agent_relay', category='agent_relay',
        note=f'正在转交原 Agent〔{matched["session_code"]}〕（{matched["thread_id"]}）',
        bot_channel=bot_channel,
    )
    c.execute(
        """INSERT INTO agent_relay_forwards(
               mid, case_id, session_code, thread_id, title, ask_id, match_kind,
               reply_text, quoted_summary, state, attempts, due, created_at, updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,'pending',0,?,?,?)""",
        (
            item['msgid'],
            cid,
            matched['session_code'],
            matched['thread_id'],
            matched.get('title') or '',
            matched.get('ask_id'),
            matched['match_kind'],
            matched['reply_text'],
            matched.get('quoted_summary') or '',
            epoch,
            epoch,
            epoch,
        ),
    )
    return True


def build_cold_relay_prompt(targets, extra=''):
    """Build a standardized cold-thread checkpoint distillation prompt referencing (threadId)."""
    refs_str = '、'.join(f'（{t["thread_id"]}）' for t in targets if t.get('thread_id'))
    labels = []
    for t in targets:
        part = f'[{t["slot"]}] ' if t.get('slot') else ''
        if t.get('title'):
            part += t['title']
        elif t.get('thread_id'):
            part += t['thread_id']
        if part:
            labels.append(part.strip())
    label_desc = f'（原会话：{"；".join(labels)}）' if labels else ''
    extra_s = (extra or '').strip()
    extra_clause = f'；并基于该基线继续办理：{extra_s}' if extra_s else ''
    return (
        f'新开：参考{refs_str}从检查点接力{label_desc}：'
        '请勿唤醒原线程；请先通过隔离的 research 子代理（或将 `t3_thread_read` 原始分页落盘到工作区 scratch 做观察遮罩），'
        '仅提炼原线程的最终确认结论、硬约束、授权边界、P4/UE 锁与脏包状态、已否决废案、以及外部证据/原片路径，'
        '跳过中间试错过程，按 `context-engineering-and-compaction` 的 `references/checkpoint-template.md` '
        f'整理生成 `checkpoint.md` 作为精简接力基线{extra_clause}。'
    )


def format_forwarded_message(row, source_item=None, *, references=None):
    code = row['session_code'] or derive_session_code(row['thread_id'])
    received_at = (source_item or {}).get('received_at') or ''
    bot_channel = (source_item or {}).get('bot_channel') or 'private_bot'
    ch_label = '克劳德 / private_bot' if bot_channel == 'private_bot' else '大肥鱼 / feiyu'
    ch_short = '克劳德' if bot_channel == 'private_bot' else '大肥鱼'
    header_parts = [f'会话码：{code}']
    if received_at:
        header_parts.append(f'时间：{received_at}')
    header_parts.append(f'渠道：{ch_label}')
    raw_reply = (row['reply_text'] or '').strip()
    refs = resolve_agent_references(None, None, raw_reply) if references is None else references
    reply_body = CHECKPOINT_INSTRUCTION if CHECKPOINT_CMD_RE.fullmatch(raw_reply) else raw_reply
    lines = [
        f'[来自主人企微私聊回复 · 经{ch_short}自动转交]',
        '（' + ' · '.join(header_parts) + '）',
        '',
        '【主人回复原文】',
        reply_body,
    ]
    ref_guide = format_reference_guidance(refs)
    if ref_guide:
        lines.extend(['', ref_guide])
    quoted = (row['quoted_summary'] or '').strip()
    if quoted:
        lines.extend(['', '【被引用的原问题摘要】', quoted])
    attachments = [
        a for a in ((source_item or {}).get('attachments') or [])
        if isinstance(a, dict) and not a.get('quoted')
    ]
    if attachments:
        lines.extend(['', '【主人随附附件】'])
        for a in attachments:
            name = a.get('display_name') or a.get('type') or '附件'
            lp = a.get('local_path')
            if lp:
                lines.append(f'- {name}: {lp}')
            else:
                lines.append(f'- {name}（状态：{a.get("state") or "unknown"}）')
    return '\n'.join(lines)


def _fallback_to_new_task(root, fwd, reason_text, now):
    """Convert an undeliverable relay case into a standard Feiyu new T3 task with an explanatory note."""
    from business_queue import db, expected, incoming_private_reference, quote_links
    from chat_feedback import enroll

    cid = fwd['case_id']
    code = fwd['session_code'] or derive_session_code(fwd['thread_id'])
    note = f'原 Agent〔{code}〕{reason_text}，已自动转为新任务办理。'
    with db(root, True) as c:
        install(c)
        src = c.execute('SELECT item, epoch FROM sources WHERE mid=?', (fwd['mid'],)).fetchone()
        if not src:
            c.execute(
                "UPDATE agent_relay_forwards SET state='failed', updated_at=?, detail=? WHERE mid=?",
                (now, reason_text, fwd['mid']),
            )
            return False
        item = json.loads(src['item'])
        text = item.get('direct') or ''
        refs = quote_links(c, item)
        count = expected(text)
        if re.search(r'(?:生成|新建|制作|导出|创建)(?:.{0,8})(?:文件|文档|附件)', text) and not re.search(
            r'我.{0,6}(?:会发|发了|已发|会传|上传给你)|(?:用|根据|读取|处理)(?:.{0,6})(?:附件|文件)', text
        ):
            count = 0
        elif not count and not item.get('attachments') and not refs and incoming_private_reference(text):
            count = 1
        c.execute(
            "UPDATE cases SET mode='t3', category='work', expected=?, note=?, related=?, updated=? WHERE id=?",
            (count, note, json.dumps(refs, ensure_ascii=False, sort_keys=True), now, cid),
        )
        c.execute(
            "UPDATE agent_relay_forwards SET state='fallback_new_task', updated_at=?, detail=? WHERE mid=?",
            (now, reason_text, fwd['mid']),
        )
        enroll(c, root, cid, item, src['epoch'])
    return True


def _format_forwarded_receipt(fwd):
    tid = fwd['thread_id']
    code = fwd['session_code'] or derive_session_code(tid)
    title = clean_title(fwd['title'] or '')
    if fwd['match_kind'] == 'card':
        return f'已转交原 Agent〔{code}〕（已选：{fwd["reply_text"].removeprefix("主人选择：")}）· 会话ID：{tid}'
    head = f'已转交原 Agent〔{code}〕（{title}）。' if title else f'已转交原 Agent〔{code}〕。'
    return f'{head}\n会话ID：{tid}' if tid else head


def next_due(c, now=None):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_relay_forwards'").fetchone():
        return None
    row = c.execute(
        "SELECT MIN(due) FROM agent_relay_forwards WHERE state='pending'"
    ).fetchone()
    return row[0] if row and row[0] is not None else None


def process_pending(root, *, now=None):
    """Process pending Agent-relay forwards outside DB write locks.

    Returns {'forwarded': int, 'fallback': int, 'deferred': int}.
    """
    from business_queue import db
    import chat_feedback

    now_ts = time.time() if now is None else float(now)
    summary = {'forwarded': 0, 'fallback': 0, 'deferred': 0}

    with db(root) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_relay_forwards'").fetchone():
            return summary
        # Recover stale 'checking' rows (read-only phase) if a previous daemon exited mid-check.
        stale_checking = c.execute(
            "SELECT mid FROM agent_relay_forwards WHERE state='checking' AND updated_at<=?",
            (now_ts - STALE_SENDING_SECONDS,),
        ).fetchall()
    if stale_checking:
        with db(root, True) as c:
            c.execute(
                "UPDATE agent_relay_forwards SET state='pending', due=?, updated_at=? WHERE state='checking' AND updated_at<=?",
                (now_ts, now_ts, now_ts - STALE_SENDING_SECONDS),
            )

    with db(root) as c:
        pending = c.execute(
            "SELECT * FROM agent_relay_forwards WHERE state='pending' AND due<=? ORDER BY created_at, mid LIMIT 16",
            (now_ts,),
        ).fetchall()
    if not pending:
        return summary

    for fwd in pending:
        mid = fwd['mid']
        cid = fwd['case_id']
        tid = fwd['thread_id']
        code = fwd['session_code'] or derive_session_code(tid)

        # Wait briefly if mixed message attachments are still downloading
        with db(root) as c:
            src_row = c.execute('SELECT item FROM sources WHERE mid=?', (mid,)).fetchone()
        source_item = json.loads(src_row['item']) if src_row else {}
        settling = any(
            a.get('state') in ('processing', 'pending', 'downloading', 'queued')
            for a in (source_item.get('attachments') or [])
            if isinstance(a, dict) and not a.get('quoted')
        )
        if settling and (now_ts - float(fwd['created_at'])) < ATTACHMENT_SETTLE_GRACE_SECONDS:
            with db(root, True) as c:
                c.execute(
                    "UPDATE agent_relay_forwards SET due=?, updated_at=? WHERE mid=? AND state='pending'",
                    (now_ts + 1.0, now_ts, mid),
                )
            summary['deferred'] += 1
            continue

        # Claim into 'checking' (read-only check phase)
        with db(root, True) as c:
            claimed = c.execute(
                "UPDATE agent_relay_forwards SET state='checking', attempts=attempts+1, updated_at=? WHERE mid=? AND state='pending'",
                (now_ts, mid),
            ).rowcount
        if not claimed:
            continue
        attempt = int(fwd['attempts']) + 1

        # 1. Verify T3 server health first so transient server hiccups never trigger false "not found" fallback.
        srv = t3_client.server_status(root)
        if not srv.get('ok'):
            if attempt >= MAX_FORWARD_RETRIES:
                if _fallback_to_new_task(root, fwd, 'T3 服务暂不可达', now_ts):
                    summary['fallback'] += 1
            else:
                backoff = min(30.0, 5.0 * attempt)
                with db(root, True) as c:
                    c.execute(
                        "UPDATE agent_relay_forwards SET state='pending', due=?, updated_at=?, detail=? WHERE mid=?",
                        (now_ts + backoff, now_ts, f't3_server_unavailable:{srv.get("reason")}', mid),
                    )
                summary['deferred'] += 1
            continue

        # 2. Check target thread existence & archived status
        thread_obj = None
        show_err = None
        try:
            info = t3_client.show_thread(root, tid, messages=1, timeout=15)
            thread_obj = info.get('thread') if isinstance(info, dict) else None
        except Exception as exc:
            show_err = exc

        if show_err is not None or not isinstance(thread_obj, dict):
            # Re-verify server is still up; if server dropped mid-call, defer instead of falling back immediately.
            if not t3_client.server_status(root).get('ok') and attempt < MAX_FORWARD_RETRIES:
                backoff = min(30.0, 5.0 * attempt)
                with db(root, True) as c:
                    c.execute(
                        "UPDATE agent_relay_forwards SET state='pending', due=?, updated_at=?, detail=? WHERE mid=?",
                        (now_ts + backoff, now_ts, 't3_show_transient_error', mid),
                    )
                summary['deferred'] += 1
                continue
            if _fallback_to_new_task(root, fwd, '原线程不存在', now_ts):
                summary['fallback'] += 1
            continue

        if thread_obj.get('archived'):
            if _fallback_to_new_task(root, fwd, '原线程已归档', now_ts):
                summary['fallback'] += 1
            continue

        # 3. Transition to 'sending' right before invoking T3 `send_message` (wait=False, default mode='auto' steers running turns)
        with db(root, True) as c:
            c.execute(
                "UPDATE agent_relay_forwards SET state='sending', updated_at=? WHERE mid=? AND state='checking'",
                (now_ts, mid),
            )
            refs = resolve_agent_references(c, root, fwd['reply_text'], chatid=source_item.get('chatid') or '')

        payload = format_forwarded_message(fwd, source_item=source_item, references=refs)
        try:
            res = t3_client.send_message(root, tid, payload, wait=False, timeout=30)
        except Exception as exc:
            res = {'exit_code': 1, 'error': f'{type(exc).__name__}:{str(exc)[:180]}'}

        if res.get('exit_code') == 0:
            done_ts = time.time()
            receipt = _format_forwarded_receipt(fwd)
            detail = str(res.get('run_id') or res.get('status') or 'sent')
            with db(root, True) as c:
                c.execute(
                    "UPDATE agent_relay_forwards SET state='forwarded', sent_at=?, updated_at=?, detail=? WHERE mid=?",
                    (done_ts, done_ts, detail[:240], mid),
                )
                c.execute(
                    "UPDATE cases SET category='control', note=?, updated=? WHERE id=?",
                    (f'已转交原 Agent〔{code}〕（{tid}）', done_ts, cid),
                )
                _queue_control_receipt(c, cid, receipt, done_ts)
            chat_feedback.changed.set()
            summary['forwarded'] += 1
        else:
            err_text = str(res.get('error') or f't3_send_exit_{res.get("exit_code")}')
            low_err = err_text.lower()
            if 'archived' in low_err:
                if _fallback_to_new_task(root, fwd, '原线程已归档', time.time()):
                    summary['fallback'] += 1
            elif 'not found' in low_err or 'does not exist' in low_err:
                if _fallback_to_new_task(root, fwd, '原线程不存在', time.time()):
                    summary['fallback'] += 1
            elif attempt < MAX_FORWARD_RETRIES:
                backoff = min(30.0, 5.0 * attempt)
                with db(root, True) as c:
                    c.execute(
                        "UPDATE agent_relay_forwards SET state='pending', due=?, updated_at=?, detail=? WHERE mid=?",
                        (time.time() + backoff, time.time(), err_text[:240], mid),
                    )
                summary['deferred'] += 1
            else:
                logging.warning('Agent relay forward failed after retries (%s -> %s): %s', mid, tid, err_text)
                if _fallback_to_new_task(root, fwd, '转交原线程失败', time.time()):
                    summary['fallback'] += 1

    return summary
