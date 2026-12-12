"""Persistent, owner-private T3 boards. Intake only enqueues exact snapshot targets."""
from contextlib import closing
from hashlib import sha256
import logging
import json
from pathlib import Path
import re
import secrets
import sqlite3
import string
import time
import uuid

import agent_relay
import business_queue as business
import clarifications
import chat_feedback
import model_catalog
import t3_client
import t3_dispatch
import task_controls
from identity import resolve

COMMAND = re.compile(r'^【看状态】(?:\s*(全部|all|待处理|pending))?[。！!\s]*$', re.I)
MARK = re.compile(r'^(?:——\s*)?看板〔(B-[A-Z0-9]{4})〕', re.I | re.M)
SLOTS = r'[A-Z](?![A-Za-z])(?:(?:\s*[,，、]\s*|\s+)[A-Z](?![A-Za-z]))*'
CJK_ALIASES = {
    '详情': 'detail', '进度': 'detail', '状态': 'detail',
    '历史': 'log', '记录': 'log', '上下文': 'log', '展开': 'log_full', '完整记录': 'log_full',
    '归档': 'archive',
    '结算': 'settle',
    '取消': 'cancel', '停下': 'cancel', '停掉': 'cancel',
    '出检查点': 'checkpoint', '整理检查点': 'checkpoint',
    '新开': 'relay', '从检查点接力': 'relay', '检查点接力': 'relay', '接力': 'relay',
}
ASCII_ALIASES = {'settle': 'settle', 'log': 'log'}
ALIASES = {**CJK_ALIASES, **ASCII_ALIASES}
BOARD_RELAY_RE = re.compile(
    rf'^(?:(?:参考|基于|继承|沿用)\s*)?({SLOTS})\s*(?:的\s*)?'
    r'(?:从\s*检查点\s*接力|检查点\s*接力|从\s*检查点\s*继续|检查点\s*继续|出\s*检查点|接力)'
    r'(?:(?:[\s：:,，。！!]+|(?=【))([\s\S]*))?$',
    re.I,
)
RELAY_PREFIX_RE = re.compile(
    r'^(?:[@＠]大肥鱼[\s\u2005\u200b]*)?(?:【新开】|新开(?:\s*[：:]|\s+))[\s：:]*([\s\S]*)$',
    re.I,
)
RELAY_PREFIX_BODY_RE = re.compile(
    rf'^(?:(?:参考|基于|继承|沿用)\s*)?({SLOTS})'
    r'(?:\s*(?:的\s*)?(?P<kw>从\s*检查点\s*接力|检查点\s*接力|从\s*检查点\s*继续|检查点\s*继续|出\s*检查点|接力))?'
    r'(?:(?:(?P<sep>[\s：:,，。！!]+)|(?=【))(?P<extra>[\s\S]*))?$',
    re.I,
)
QUEUED = {'queued', 'heavy_queued', 'resume_queued', 'heavy_resume_queued'}
BUSY = {'running', 'starting', 'preparing', 'launching'}
THREAD_ACTIVE = {'running', 'starting', 'preparing', 'queued', 'waiting'}
THREAD_TERMINAL_ERROR = {'failed', 'error', 'cancelled', 'interrupted'}
ATTENTION = {'awaiting_clarification', 'pending_request', 'waiting_for_answer', 'failed', 'interrupted', 'error'}
DISPLAY_STATUS = {'pending_request': '待响应', 'awaiting_clarification': '待确认', 'running': '运行中',
                  'completed': '已完成，待结算', 'failed': '失败', 'interrupted': '已中断', 'error': '异常',
                  'queued': '排队中', 'heavy_queued': '重槽排队', 'resume_queued': '续办排队',
                  'heavy_resume_queued': '重槽续办排队', 'starting': '启动中', 'launching': '启动中', 'preparing': '准备中'}
FIELDS = ('thread_id', 'case_id', 'session_code', 'title', 'project_title', 'status', 'model')

RELAY_POLL_INTERVAL = 3.0
RELAY_SETTLE_SECONDS = 3.0
RELAY_WAIT_IDLE_TIMEOUT = 7200.0
RELAY_CHECKPOINT_TIMEOUT = 600.0
RELAY_START_GRACE_SECONDS = 60.0
RELAY_MAX_ARCHIVE_ATTEMPTS = 5
RELAY_SERVER_RETRY_SECONDS = 60.0
RELAY_STALE_SEND_SECONDS = 30.0
RELAY_STALE_LAUNCH_SECONDS = 45.0
RELAY_STAGE_LABELS = {
    'init': '核对原线程',
    'wait_idle': '等待原任务结束',
    'send_checkpoint': '下发出检查点',
    'sending_checkpoint': '正在下发检查点',
    'wait_checkpoint': '等待检查点落盘',
    'archive_source': '归档原线程',
    'launch_new': '准备开启新线程',
    'launching_new': '正在开启新线程',
    'done': '已完成',
}


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS status_boards(
        board_id TEXT PRIMARY KEY, bot_channel TEXT, chatid TEXT, sender TEXT,
        body TEXT NOT NULL, body_sha256 TEXT NOT NULL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS status_board_items(
        board_id TEXT REFERENCES status_boards, slot TEXT, thread_id TEXT, case_id TEXT,
        session_code TEXT, title TEXT, project_title TEXT, status TEXT, model TEXT,
        PRIMARY KEY(board_id,slot))""")
    c.execute("""CREATE TABLE IF NOT EXISTS status_board_commands(
        cid TEXT REFERENCES cases(id), board_id TEXT, slot TEXT, action TEXT, prompt TEXT,
        state TEXT DEFAULT 'pending', started REAL, result TEXT, PRIMARY KEY(cid,slot))""")
    c.execute('CREATE INDEX IF NOT EXISTS board_commands_due ON status_board_commands(state,started)')
    c.execute("""CREATE TABLE IF NOT EXISTS status_board_relays(
        cid TEXT NOT NULL REFERENCES cases(id),
        slot TEXT NOT NULL,
        board_id TEXT NOT NULL,
        source_thread_id TEXT NOT NULL,
        source_case_id TEXT NOT NULL DEFAULT '',
        source_title TEXT NOT NULL DEFAULT '',
        source_project_title TEXT NOT NULL DEFAULT '',
        extra_prompt TEXT NOT NULL DEFAULT '',
        override_model_json TEXT NOT NULL DEFAULT '',
        stage TEXT NOT NULL DEFAULT 'init',
        mode TEXT NOT NULL DEFAULT 'hot',
        prev_run_id TEXT NOT NULL DEFAULT '',
        prev_run_count INTEGER NOT NULL DEFAULT 0,
        checkpoint_run_id TEXT NOT NULL DEFAULT '',
        checkpoint_reply TEXT NOT NULL DEFAULT '',
        checkpoint_path TEXT NOT NULL DEFAULT '',
        handoff_prompt TEXT NOT NULL DEFAULT '',
        source_meta_json TEXT NOT NULL DEFAULT '{}',
        new_thread_id TEXT NOT NULL DEFAULT '',
        archive_attempts INTEGER NOT NULL DEFAULT 0,
        stable_sig TEXT NOT NULL DEFAULT '',
        stable_since REAL NOT NULL DEFAULT 0,
        stage_started_at REAL NOT NULL DEFAULT 0,
        next_check_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL DEFAULT 0,
        fallback_reason TEXT NOT NULL DEFAULT '',
        archive_note TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(cid, slot))""")
    c.execute('CREATE INDEX IF NOT EXISTS board_relays_due ON status_board_relays(stage, next_check_at)')
    c.execute('CREATE INDEX IF NOT EXISTS board_relays_source ON status_board_relays(source_thread_id, stage)')


def _parse_segment(raw_seg):
    seg = (raw_seg or '').strip()
    if not seg:
        return None
    seg_core = re.sub(r'^让\s*(?=[A-Z](?![A-Za-z]))', '', seg)
    m_new = RELAY_PREFIX_RE.match(seg_core)
    if m_new:
        body = (m_new.group(1) or '').strip()
        m_body = RELAY_PREFIX_BODY_RE.fullmatch(body)
        if m_body:
            slots = re.findall('[A-Z]', m_body.group(1).upper())
            kw = m_body.group('kw') or ''
            sep = m_body.group('sep') or ''
            extra = (m_body.group('extra') or '').strip()
            # Never hijack ordinary English sentences like "新开：I want to build a tool".
            if (
                len(slots) == 1
                and not kw
                and extra
                and re.match(r'^[A-Za-z]', extra)
                and not re.search(r'[：:,，。！!]', sep)
            ):
                return None
            return slots, 'relay', extra, True
        return None

    cjk_verbs = '|'.join(CJK_ALIASES)
    ascii_verbs = '|'.join(ASCII_ALIASES)

    m = re.fullmatch(rf'({cjk_verbs})\s*({SLOTS})[。！!\s]*', seg_core, re.I)
    if m:
        verb, slots = m.groups()
        return re.findall('[A-Z]', slots.upper()), CJK_ALIASES[verb], '', True

    m = re.fullmatch(rf'({ascii_verbs})\s+({SLOTS})[。！!\s]*', seg_core, re.I)
    if m:
        verb, slots = m.groups()
        return re.findall('[A-Z]', slots.upper()), ASCII_ALIASES[verb.lower()], '', True

    m = re.fullmatch(rf'(?:给\s*)?({SLOTS})\s*({cjk_verbs})[。！!\s]*', seg_core, re.I)
    if m:
        slots, verb = m.groups()
        return re.findall('[A-Z]', slots.upper()), CJK_ALIASES[verb], '', True

    m = re.fullmatch(rf'({SLOTS})\s+({ascii_verbs})[。！!\s]*', seg_core, re.I)
    if m:
        slots, verb = m.groups()
        return re.findall('[A-Z]', slots.upper()), ASCII_ALIASES[verb.lower()], '', True

    m = re.fullmatch(
        rf'(?:(?:给|参考|基于|继承|沿用)\s*)?({SLOTS})\s*'
        r'(?:(?:的\s*)?(?:(?:从\s*检查点\s*|检查点\s*|接力\s*)?新开(?:\s*(?:接力|继续|从\s*检查点\s*接力|检查点\s*接力))?'
        r'|从\s*检查点\s*接力|检查点\s*接力|从\s*检查点\s*继续|检查点\s*继续|接力))'
        r'(?:(?:[\s：:,，。！!]+|(?=【))([\s\S]*))?',
        seg_core,
        re.I,
    )
    if m:
        slots, extra = m.groups()
        return re.findall('[A-Z]', slots.upper()), 'relay', (extra or '').strip(), True

    # Free-form instructions ("A: hello", "给 A 发：按计划", "A I agree").
    targets = r'[A-Z](?![A-Za-z])(?:\s*[,，、]\s*[A-Z](?![A-Za-z]))*'
    m = re.fullmatch(rf'(?:给\s*)?({targets})\s*(?:发\s*[:：]?\s*|[:：]\s*)(.+)', seg_core, re.S | re.I)
    if m:
        slots, prompt = m.groups()
        prompt = prompt.strip()
        action = ALIASES.get(prompt.rstrip('。！!').lower(), 'send')
        return re.findall('[A-Z]', slots.upper()), action, (prompt if action == 'send' else ''), True

    m = re.fullmatch(rf'(?:给\s*)?({targets})\s+(.+)', seg_core, re.S | re.I)
    if not m:
        return None
    slots, prompt = m.groups()
    prompt = prompt.strip()
    action = ALIASES.get(prompt.rstrip('。！!').lower(), 'send')
    return re.findall('[A-Z]', slots.upper()), action, (prompt if action == 'send' else ''), action != 'send'


def _split_subsegments(chunk):
    chunk = (chunk or '').strip()
    if not chunk:
        return []
    # 1. Inline explicit delimiters: ; / ； / | / ｜ / ///
    parts = [p.strip() for p in re.split(r'\s*(?:[；;|｜]|///)\s*', chunk) if p.strip()]
    if len(parts) >= 2:
        sub = [_parse_segment(p) for p in parts]
        if all(sub):
            return sub
    # 2. Line-by-line when every non-empty line is a self-contained board command.
    lines = [ln.strip() for ln in chunk.splitlines() if ln.strip()]
    if len(lines) >= 2:
        sub = [_parse_segment(ln) for ln in lines]
        if all(sub) and (
            all(item[3] for item in sub)
            or not any(ln.endswith((':', '：')) for ln in lines[:-1])
        ):
            return sub
    # 3. Enumeration delimiters (、/，/,) ONLY when every segment is an explicit action/colon command.
    enum_parts = [p.strip() for p in re.split(r'\s*[、，,]\s*', chunk) if p.strip()]
    if len(enum_parts) >= 2:
        sub = [_parse_segment(p) for p in enum_parts]
        if all(sub) and all(item[3] for item in sub):
            return sub
    single = _parse_segment(chunk)
    return [single] if single else []


def parse_controls(text):
    raw = (text or '').strip()
    if not raw:
        return []
    # 0. Dedicated separator lines (--- / === / ///) allow multi-line prompts inside each block.
    blocks = [b.strip() for b in re.split(r'\r?\n\s*(?:---+|===+|///+)\s*\r?\n', raw) if b.strip()]
    if len(blocks) >= 2:
        items = []
        for blk in blocks:
            sub = _split_subsegments(blk)
            if not sub:
                items = []
                break
            items.extend(sub)
        if items:
            return [(slots, action, prompt) for slots, action, prompt, _ in items]
    return [(slots, action, prompt) for slots, action, prompt, _ in _split_subsegments(raw)]


def parse_control(text):
    items = parse_controls(text)
    if len(items) != 1:
        return [], '', ''
    return items[0]


def is_board_quote(quote):
    return isinstance(quote, str) and bool(MARK.search(quote) or quote.startswith('【看状态】t3 server '))


def _resolve_board_id(c, scope, board_quotes):
    ids = set()
    for quote in board_quotes:
        quote = quote.removesuffix('…').removesuffix('...').rstrip()
        mark = MARK.search(quote)
        if mark:
            ids.update(r[0] for r in c.execute(
                'SELECT board_id FROM status_boards WHERE bot_channel=? AND chatid=? AND sender=? AND board_id=? LIMIT 2',
                (*scope, mark[1].upper())))
            continue
        if len(quote) < 18:
            continue
        direct_hits = [r[0] for r in c.execute(
            'SELECT board_id FROM status_boards WHERE bot_channel=? AND chatid=? AND sender=? AND substr(body,1,length(?))=? LIMIT 2',
            (*scope, quote, quote))]
        if direct_hits:
            ids.update(direct_hits)
            continue
        q_norm = agent_relay._normalize_for_match(quote)
        if len(q_norm) < 18:
            continue
        for r in c.execute(
            'SELECT board_id, body FROM status_boards WHERE bot_channel=? AND chatid=? AND sender=? ORDER BY rowid DESC LIMIT 30',
            scope,
        ):
            if agent_relay._normalize_for_match(r[1]).startswith(q_norm):
                ids.add(r[0])
                if len(ids) >= 2:
                    break
    return next(iter(ids)) if len(ids) == 1 else ''


def _board_items_map(c, board):
    return {
        r[0]: dict(r)
        for r in c.execute(
            'SELECT slot, thread_id, case_id, session_code, title, project_title, status, model '
            'FROM status_board_items WHERE board_id=?',
            (board,),
        )
    }


def resolve_board_relay(c, root, item, channel):
    """Board relay commands are handled end-to-end by status_board.intake's state machine."""
    return None


def intake(c, root, item, epoch, channel):
    text = (item.get('direct') or '').strip()
    trigger = COMMAND.fullmatch(text)
    quotes = [q.strip() for q in item.get('quotes', []) if isinstance(q, str)]
    board_quotes = [q for q in quotes if is_board_quote(q)]
    reserved = re.match(r'^(?:[@＠]大肥鱼\s*)?【看状态】', text)
    if not reserved and not board_quotes:
        return False
    controls = []
    if board_quotes and not reserved:
        controls = parse_controls(text)
        if not controls and agent_relay.FORCE_NEW_TASK_RE.match(text):
            # Ordinary "新开：..." / "【新任务】..." quoting the board -> let business_queue handle it.
            return False
    if (item.get('chattype') != 'single' or item['sender'] != item['chatid']
            or channel not in ('private_bot', 'feiyu') or not resolve(root, item['sender'])['is_owner']):
        return True
    cid = business.make_case(c, item, 'control', category='control', bot_channel=channel)
    scope = (channel, item['chatid'], item['sender'])
    board = ''
    if trigger:
        rows_to_insert = [(cid, '', '', 'board', (trigger[1] or '').lower())]
    else:
        board = _resolve_board_id(c, scope, board_quotes)
        items_by_slot = _board_items_map(c, board) if board else {}
        available = set(items_by_slot)
        rows_to_insert = []
        seen_slots = set()
        duplicate_slot = ''
        for slots, action, prompt in controls:
            for slot in dict.fromkeys(slots):
                if slot in seen_slots:
                    duplicate_slot = slot
                    break
                seen_slots.add(slot)
                rows_to_insert.append((cid, board, slot, action, prompt))
            if duplicate_slot:
                break
        if duplicate_slot:
            agent_relay._queue_control_receipt(c, cid, f'同一条消息里对槽位 [{duplicate_slot}] 重复下达了多条指令，请分开发送后再试。', epoch)
            return True
        if not board or not rows_to_insert or not seen_slots <= available:
            agent_relay._queue_control_receipt(c, cid, '请发送【看状态】，再引用本条看板并指定有效字母，例如「A 详情」「A、B 新开」或「A 出检查点；B 新开；C 取消」。', epoch)
            return True
        # Validate explicit model overrides on relay commands up front with zero side effects.
        for _, _, _, action, prompt in rows_to_insert:
            if action == 'relay' and prompt:
                try:
                    model_catalog.owner_override(root, {'direct': prompt})
                except (model_catalog.UnavailableChoice, model_catalog.ConflictingChoice) as exc:
                    agent_relay._queue_control_receipt(c, cid, str(exc), epoch)
                    return True
        # Fast-fail when every requested relay slot lacks an associated T3 thread.
        if all(action == 'relay' for _, _, _, action, _ in rows_to_insert):
            missing_lines = [
                f'[{slot}] 尚无关联的 T3 线程，无法出检查点并新开接力。'
                for _, _, slot, _, _ in rows_to_insert
                if not items_by_slot.get(slot, {}).get('thread_id')
            ]
            if len(missing_lines) == len(rows_to_insert):
                agent_relay._queue_control_receipt(c, cid, '\n'.join(missing_lines), epoch)
                return True
    c.executemany('INSERT OR IGNORE INTO status_board_commands(cid,board_id,slot,action,prompt) VALUES(?,?,?,?,?)',
                  rows_to_insert)
    return True


def jobs(root):
    path = Path(root, 'local-tasks.sqlite3')
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as c:
        c.row_factory = sqlite3.Row
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='t3_jobs'").fetchone():
            return []
        return [dict(r) for r in c.execute("""SELECT msgid,state,updated,t3_thread_id,t3_project_id,
             execution_slot,requested_model,t3_archived_at FROM t3_jobs""")]


def projection(root, thread_id=None):
    if not (t3_client.t3_home(root) / 'userdata/statev2.sqlite').is_file():
        return None
    with closing(t3_client._projection(root)) as c:
        query = """SELECT t.thread_id,t.title,p.title project_title,
            CASE WHEN r.status='completed' THEN COALESCE(r.completed_at,t.updated_at) ELSE t.updated_at END updated_at,
            r.status, COALESCE(json_extract(r.payload_json,'$.modelSelection.model'),
                               json_extract(t.payload_json,'$.modelSelection.model')) model,
            CASE WHEN json_extract(t.payload_json,'$.settledAt') IS NOT NULL THEN 'settled'
                 ELSE json_extract(t.payload_json,'$.settledOverride') END settled,
            EXISTS(SELECT 1 FROM orchestration_v2_projection_runtime_requests q
                   WHERE q.thread_id=t.thread_id AND q.status IN ('pending','waiting')) pending
            FROM orchestration_v2_projection_threads t JOIN projection_projects p ON p.project_id=t.project_id
            LEFT JOIN orchestration_v2_projection_runs r ON r.run_id=(
                SELECT r2.run_id FROM orchestration_v2_projection_runs r2 WHERE r2.thread_id=t.thread_id
                ORDER BY (r2.status IN ('running','starting','preparing')) DESC, r2.ordinal DESC LIMIT 1)
            WHERE t.deleted_at IS NULL AND t.archived_at IS NULL AND p.deleted_at IS NULL AND p.archived_at IS NULL
            AND t.thread_id NOT LIKE 'thread:delegated-task:%'
            AND COALESCE(json_extract(t.payload_json,'$.lineage.relationshipToParent'),
                         json_extract(t.payload_json,'$.relationship_to_parent'),'')<>'subagent'"""
        if thread_id is not None:
            query += ' AND t.thread_id=?'
        rows = c.execute(query, (thread_id,) if thread_id is not None else ())
        return {r['thread_id']: dict(r) for r in rows}


def collect(root, mode):
    threads = projection(root)
    items = {k: dict(v) for k, v in (threads or {}).items()}
    local = jobs(root)
    project_titles = {p['project_id']: p['title'] for p in t3_client.list_active_projects(root)}
    local_ids = {j['msgid'] for j in local}
    with business.db(root) as c:
        cases = {r['id']: dict(r) for r in c.execute("SELECT id,title,category,updated FROM cases WHERE mode='t3' OR category='awaiting_clarification'")}
        for job in local:
            tid = job['t3_thread_id'] or ''
            cid = job['msgid']
            project = job['t3_project_id']
            if not tid and threads is not None and project and project not in project_titles:
                continue
            if job['t3_archived_at'] or tid.startswith('thread:delegated-task:') or (tid and threads is not None and tid not in threads):
                continue
            item = items.setdefault(tid or cid, dict(thread_id=tid, title=cases.get(cid, {}).get('title') or cid,
                                    project_title=project_titles.get(project) or project or '肥鱼任务', updated_at=job['updated']))
            if job['state'] in ATTENTION | QUEUED or not item.get('status'):
                item['status'] = job['state']
            item.update(case_id=cid, model=item.get('model') or job['requested_model'])
        represented = {i.get('case_id') for i in items.values()}
        for row in cases.values():
            if row['category'] == 'awaiting_clarification' and row['id'] not in represented:
                if row['id'] in local_ids:
                    continue
                items[row['id']] = dict(case_id=row['id'], title=row['title'], updated_at=row['updated'],
                                        project_title='肥鱼任务', status='awaiting_clarification')
        codes = dict(c.execute('SELECT thread_id,session_code FROM agent_outbound_asks ORDER BY id'))
    ranked = []
    for item in items.values():
        status = 'pending_request' if item.get('pending') else item.get('status')
        item['status'] = status
        updated = item['updated_at']
        ts = updated if isinstance(updated, (float, int)) else t3_dispatch._parse_iso_epoch(updated) or 0
        if status in ATTENTION:
            rank = 0
        elif status in BUSY | QUEUED:
            rank = 1
        elif (status == 'completed' and item.get('settled') != 'settled'
              and (mode in ('all', '全部') or ts >= time.time() - 86400)):
            rank = 2
        else:
            continue
        if mode in ('pending', '待处理') and rank != 0:
            continue
        tid = item.get('thread_id')
        item['session_code'] = (codes.get(tid) or agent_relay.derive_session_code(tid)) if tid else ''
        ranked.append((rank, -ts, item.get('thread_id') or item.get('case_id'), item))
    heavy, light = t3_dispatch.slot_limits(t3_client.load_config(root))
    active = [j for j in local if j['state'] in BUSY]
    h = sum(j['execution_slot'] in t3_dispatch.HEAVY_SLOTS for j in active)
    ready = t3_client.server_status(root)['ok']
    head = f"t3 server {'在线' if ready else '不可用'} · 重槽 {h}/{heavy} · 轻槽 {len(active)-h}/{light} · 排队 {sum(j['state'] in QUEUED for j in local)}"
    if threads is None:
        head += '（T3 状态库缺失，仅显示桥接事项）'
    return head, [r[-1] for r in sorted(ranked)[:26 if mode in ('all','全部') else 12]]


def load_context_watch(root):
    try:
        data = json.loads((Path(root) / 'context-watch-status.json').read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    threads = data.get('threads') if isinstance(data, dict) else None
    return threads if isinstance(threads, dict) else {}


def _context_badge(entry):
    if not isinstance(entry, dict) or entry.get('risk_level') not in ('watch', 'high_cold_risk'):
        return ''
    used, window = entry.get('used_tokens'), entry.get('context_window')
    if type(used) is not int or used < 0:
        return ''
    size = f'{(used + 500) // 1000}K'
    if type(window) is int and 0 < window < 500000:
        size += f'/{(window + 500) // 1000}K'
    tag = '冷风险' if entry['risk_level'] == 'high_cold_risk' else (
        '高水位' if entry.get('classification') == 'standard' else '保护')
    return f' [{size}·{tag}]'


def freeze(c, case, header, rows, watch=None):
    for _ in range(32):
        board = 'B-' + ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
        if not c.execute('SELECT 1 FROM status_boards WHERE board_id=?', (board,)).fetchone():
            break
    else:
        raise RuntimeError('看板编号分配失败，请再试一次')
    lines = ['【看状态】' + header]
    records = []
    for letter, item in zip(string.ascii_uppercase, rows):
        records.append((board, letter, *(item.get(k) or '' for k in FIELDS)))
        def label(key):
            return ' '.join(str(item.get(key) or '').split()).encode()[:160].decode(errors='ignore')
        status_text = DISPLAY_STATUS.get(item['status'], label('status'))
        model_text = label('model')
        badge = _context_badge(watch.get(item.get('thread_id'))) if watch else ''
        meta = f"状态：{status_text}"
        if model_text:
            meta += f" | 模型：{model_text}"
        if badge:
            meta += badge
        lines.append('')
        lines.append(f"[{letter}] {label('project_title')} · {label('title')}")
        lines.append(f"    {meta}")
    if not records:
        lines.append('')
        lines.append('当前没有符合条件的事项。')
    lines.append('')
    lines.append(f'—— 看板〔{board}〕')
    lines.append(
        '引用本条回复：「A 详情/进度」「A 继续...」「A、B 新开」「A 出检查点」「B 取消/停下」「C 归档」'
        '（新开自动出检查点→归档→继承项目与模型转交；支持无空格及用「；」/换行混发多条，如「A 出检查点；B 新开；C 取消」）'
    )
    body = '\n'.join(lines)
    c.execute('INSERT INTO status_boards VALUES(?,?,?,?,?,?)', (board, case['bot_channel'], case['chat'],
              case['sender'], body, sha256(body.encode()).hexdigest()))
    c.executemany('INSERT INTO status_board_items VALUES(?,?,?,?,?,?,?,?,?)', records)
    return body


def _relay_cfg_float(root, key, default):
    raw = t3_client.load_config(root).get(key)
    try:
        val = float(raw) if raw is not None else float(default)
        return max(0.0, val)
    except (TypeError, ValueError):
        return float(default)


def _normalize_options_dict(raw):
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and k.strip() and v is not None and str(v).strip():
                out[k.strip()] = v
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                k = entry.get('id') or entry.get('key')
                v = entry.get('value')
                if isinstance(k, str) and k.strip() and v is not None and str(v).strip():
                    out[k.strip()] = v
    return out


def _strip_model_only_extra(extra):
    """Strip pure model-override tags/clauses when checking if extra carries real task text."""
    text = (extra or '').strip()
    if not text:
        return ''
    cleaned = model_catalog.TAG_SPEC.sub(' ', text).strip(' ，,。；;：:\t\r\n')
    if not cleaned:
        return ''
    m_imp = model_catalog.IMPERATIVE_MODEL.fullmatch(cleaned)
    if m_imp:
        return ''
    return text


_CKPT_MD_LINK_RE = re.compile(r'\[[^\]]*\]\((?:file:///|file://)?([^)\r\n]*checkpoint[^)\r\n]*\.md)\)', re.I)
_CKPT_ABS_PATH_RE = re.compile(
    r'(?:file:///)?([A-Za-z]:[\\/][^\s`"\'<>()\[\]{}，,。；;！？!]*checkpoint[^\s`"\'<>()\[\]{}，,。；;！？!]*\.md)',
    re.I,
)
_CKPT_REL_PATH_RE = re.compile(
    r'`([^`\r\n]*checkpoint[^`\r\n]*\.md)`|\b([A-Za-z0-9_./\\-]*checkpoint[A-Za-z0-9_.-]*\.md)\b',
    re.I,
)
_HANDOFF_HEADING_RE = re.compile(
    r'(?:开局提示词|新线程提示词|新会话提示词|接力提示词|复制喂给新线程|直接复制(?:喂给|发给)新线程|starter\s*prompt|handoff\s*prompt)',
    re.I,
)
_FENCED_BLOCK_RE = re.compile(r'(`{3,4})([^\r\n`]*)\r?\n([\s\S]*?)\r?\n\1(?:\s|$)')


def parse_checkpoint_reply(reply_text):
    """Extract (checkpoint_path, handoff_prompt) from a checkpoint turn's assistant reply."""
    text = (reply_text or '').strip()
    if not text:
        return '', ''

    ckpt_path = ''
    for pattern in (_CKPT_MD_LINK_RE, _CKPT_ABS_PATH_RE):
        m = pattern.search(text)
        if m:
            ckpt_path = m.group(1).strip().rstrip('.,;:，。；：')
            break
    if not ckpt_path:
        m = _CKPT_REL_PATH_RE.search(text)
        if m:
            ckpt_path = (m.group(1) or m.group(2) or '').strip()

    handoff = ''
    heading = _HANDOFF_HEADING_RE.search(text)
    if heading:
        tail = text[heading.end():]
        m_fence = _FENCED_BLOCK_RE.search(tail)
        if m_fence:
            handoff = (m_fence.group(3) or '').strip()
        else:
            first_nl = tail.find('\n')
            first_line = tail if first_nl == -1 else tail[:first_nl]
            rest_lines = '' if first_nl == -1 else tail[first_nl + 1:]
            m_colon = re.search(r'[：:]\s*([^\r\n]*)$', first_line)
            if m_colon:
                inline = m_colon.group(1).strip('*_` \t\r')
            elif not rest_lines.strip():
                inline = re.sub(r'^[：:\s*_`#－—-]+', '', first_line).strip('*_` \t\r')
            else:
                inline = ''
            cleaned_tail = (inline + '\n' + rest_lines).strip() if inline else rest_lines.strip()
            lines = [re.sub(r'^\s*>\s?', '', ln) for ln in cleaned_tail.splitlines()]
            handoff = '\n'.join(lines).strip()
    else:
        blocks = list(_FENCED_BLOCK_RE.finditer(text))
        for blk in reversed(blocks):
            lang = (blk.group(2) or '').strip().lower()
            body = (blk.group(3) or '').strip()
            if lang not in ('json',) and len(body) >= 10:
                handoff = body
                break

    if len(handoff) > 6000:
        handoff = handoff[:6000].rstrip() + '\n…'
    return ckpt_path, handoff


def _read_source_metadata(root, thread_id):
    """Read source thread's project, worktree, modes, and model from local T3 projection DB."""
    meta = {}
    if not thread_id or not (t3_client.t3_home(root) / 'userdata/statev2.sqlite').is_file():
        return meta
    try:
        with closing(t3_client._projection(root)) as conn:
            proj_cols = {r[1] for r in conn.execute('PRAGMA table_info(projection_projects)')}
            ws_expr = 'p.workspace_root' if 'workspace_root' in proj_cols else "'' AS workspace_root"
            row = conn.execute(
                f"""SELECT t.thread_id, t.title, t.project_id, t.payload_json, t.archived_at, t.deleted_at,
                           p.title AS project_title, {ws_expr}
                    FROM orchestration_v2_projection_threads t
                    LEFT JOIN projection_projects p ON p.project_id=t.project_id
                    WHERE t.thread_id=? LIMIT 1""",
                (thread_id,),
            ).fetchone()
            if row:
                payload = json.loads(row['payload_json']) if row['payload_json'] else {}
                sel = payload.get('modelSelection') or {}
                meta.update({
                    'thread_id': row['thread_id'],
                    'title': row['title'] or payload.get('title') or '',
                    'project_id': row['project_id'] or payload.get('projectId') or '',
                    'project_title': row['project_title'] or '',
                    'workspace_root': row['workspace_root'] or '',
                    'archived_at': row['archived_at'] or payload.get('archivedAt'),
                    'deleted_at': row['deleted_at'] or payload.get('deletedAt'),
                    'worktreePath': payload.get('worktreePath'),
                    'branch': payload.get('branch'),
                    'runtimeMode': payload.get('runtimeMode'),
                    'interactionMode': payload.get('interactionMode'),
                    'provider': sel.get('instanceId') or payload.get('providerInstanceId') or '',
                    'model': sel.get('model') or payload.get('model') or '',
                    'options': _normalize_options_dict(sel.get('options')),
                })
            run_cols = {r[1] for r in conn.execute('PRAGMA table_info(orchestration_v2_projection_runs)')}
            prov_expr = 'provider_instance_id' if 'provider_instance_id' in run_cols else "'' AS provider_instance_id"
            run = conn.execute(
                f"""SELECT run_id, status, {prov_expr}, payload_json
                    FROM orchestration_v2_projection_runs
                    WHERE thread_id=? ORDER BY ordinal DESC LIMIT 1""",
                (thread_id,),
            ).fetchone()
            if run:
                rpayload = json.loads(run['payload_json']) if run['payload_json'] else {}
                rsel = rpayload.get('modelSelection') or {}
                r_prov = run['provider_instance_id'] or rsel.get('instanceId')
                r_model = rsel.get('model') or rpayload.get('model')
                r_opts = _normalize_options_dict(rsel.get('options'))
                if r_prov:
                    meta['provider'] = r_prov
                if r_model:
                    meta['model'] = r_model
                if r_opts:
                    meta['options'] = r_opts
                meta['run_id'] = run['run_id']
                meta['run_status'] = run['status']
    except (OSError, ValueError, sqlite3.Error):
        pass
    return meta


def _merge_thread_metadata(meta, thread):
    if not isinstance(thread, dict):
        return meta
    merged = dict(meta or {})
    sel = thread.get('modelSelection') or {}
    for src_key, dst_key in (
        ('projectId', 'project_id'),
        ('title', 'title'),
        ('worktreePath', 'worktreePath'),
        ('branch', 'branch'),
        ('runtimeMode', 'runtimeMode'),
        ('interactionMode', 'interactionMode'),
    ):
        val = thread.get(src_key)
        if val is not None and val != '':
            merged[dst_key] = val
    prov = sel.get('instanceId') or thread.get('providerInstanceId')
    mdl = sel.get('model') or thread.get('model')
    opts = _normalize_options_dict(sel.get('options'))
    if prov and not merged.get('provider'):
        merged['provider'] = prov
    if mdl and not merged.get('model'):
        merged['model'] = mdl
    if opts and not merged.get('options'):
        merged['options'] = opts
    return merged


def _resolve_target_project(root, source_meta):
    projects = t3_client.list_active_projects(root)
    by_id = {p['project_id']: p for p in projects if p.get('project_id')}
    src_pid = (source_meta or {}).get('project_id') or ''
    if src_pid and src_pid in by_id:
        proj = by_id[src_pid]
        return proj['project_id'], proj.get('title') or source_meta.get('project_title') or src_pid, proj.get('workspace_root') or '', ''
    if src_pid and (t3_client.t3_home(root) / 'userdata/statev2.sqlite').is_file():
        try:
            with closing(t3_client._projection(root)) as conn:
                proj_cols = {r[1] for r in conn.execute('PRAGMA table_info(projection_projects)')}
                ws_expr = 'workspace_root' if 'workspace_root' in proj_cols else "'' AS workspace_root"
                row = conn.execute(
                    f'SELECT project_id, title, {ws_expr} FROM projection_projects '
                    'WHERE project_id=? AND deleted_at IS NULL AND archived_at IS NULL LIMIT 1',
                    (src_pid,),
                ).fetchone()
                if row:
                    return row['project_id'], row['title'] or source_meta.get('project_title') or src_pid, row['workspace_root'] or '', ''
        except (OSError, sqlite3.Error):
            pass
    cfg = t3_client.load_config(root)
    fallback_pid = cfg.get('t3_project_id') or (projects[0]['project_id'] if projects else '')
    fallback_proj = by_id.get(fallback_pid, {})
    fallback_title = fallback_proj.get('title') or cfg.get('t3_project_title') or '肥鱼任务'
    fallback_ws = fallback_proj.get('workspace_root') or cfg.get('tasks_root') or ''
    note = f'原项目不可用，已落至「{fallback_title}」' if src_pid else ''
    return fallback_pid, fallback_title, fallback_ws, note


def _resolve_target_model(root, source_meta, override_spec=None):
    if override_spec and override_spec.get('provider') and override_spec.get('model'):
        return {
            'provider': override_spec['provider'],
            'model': override_spec['model'],
            'options': _normalize_options_dict(override_spec.get('options')),
            'note': '',
        }

    catalog = t3_client.live_catalog(root) or {}
    models = catalog.get('models') or []
    providers = catalog.get('providers') or {}

    def _fit_catalog(provider, model, raw_options):
        if not model:
            return None
        opts = _normalize_options_dict(raw_options)
        if not models:
            p = provider or ('antigravity' if str(model).lower().startswith(('gemini', 'claude')) else 'codex')
            return {'provider': p, 'model': model, 'options': opts}
        entry = next(
            (row for row in models
             if row['id'].lower() == str(model).lower()
             and (not provider or row['provider'] == provider)
             and providers.get(row['provider'], {}).get('enabled', True)),
            None,
        )
        if entry is None:
            return None
        clean_opts = {}
        opt_id = entry.get('option_id')
        efforts = entry.get('efforts') or []
        if opt_id:
            want_eff = opts.get(opt_id)
            if want_eff in efforts:
                clean_opts[opt_id] = want_eff
            else:
                automatic = [e for e in efforts if e != 'persistent']
                if automatic:
                    default = entry.get('default')
                    clean_opts[opt_id] = default if default in automatic else automatic[0]
        tier = opts.get('serviceTier')
        if tier and tier in (entry.get('service_tiers') or []):
            clean_opts['serviceTier'] = tier
        return {'provider': entry['provider'], 'model': entry['id'], 'options': clean_opts}

    src_prov = (source_meta or {}).get('provider') or ''
    src_model = (source_meta or {}).get('model') or ''
    src_opts = _normalize_options_dict((source_meta or {}).get('options'))
    matched = _fit_catalog(src_prov, src_model, src_opts)
    if matched:
        return {**matched, 'note': ''}

    cfg = t3_client.load_config(root)
    fallbacks = []
    for cfg_key in ('escalation_model', 'entry_model'):
        raw = cfg.get(cfg_key)
        if isinstance(raw, dict) and raw.get('model'):
            f_opts = _normalize_options_dict(raw.get('options'))
            if raw.get('effort') and not f_opts:
                key = 'thought_level' if raw.get('provider') == 'antigravity' else 'reasoningEffort'
                f_opts = {key: raw['effort']}
            fallbacks.append((raw.get('provider') or '', raw['model'], f_opts))
    fallbacks.extend([
        ('antigravity', 'gemini-4-neon', {'thought_level': 'high'}),
        ('codex', 'gpt-6.3-astra', {'reasoningEffort': 'high'}),
        ('codex', 'gpt-6.2-astra', {'reasoningEffort': 'high'}),
        ('antigravity', 'gemini-4-hydrogen', {'thought_level': 'high'}),
    ])
    for fp, fm, fo in fallbacks:
        hit = _fit_catalog(fp, fm, fo)
        if hit:
            note = f'原模型 {src_model} 不可用，已回退 {hit["model"]}' if src_model else ''
            return {**hit, 'note': note}
    if models:
        first = models[0]
        hit = _fit_catalog(first['provider'], first['id'], {})
        if hit:
            note = f'原模型 {src_model} 不可用，已回退 {hit["model"]}' if src_model else ''
            return {**hit, 'note': note}
    return {
        'provider': 'antigravity',
        'model': 'gemini-4-neon',
        'options': {'thought_level': 'high'},
        'note': f'原模型 {src_model} 不可用，已回退 gemini-4-neon' if src_model else '',
    }


def _clean_relay_title(title):
    base = re.sub(r'^(?:接力[·•:\s]+)+', '', str(title or '').strip())
    return ('接力·' + (base or '延续任务'))[:100]


def _build_hot_relay_prompt(row, project_note=''):
    tid = row['source_thread_id']
    title = row['source_title'] or tid
    ckpt_path = (row['checkpoint_path'] or '').strip()
    handoff = (row['handoff_prompt'] or '').strip()
    reply = (row['checkpoint_reply'] or '').strip()
    extra = _strip_model_only_extra(row['extra_prompt'])

    lines = [f'【看状态新开接力】原线程（{tid} · {title}）已完成出检查点并归档，由本线程直接承接继续推进。']
    if project_note:
        lines.append(f'工作区说明：{project_note}。')
    if ckpt_path:
        lines.append(f'检查点文件：`{ckpt_path}`（请优先读取核对最新基线、锁状态与未完成步骤）。')
    if handoff:
        lines.extend(['【原线程开局提示词】', handoff])
    elif reply:
        lines.extend(['【原线程检查点回复】', reply[:6000]])
    if extra:
        lines.extend(['【主人本次附加指令】', extra, '请结合上述检查点基线直接落实主人本次附加指令。'])
    else:
        lines.append('请按上述检查点与开局提示词直接开始继续推进当前任务；如确有遗漏细节，可只读调用 `t3_thread_read(threadId="' + tid + '")` 核对。')
    return '\n\n'.join(lines)


def _build_cold_relay_prompt(row, project_note=''):
    tid = row['source_thread_id']
    extra = _strip_model_only_extra(row['extra_prompt'])
    reason = (row['fallback_reason'] or '原线程不可出检查点').strip()
    core = agent_relay.build_cold_relay_prompt(
        [{'slot': row['slot'], 'thread_id': tid, 'title': row['source_title']}],
        extra=extra,
    )
    core = re.sub(r'^新开[：:]\s*', '', core)
    lines = [f'【看状态新开接力 · 自动降级冷蒸馏】原因：{reason}。']
    if project_note:
        lines.append(f'工作区说明：{project_note}。')
    lines.append(core)
    return '\n\n'.join(lines)


def _extract_run_assistant_reply(info, target_run_id=''):
    messages = info.get('messages') if isinstance(info, dict) and isinstance(info.get('messages'), list) else []
    if target_run_id:
        for m in reversed(messages):
            if (isinstance(m, dict) and m.get('role') == 'assistant'
                    and m.get('runId') == target_run_id and isinstance(m.get('text'), str) and m['text'].strip()):
                return m['text'].strip()
    return t3_client._extract_latest_reply(info).strip()


def _is_thread_busy(thread):
    status = str(thread.get('status') or '').lower()
    return bool(
        status in THREAD_ACTIVE
        or thread.get('activeRunId')
        or (thread.get('pendingBackgroundTasks') or [])
        or thread.get('blockedOnThreadWait')
    )


def _is_thread_archived(thread):
    return any(thread.get(k) for k in ('archived', 'archivedAt', 'deletedAt'))


def _mark_feiyu_job_archived(root, source_case_id, source_tid):
    if not source_tid:
        return
    path = Path(root) / 'local-tasks.sqlite3'
    if not path.is_file():
        return
    try:
        with t3_dispatch.db(root) as tc:
            if source_case_id:
                tc.execute(
                    'UPDATE t3_jobs SET t3_archived_at=? WHERE msgid=? AND t3_thread_id=? AND t3_archived_at IS NULL',
                    (t3_dispatch.stamp(), source_case_id, source_tid),
                )
            else:
                tc.execute(
                    'UPDATE t3_jobs SET t3_archived_at=? WHERE t3_thread_id=? AND t3_archived_at IS NULL',
                    (t3_dispatch.stamp(), source_tid),
                )
    except Exception:
        pass


def _enqueue_board_relay(root, cmd, item):
    tid = item['thread_id']
    prompt = (cmd['prompt'] or '').strip()
    override_spec = None
    if prompt:
        try:
            override_spec = model_catalog.owner_override(root, {'direct': prompt})
        except (model_catalog.UnavailableChoice, model_catalog.ConflictingChoice) as exc:
            return str(exc)
    now = time.time()
    with business.db(root, True) as c:
        existing = c.execute(
            "SELECT cid, slot, stage FROM status_board_relays WHERE source_thread_id=? AND stage<>'done' LIMIT 1",
            (tid,),
        ).fetchone()
        if existing and not (existing['cid'] == cmd['cid'] and existing['slot'] == cmd['slot']):
            label = RELAY_STAGE_LABELS.get(existing['stage'], existing['stage'])
            return f'已有一条进行中的新开接力（阶段：{label}），请等待其完成。'
        c.execute(
            """INSERT OR IGNORE INTO status_board_relays(
                   cid, slot, board_id, source_thread_id, source_case_id, source_title,
                   source_project_title, extra_prompt, override_model_json, stage, mode,
                   stage_started_at, next_check_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,'init','hot',?,?,?)""",
            (
                cmd['cid'],
                cmd['slot'],
                cmd['board_id'],
                tid,
                item['case_id'] or '',
                item['title'] or '',
                item['project_title'] or '',
                prompt,
                json.dumps(override_spec, ensure_ascii=False) if override_spec else '',
                now,
                now,
                now,
            ),
        )
    return '已受理新开接力（等待原任务/出检查点→归档→开启新线程），完成后另行回报新会话 ID。'


def _maybe_flush_relay_receipt(c, cid, now):
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='status_board_relays'").fetchone():
        return
    pending_cmds = c.execute(
        "SELECT 1 FROM status_board_commands WHERE cid=? AND action='relay' AND state<>'done' LIMIT 1",
        (cid,),
    ).fetchone()
    if pending_cmds:
        return
    rows = c.execute('SELECT * FROM status_board_relays WHERE cid=? ORDER BY rowid', (cid,)).fetchall()
    if rows and all(r['stage'] == 'done' for r in rows):
        body = '\n'.join(f"[{r['slot']}] {r['result']}" for r in rows)
        c.execute('INSERT OR IGNORE INTO request_routes VALUES(?,?,?)', (cid, 'control', 'private'))
        has_first = c.execute(
            "SELECT 1 FROM chat_receipts WHERE case_id=? AND phase='first'",
            (cid,),
        ).fetchone()
        phase = 'final' if has_first else 'first'
        c.execute(
            "INSERT OR IGNORE INTO chat_receipts(case_id,phase,state,due,body) VALUES(?,?,'ready',?,?)",
            (cid, phase, now, body),
        )


def _finish_relay_slot(c, cid, slot, result, now, *, new_thread_id=None, mode=None, fallback_reason=None, archive_note=None):
    fields = ["stage='done'", 'result=?', 'updated_at=?', 'next_check_at=0']
    params = [result, now]
    if new_thread_id is not None:
        fields.append('new_thread_id=?')
        params.append(new_thread_id)
    if mode is not None:
        fields.append('mode=?')
        params.append(mode)
    if fallback_reason is not None:
        fields.append('fallback_reason=?')
        params.append(fallback_reason)
    if archive_note is not None:
        fields.append('archive_note=?')
        params.append(archive_note)
    params.extend([cid, slot])
    c.execute(f"UPDATE status_board_relays SET {', '.join(fields)} WHERE cid=? AND slot=?", params)
    _maybe_flush_relay_receipt(c, cid, now)


def _update_relay(c, cid, slot, now, **kwargs):
    cols = []
    vals = []
    for k, v in kwargs.items():
        cols.append(f'{k}=?')
        vals.append(v)
    cols.append('updated_at=?')
    vals.append(now)
    vals.extend([cid, slot])
    c.execute(f"UPDATE status_board_relays SET {', '.join(cols)} WHERE cid=? AND slot=?", vals)


def _format_relay_done_line(row, proj_title, model_name, new_tid, extra_notes=()):
    notes = [n for n in extra_notes if n]
    if row['mode'] == 'hot':
        base = '已出检查点并归档' if row['archive_note'] in ('', '原线程已归档', '原线程此前已归档') else f'已出检查点（{row["archive_note"]}）'
        ckpt_name = Path(row['checkpoint_path']).name if row['checkpoint_path'] else ''
        if ckpt_name:
            base += f'（{ckpt_name}）'
    else:
        reason = row['fallback_reason'] or '原线程不可出检查点'
        base = f'{reason}，已降级冷蒸馏'
        if row['archive_note'] and row['archive_note'] == '原线程已归档':
            base += '并归档原线程'
    detail = f'，已开启新线程（{proj_title} · {model_name}）'
    if notes:
        detail += f'（{"；".join(notes)}）'
    return f'{base}{detail} · 会话ID：{new_tid}'


def _step_relay(root, row, now):
    cid, slot = row['cid'], row['slot']
    tid = row['source_thread_id']
    stage = row['stage']
    poll_interval = _relay_cfg_float(root, 'board_relay_poll_seconds', RELAY_POLL_INTERVAL)
    settle_seconds = _relay_cfg_float(root, 'board_relay_settle_seconds', RELAY_SETTLE_SECONDS)
    wait_idle_timeout = _relay_cfg_float(root, 'board_relay_wait_idle_timeout_seconds', RELAY_WAIT_IDLE_TIMEOUT)
    ckpt_timeout = _relay_cfg_float(root, 'board_relay_checkpoint_timeout_seconds', RELAY_CHECKPOINT_TIMEOUT)

    # Guard owner authorization before every step.
    with business.db(root) as c:
        case = c.execute('SELECT * FROM cases WHERE id=?', (cid,)).fetchone()
    if not case or not business.enabled(root) or case['chat'] != case['sender'] or not resolve(root, case['sender'])['is_owner']:
        with business.db(root, True) as c:
            _finish_relay_slot(c, cid, slot, '主人身份绑定已变更，已停止新开接力。', now)
        return

    meta = {}
    try:
        meta = json.loads(row['source_meta_json'] or '{}')
    except ValueError:
        meta = {}

    if stage == 'init':
        srv = t3_client.server_status(root)
        if not srv.get('ok'):
            if now - float(row['stage_started_at'] or now) < RELAY_SERVER_RETRY_SECONDS:
                with business.db(root, True) as c:
                    _update_relay(c, cid, slot, now, next_check_at=now + max(2.0, poll_interval))
                return
            with business.db(root, True) as c:
                _finish_relay_slot(c, cid, slot, f'T3 服务不可用（{srv.get("reason") or "offline"}），无法执行新开接力。', now)
            return

        meta = _read_source_metadata(root, tid)
        if not meta.get('title') and row['source_title']:
            meta['title'] = row['source_title']
        if not meta.get('project_title') and row['source_project_title']:
            meta['project_title'] = row['source_project_title']
        try:
            info = t3_client.show_thread(root, tid, messages=4, timeout=15)
            thread = info.get('thread') if isinstance(info, dict) else None
        except Exception as exc:
            thread = None
            show_err = str(exc)[:120]
        else:
            show_err = ''

        if not isinstance(thread, dict):
            reason = '原线程不存在或不可达' + (f'（{show_err}）' if show_err else '')
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=json.dumps(meta, ensure_ascii=False),
                    mode='cold', fallback_reason=reason, stage='launch_new',
                    stage_started_at=now, next_check_at=now,
                )
            return

        meta = _merge_thread_metadata(meta, thread)
        meta_json = json.dumps(meta, ensure_ascii=False)
        status = str(thread.get('status') or '').lower()
        pending_reqs = int(thread.get('pendingRequestCount') or 0)

        if _is_thread_archived(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='原线程已归档', archive_note='原线程此前已归档',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if pending_reqs > 0 and status not in ('completed', *THREAD_TERMINAL_ERROR):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='原线程存在待响应交互请求',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if _is_thread_busy(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, stage='wait_idle',
                    stable_sig='', stable_since=0,
                    stage_started_at=now, next_check_at=now + poll_interval,
                )
            return
        if status in THREAD_TERMINAL_ERROR:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason=f'原线程状态异常（{status}）',
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
            return
        with business.db(root, True) as c:
            _update_relay(
                c, cid, slot, now,
                source_meta_json=meta_json, stage='send_checkpoint',
                stage_started_at=now, next_check_at=now,
            )
        return

    if stage == 'wait_idle':
        if now - float(row['stage_started_at'] or now) >= wait_idle_timeout:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason='等待原线程自然结束超时',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        try:
            info = t3_client.show_thread(root, tid, messages=2, timeout=15)
            thread = info.get('thread') if isinstance(info, dict) else None
        except Exception:
            with business.db(root, True) as c:
                _update_relay(c, cid, slot, now, next_check_at=now + max(3.0, poll_interval))
            return
        if not isinstance(thread, dict):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason='原线程已不存在',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        meta = _merge_thread_metadata(meta, thread)
        meta_json = json.dumps(meta, ensure_ascii=False)
        status = str(thread.get('status') or '').lower()
        pending_reqs = int(thread.get('pendingRequestCount') or 0)
        if _is_thread_archived(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='等待期间原线程已归档', archive_note='原线程此前已归档',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if pending_reqs > 0 and status not in ('completed', *THREAD_TERMINAL_ERROR):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='原线程出现待响应交互请求',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if _is_thread_busy(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, stable_sig='', stable_since=0,
                    next_check_at=now + poll_interval,
                )
            return
        if status in THREAD_TERMINAL_ERROR:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason=f'原线程本轮结束异常（{status}）',
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
            return
        sig = f"{thread.get('latestRunId') or ''}|{thread.get('updatedAt') or ''}"
        if settle_seconds <= 0 or (row['stable_sig'] == sig and row['stable_since'] and (now - float(row['stable_since'])) >= settle_seconds):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, stage='send_checkpoint',
                    stable_sig='', stable_since=0,
                    stage_started_at=now, next_check_at=now,
                )
        else:
            since = float(row['stable_since']) if row['stable_sig'] == sig and row['stable_since'] else now
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, stable_sig=sig, stable_since=since,
                    next_check_at=now + min(poll_interval, max(0.5, settle_seconds)),
                )
        return

    if stage == 'sending_checkpoint':
        # Crash-recovery guard: never blindly send CHECKPOINT_INSTRUCTION twice.
        if now - float(row['updated_at'] or now) < RELAY_STALE_SEND_SECONDS:
            return
        try:
            info = t3_client.show_thread(root, tid, messages=2, timeout=15)
            thread = info.get('thread') if isinstance(info, dict) else None
        except Exception:
            with business.db(root, True) as c:
                _update_relay(c, cid, slot, now, next_check_at=now + poll_interval)
            return
        if isinstance(thread, dict):
            latest_run = thread.get('latestRunId') or ''
            run_count = int(thread.get('runCount') or 0)
            if (latest_run and latest_run != row['prev_run_id']) or run_count > int(row['prev_run_count'] or 0) or _is_thread_busy(thread):
                with business.db(root, True) as c:
                    _update_relay(
                        c, cid, slot, now,
                        stage='wait_checkpoint', checkpoint_run_id=latest_run if latest_run != row['prev_run_id'] else '',
                        stage_started_at=now, next_check_at=now + poll_interval,
                    )
                return
        with business.db(root, True) as c:
            _update_relay(
                c, cid, slot, now,
                mode='cold', fallback_reason='上次下发出检查点回执不确定',
                stage='launch_new', stage_started_at=now, next_check_at=now,
            )
        return

    if stage == 'send_checkpoint':
        try:
            info = t3_client.show_thread(root, tid, messages=2, timeout=15)
            thread = info.get('thread') if isinstance(info, dict) else None
        except Exception as exc:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason=f'核对原线程失败（{str(exc)[:80]}）',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if not isinstance(thread, dict):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason='原线程不存在',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        meta = _merge_thread_metadata(meta, thread)
        meta_json = json.dumps(meta, ensure_ascii=False)
        status = str(thread.get('status') or '').lower()
        if _is_thread_archived(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='原线程已归档', archive_note='原线程此前已归档',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if _is_thread_busy(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, stage='wait_idle',
                    stage_started_at=now, next_check_at=now + poll_interval,
                )
            return
        if status in THREAD_TERMINAL_ERROR:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason=f'原线程状态异常（{status}）',
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
            return
        prev_run_id = str(thread.get('latestRunId') or '')
        prev_run_count = int(thread.get('runCount') or 0)
        with business.db(root, True) as c:
            _update_relay(
                c, cid, slot, now,
                source_meta_json=meta_json, stage='sending_checkpoint',
                prev_run_id=prev_run_id, prev_run_count=prev_run_count,
                stage_started_at=now, next_check_at=now + RELAY_STALE_SEND_SECONDS,
            )
        try:
            res = t3_client.send_message(root, tid, agent_relay.CHECKPOINT_INSTRUCTION, wait=False, timeout=30)
        except Exception as exc:
            res = {'exit_code': 1, 'error': f'{type(exc).__name__}:{str(exc)[:120]}'}
        if res.get('exit_code') == 0:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    stage='wait_checkpoint', checkpoint_run_id=str(res.get('run_id') or ''),
                    stable_sig='', stable_since=0,
                    stage_started_at=now, next_check_at=now + poll_interval,
                )
        else:
            err = str(res.get('error') or f'exit_{res.get("exit_code")}')[:100]
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason=f'下发出检查点失败（{err}）',
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
        return

    if stage == 'wait_checkpoint':
        elapsed = now - float(row['stage_started_at'] or now)
        if elapsed >= ckpt_timeout:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason='等待检查点落盘超时',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        try:
            info = t3_client.show_thread(root, tid, messages=8, timeout=15)
            thread = info.get('thread') if isinstance(info, dict) else None
        except Exception:
            with business.db(root, True) as c:
                _update_relay(c, cid, slot, now, next_check_at=now + max(3.0, poll_interval))
            return
        if not isinstance(thread, dict):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    mode='cold', fallback_reason='等待检查点期间原线程不可达',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        meta = _merge_thread_metadata(meta, thread)
        meta_json = json.dumps(meta, ensure_ascii=False)
        status = str(thread.get('status') or '').lower()
        latest_run = str(thread.get('latestRunId') or '')
        run_count = int(thread.get('runCount') or 0)
        pending_reqs = int(thread.get('pendingRequestCount') or 0)
        ckpt_run = row['checkpoint_run_id'] or ''
        prev_run = row['prev_run_id'] or ''
        prev_count = int(row['prev_run_count'] or 0)

        if ckpt_run:
            is_new_run = (latest_run == ckpt_run) or (bool(latest_run) and latest_run != prev_run) or (run_count > prev_count)
        else:
            is_new_run = (bool(latest_run) and latest_run != prev_run) or (run_count > prev_count)

        if _is_thread_archived(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='等待检查点期间原线程已归档', archive_note='原线程此前已归档',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if pending_reqs > 0 and status not in ('completed', *THREAD_TERMINAL_ERROR):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='检查点回合挂起等待交互',
                    stage='launch_new', stage_started_at=now, next_check_at=now,
                )
            return
        if _is_thread_busy(thread):
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, stable_sig='', stable_since=0,
                    next_check_at=now + poll_interval,
                )
            return
        if not is_new_run:
            if elapsed < RELAY_START_GRACE_SECONDS:
                with business.db(root, True) as c:
                    _update_relay(c, cid, slot, now, source_meta_json=meta_json, next_check_at=now + min(2.0, poll_interval))
                return
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason='检查点回合未启动',
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
            return
        if status in THREAD_TERMINAL_ERROR:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='cold',
                    fallback_reason=f'检查点回合异常结束（{status}）',
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
            return
        if status in ('completed', 'idle'):
            reply = _extract_run_assistant_reply(info, latest_run or ckpt_run)
            sig = f"{latest_run}|{thread.get('updatedAt') or ''}|{len(reply)}"
            if settle_seconds > 0 and not (row['stable_sig'] == sig and row['stable_since'] and (now - float(row['stable_since'])) >= settle_seconds):
                since = float(row['stable_since']) if row['stable_sig'] == sig and row['stable_since'] else now
                with business.db(root, True) as c:
                    _update_relay(
                        c, cid, slot, now,
                        source_meta_json=meta_json, stable_sig=sig, stable_since=since,
                        next_check_at=now + min(poll_interval, max(0.5, settle_seconds)),
                    )
                return
            if not reply:
                with business.db(root, True) as c:
                    _update_relay(
                        c, cid, slot, now,
                        source_meta_json=meta_json, mode='cold',
                        fallback_reason='检查点回合未返回有效内容',
                        stage='archive_source', stage_started_at=now, next_check_at=now,
                    )
                return
            ckpt_path, handoff = parse_checkpoint_reply(reply)
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    source_meta_json=meta_json, mode='hot',
                    checkpoint_run_id=latest_run or ckpt_run,
                    checkpoint_reply=reply[:16000], checkpoint_path=ckpt_path, handoff_prompt=handoff,
                    stable_sig='', stable_since=0,
                    stage='archive_source', stage_started_at=now, next_check_at=now,
                )
        return

    if stage == 'archive_source':
        try:
            res = t3_client.archive_thread(root, tid)
        except Exception as exc:
            res = {'ok': False, 'busy': False, 'error': f'{type(exc).__name__}:{str(exc)[:100]}'}
        if res.get('ok'):
            _mark_feiyu_job_archived(root, row['source_case_id'], tid)
            note = '原线程此前已归档' if res.get('already_archived') else '原线程已归档'
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    archive_note=note, stage='launch_new',
                    stage_started_at=now, next_check_at=now,
                )
            return
        attempts = int(row['archive_attempts'] or 0) + 1
        if res.get('busy') and attempts < RELAY_MAX_ARCHIVE_ATTEMPTS:
            with business.db(root, True) as c:
                _update_relay(
                    c, cid, slot, now,
                    archive_attempts=attempts, next_check_at=now + max(3.0, poll_interval),
                )
            return
        err = str(res.get('error') or '归档失败')[:80]
        with business.db(root, True) as c:
            _update_relay(
                c, cid, slot, now,
                archive_attempts=attempts, archive_note=f'原线程归档未确认（{err}）',
                stage='launch_new', stage_started_at=now, next_check_at=now,
            )
        return

    if stage == 'launching_new':
        # Crash-recovery guard: verify preallocated thread before failing; never double-launch.
        if now - float(row['updated_at'] or now) < RELAY_STALE_LAUNCH_SECONDS:
            return
        planned = row['new_thread_id'] or ''
        if planned:
            try:
                info = t3_client.show_thread(root, planned, messages=1, timeout=10)
                thread = info.get('thread') if isinstance(info, dict) else None
            except Exception:
                thread = None
            if isinstance(thread, dict) and thread.get('threadId', planned) == planned:
                proj_title = meta.get('project_title') or row['source_project_title'] or '原项目'
                mdl = (thread.get('modelSelection') or {}).get('model') or thread.get('model') or meta.get('model') or '已选模型'
                done_line = _format_relay_done_line(row, proj_title, mdl, planned)
                with business.db(root, True) as c:
                    _finish_relay_slot(c, cid, slot, done_line, now, new_thread_id=planned)
                return
        with business.db(root, True) as c:
            _finish_relay_slot(
                c, cid, slot,
                '上次新线程启动回执不确定，为避免重复创建已停止，请核对 T3 列表。',
                now,
            )
        return

    if stage == 'launch_new':
        override_spec = None
        if row['override_model_json']:
            try:
                override_spec = json.loads(row['override_model_json'])
            except ValueError:
                override_spec = None
        target_pid, target_proj_title, target_ws, project_note = _resolve_target_project(root, meta)
        if not target_pid:
            with business.db(root, True) as c:
                _finish_relay_slot(c, cid, slot, '未找到可用的 T3 目标项目，无法开启新线程。', now)
            return
        target_model = _resolve_target_model(root, meta, override_spec=override_spec)
        prompt = _build_hot_relay_prompt(row, project_note=project_note) if row['mode'] == 'hot' else _build_cold_relay_prompt(row, project_note=project_note)
        new_title = _clean_relay_title(meta.get('title') or row['source_title'])
        exact_modes = bool(meta.get('runtimeMode') and meta.get('interactionMode') and not project_note)
        planned_tid = str(uuid.uuid4()) if exact_modes else ''
        with business.db(root, True) as c:
            _update_relay(
                c, cid, slot, now,
                stage='launching_new', new_thread_id=planned_tid,
                stage_started_at=now, next_check_at=now + RELAY_STALE_LAUNCH_SECONDS,
            )
        extra_notes = [project_note, target_model.get('note') or '']
        launch = None
        launch_err = ''
        try:
            if exact_modes:
                launch_source = {
                    'worktreePath': meta.get('worktreePath'),
                    'branch': meta.get('branch'),
                    'workspace_root': target_ws or meta.get('workspace_root'),
                    'runtimeMode': meta['runtimeMode'],
                    'interactionMode': meta['interactionMode'],
                }
                try:
                    launch = t3_client.launch_in_source_workspace(
                        root, target_pid, launch_source, target_model, new_title, prompt, thread_id=planned_tid,
                    )
                except (RuntimeError, ValueError) as ws_exc:
                    if str(ws_exc) in ('source_branch_changed', 'source_worktree_missing'):
                        extra_notes.append('原 worktree/分支已变化，已在原项目根目录开启')
                        fallback_source = {**launch_source, 'worktreePath': None, 'branch': None}
                        launch = t3_client.launch_in_source_workspace(
                            root, target_pid, fallback_source, target_model, new_title, prompt, thread_id=planned_tid,
                        )
                    else:
                        raise
            else:
                launch = t3_client.start_thread(
                    root, target_pid, target_model['provider'], target_model['model'],
                    new_title, prompt, wait=False, options=target_model['options'],
                )
        except Exception as exc:
            launch_err = str(exc)[:180] or type(exc).__name__

        new_tid = (launch or {}).get('thread_id') if isinstance(launch, dict) else ''
        if isinstance(launch, dict) and launch.get('exit_code') == 0 and new_tid:
            done_line = _format_relay_done_line(row, target_proj_title, target_model['model'], new_tid, extra_notes)
            with business.db(root, True) as c:
                _finish_relay_slot(c, cid, slot, done_line, now, new_thread_id=new_tid)
        else:
            err = launch_err or str((launch or {}).get('error') or '启动新线程失败')[:180]
            prefix = '原线程已出检查点并归档，但' if row['mode'] == 'hot' and row['archive_note'] == '原线程已归档' else ''
            ckpt_hint = f'（检查点：{row["checkpoint_path"]}）' if row['checkpoint_path'] else ''
            with business.db(root, True) as c:
                _finish_relay_slot(c, cid, slot, f'{prefix}开启新线程失败：{err}{ckpt_hint}', now)
        return


def process_relays(root, *, now=None):
    """Advance all due board relay slots by one non-blocking step."""
    now_ts = time.time() if now is None else float(now)
    with business.db(root) as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='status_board_relays'").fetchone():
            return False
        due = c.execute(
            "SELECT * FROM status_board_relays WHERE stage<>'done' AND next_check_at<=? ORDER BY rowid LIMIT 16",
            (now_ts,),
        ).fetchall()
    if not due:
        return False
    progressed = False
    for row in due:
        try:
            _step_relay(root, row, now_ts)
            progressed = True
        except Exception as exc:
            logging.exception('Status board relay step failed (%s:%s)', row['cid'], row['slot'])
            with business.db(root, True) as c:
                _finish_relay_slot(
                    c, row['cid'], row['slot'],
                    f'新开接力处理异常（{str(exc)[:140] or type(exc).__name__}），请核对原线程。',
                    now_ts,
                )
            progressed = True
    return progressed


def operate(root, cmd, item):
    cid, tid = item['case_id'], item['thread_id']
    action, prompt = cmd['action'], cmd['prompt']
    job_state = ''
    if cid:
        with business.db(root, True) as c:
            case = c.execute('SELECT * FROM cases WHERE id=?', (cid,)).fetchone()
            q = c.execute("SELECT * FROM clarifications WHERE case_id=? AND state='open'", (cid,)).fetchone()
            job = chat_feedback._progress_job(c, root, cid)
            job_state = job['state'] if job else ''
            if job and tid and job['t3_thread_id'] and job['t3_thread_id'] != tid:
                return '原事项已切换到其他线程，请刷新看板。'
            if action == 'cancel' and case and (q or job_state in QUEUED):
                result = task_controls.request(c, root, case, 'cancel')
                return '已取消' if result == 'cancelled' else f'取消结果 {result}'
            if action == 'send' and q:
                if tid and q['thread_id'] and q['thread_id'] != tid:
                    return '原事项已切换到其他线程，请刷新看板。'
                owner = c.execute('SELECT * FROM cases WHERE id=?', (cmd['cid'],)).fetchone()
                if not resolve(root, q['sender'])['is_owner']:
                    return '该确认单的主人身份无法核实。'
                clarifications.accept_answer(c, q, owner['anchor'] + ':' + cmd['slot'], prompt, time.time())
                return '已答复 ' + q['qid'] + '，已交回原事项续办。'
    if not tid:
        if action == 'detail':
            return f"{item['title']} · {job_state or item['status']} · 尚无 T3 线程"
        if action == 'relay':
            return '尚无关联的 T3 线程，无法出检查点并新开接力。'
        return '尚无可控制的 T3 线程。'
    if action == 'relay':
        return _enqueue_board_relay(root, cmd, item)
    current = projection(root, tid)
    if current is not None and tid not in current:
        return '原线程或项目已移出当前看板范围，可另发新任务。'
    import engine_router
    info = t3_client.show_thread(root, tid, messages=16 if action in ("log", "log_full") else 1)
    thread = info.get('thread') or {}
    if not thread or thread.get('threadId', tid) != tid or any(thread.get(k) for k in ('archived','archivedAt','deletedAt')):
        return '原线程已归档或不存在，可另发新任务。'
    if action in ('log', 'log_full'):
        return engine_router.format_recent_messages(info.get('messages', []), max_count=4, full=action == 'log_full')
    if action == 'detail':
        snap = t3_client.inspect_thread_runtime(root, tid)
        live = (current or {}).get(tid, {})
        status = snap.get('run_status') or live.get('status') or thread.get('status')
        parts = [item['title'], '有待响应的运行时请求' if live.get('pending') else '',
                 DISPLAY_STATUS.get(status, status), f'肥鱼 {job_state}' if job_state else '',
                 snap.get('run_model') or live.get('model'), tid, (snap.get('assistant_text') or '')[-320:]]
        progress = engine_router.read_live_run_progress(root, tid, snap.get('run_id'))
        header = ' · '.join(str(part) for part in parts if part)
        started = t3_dispatch._parse_iso_epoch(snap.get('run_requested_at'))
        elapsed = max(0, time.time() - started) if started else None
        return header + ('\n' + engine_router.format_live_progress(item['title'], elapsed, progress)[0] if progress else '')
    if action in ('send', 'checkpoint'):
        outbound = agent_relay.CHECKPOINT_INSTRUCTION if action == 'checkpoint' else prompt
        res = t3_client.send_message(root, tid, outbound, wait=False)
        if res.get('exit_code') == 0:
            label = '已下发出检查点指令' if action == 'checkpoint' else '已转交'
            return f"{label} [{cmd['slot']}] · 会话ID：{tid}"
        return '未确认转交。' + str(res.get('error') or '请查看原线程')
    if action == 'cancel':
        snap = t3_client.inspect_thread_runtime(root, tid, active_only=True)
        if snap.get('run_status') not in BUSY or not snap.get('run_id'):
            return '没有可核实的运行中回合。'
        res = t3_client.interrupt_run(root, tid, snap['run_id'])
    elif action == 'archive':
        res = t3_client.archive_thread(root, tid)
    else:
        res = t3_client.settle_thread(root, tid)
    return ({'archive':'已归档','settle':'已结算','cancel':'已请求中断'}[action]
            if res.get('ok') else str(res.get('error') or '执行失败'))


def finish(c, cmd, result):
    now = time.time()
    c.execute("UPDATE status_board_commands SET state='done',result=? WHERE cid=? AND slot=?",
              (result, cmd['cid'], cmd['slot']))
    rows = c.execute('SELECT * FROM status_board_commands WHERE cid=? ORDER BY rowid', (cmd['cid'],)).fetchall()
    if all(r['state'] == 'done' for r in rows):
        body = '\n'.join((f"[{r['slot']}] " if r['slot'] else '') + r['result'] for r in rows)
        agent_relay._queue_control_receipt(c, cmd['cid'], body, now)
        _maybe_flush_relay_receipt(c, cmd['cid'], now)


def serve(stop, root):
    while not stop.is_set():
        try:
            if process_pending(root, include_relays=False):
                chat_feedback.changed.set()
                continue
            if process_relays(root):
                chat_feedback.changed.set()
        except Exception:
            logging.exception('Status board worker failed')
        stop.wait(1.0)


def process_pending(root, *, include_relays=True):
    """One claimed slot per step. Never replay a side effect after an ambiguous crash."""
    with business.db(root) as c:
        has_cmd = bool(c.execute(
            "SELECT 1 FROM status_board_commands WHERE state='pending' OR (state='working' AND started<?) LIMIT 1",
            (time.time()-600,),
        ).fetchone())
    if not has_cmd:
        return process_relays(root) if include_relays else False
    with business.db(root, True) as c:
        for old in c.execute("SELECT * FROM status_board_commands WHERE state='working' AND started<?",
                             (time.time()-600,)).fetchall():
            finish(c, old, '上次操作回执不确定，请先核对线程。')
        cmd = c.execute("SELECT * FROM status_board_commands WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
        if not cmd:
            return process_relays(root) if include_relays else False
        case = c.execute('SELECT * FROM cases WHERE id=?', (cmd['cid'],)).fetchone()
        if not business.enabled(root) or case['chat'] != case['sender'] or not resolve(root, case['sender'])['is_owner']:
            finish(c, cmd, '主人身份绑定已变更。')
            return True
        item = c.execute('SELECT * FROM status_board_items WHERE board_id=? AND slot=?',
                         (cmd['board_id'], cmd['slot'])).fetchone()
        c.execute("UPDATE status_board_commands SET state='working',started=? WHERE cid=? AND slot=?",
                  (time.time(), cmd['cid'], cmd['slot']))
    try:
        if cmd['action'] == 'board':
            header, rows = collect(root, cmd['prompt'])
            watch = load_context_watch(root)
            with business.db(root, True) as c:
                finish(c, cmd, freeze(c, case, header, rows, watch))
            return True
        limit = 4500 if cmd['action'] in ('detail', 'log', 'log_full') else 700
        result = operate(root, cmd, item).encode()[:limit].decode(errors='ignore')
    except Exception as exc:
        result = f'未能确认操作结果（{str(exc)[:180] or type(exc).__name__}），请核对原线程；若已归档或不存在可另发新任务。'
    with business.db(root, True) as c:
        finish(c, cmd, result)
    return True
