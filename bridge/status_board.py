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

import agent_relay
import business_queue as business
import clarifications
import chat_feedback
import t3_client
import t3_dispatch
import task_controls
from identity import resolve

COMMAND = re.compile(r'^【看状态】(?:\s*(全部|all|待处理|pending))?[。！!\s]*$', re.I)
MARK = re.compile(r'^(?:——\s*)?看板〔(B-[A-Z0-9]{4})〕', re.I | re.M)
SLOTS = r'[A-Z](?:(?:\s*[,，、]\s*|\s+)[A-Z](?![A-Za-z]))*'
ALIASES = {'详情': 'detail', '进度': 'detail', '状态': 'detail', '归档': 'archive',
           'settle': 'settle', '结算': 'settle', '取消': 'cancel', '停下': 'cancel', '停掉': 'cancel'}
QUEUED = {'queued', 'heavy_queued', 'resume_queued', 'heavy_resume_queued'}
BUSY = {'running', 'starting', 'preparing', 'launching'}
ATTENTION = {'awaiting_clarification', 'pending_request', 'waiting_for_answer', 'failed', 'interrupted', 'error'}
DISPLAY_STATUS = {'pending_request': '待响应', 'awaiting_clarification': '待确认', 'running': '运行中',
                  'completed': '已完成，待结算', 'failed': '失败', 'interrupted': '已中断', 'error': '异常',
                  'queued': '排队中', 'heavy_queued': '重槽排队', 'resume_queued': '续办排队',
                  'heavy_resume_queued': '重槽续办排队', 'starting': '启动中', 'launching': '启动中', 'preparing': '准备中'}
FIELDS = ('thread_id', 'case_id', 'session_code', 'title', 'project_title', 'status', 'model')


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


def parse_control(text):
    verbs = '|'.join(ALIASES)
    m = re.fullmatch(rf'({verbs})\s*({SLOTS})', text, re.I)
    if m:
        verb, slots = m.groups()
        return re.findall('[A-Z]', slots.upper()), ALIASES[verb.lower()], ''
    m = re.fullmatch(rf'({SLOTS})\s+({verbs})', text, re.I)
    if m:
        slots, verb = m.groups()
        return re.findall('[A-Z]', slots.upper()), ALIASES[verb.lower()], ''
    # Free-form English instructions can start with a single letter ("A I agree").
    targets = r'[A-Z](?:\s*[,，、]\s*[A-Z])*'
    m = re.fullmatch(rf'(?:给\s*)?({targets})(?:\s*发\s*[:：]\s*|\s*[:：]\s*|\s+)(.+)', text, re.S | re.I)
    if not m:
        return [], '', ''
    slots, prompt = m.groups()
    prompt = prompt.strip()
    return re.findall('[A-Z]', slots.upper()), ALIASES.get(prompt.lower(), 'send'), prompt


def intake(c, root, item, epoch, channel):
    text = (item.get('direct') or '').strip()
    trigger = COMMAND.fullmatch(text)
    quotes = [q.strip() for q in item.get('quotes', []) if isinstance(q, str)]
    board_quotes = [q for q in quotes if MARK.match(q) or q.startswith('【看状态】t3 server ')]
    reserved = re.match(r'^(?:[@＠]大肥鱼\s*)?【看状态】', text)
    if not reserved and not board_quotes:
        return False
    if (item.get('chattype') != 'single' or item['sender'] != item['chatid']
            or channel not in ('private_bot', 'feiyu') or not resolve(root, item['sender'])['is_owner']):
        return True
    cid = business.make_case(c, item, 'control', category='control', bot_channel=channel)
    scope = (channel, item['chatid'], item['sender'])
    board = ''
    if trigger:
        slots, action, prompt = [''], 'board', (trigger[1] or '').lower()
    else:
        ids = set()
        for quote in board_quotes:
            quote = quote.removesuffix('…').removesuffix('...').rstrip()
            mark = MARK.search(quote)
            pred, value = ('board_id=?', mark[1].upper()) if mark else ('substr(body,1,length(?))=?', quote)
            args = (value,) if mark else (value, value)
            if not mark and len(quote) < 18:
                continue
            ids.update(r[0] for r in c.execute(
                f'SELECT board_id FROM status_boards WHERE bot_channel=? AND chatid=? AND sender=? AND {pred} LIMIT 2',
                (*scope, *args)))
        board = next(iter(ids)) if len(ids) == 1 else ''
        slots, action, prompt = parse_control(text)
        available = {r[0] for r in c.execute('SELECT slot FROM status_board_items WHERE board_id=?', (board,))}
        if not board or not slots or not set(slots) <= available:
            agent_relay._queue_control_receipt(c, cid, '请发送【看状态】，再引用本条看板并指定有效字母，例如「A 详情」。', epoch)
            return True
    c.executemany('INSERT OR IGNORE INTO status_board_commands(cid,board_id,slot,action,prompt) VALUES(?,?,?,?,?)',
                  [(cid, board, slot, action, prompt) for slot in dict.fromkeys(slots)])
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
    lines.append('引用本条回复：「A 详情/进度」「A 继续...」「B 取消/停下」「C 归档」「A、B 归档」')
    body = '\n'.join(lines)
    c.execute('INSERT INTO status_boards VALUES(?,?,?,?,?,?)', (board, case['bot_channel'], case['chat'],
              case['sender'], body, sha256(body.encode()).hexdigest()))
    c.executemany('INSERT INTO status_board_items VALUES(?,?,?,?,?,?,?,?,?)', records)
    return body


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
        return '尚无可控制的 T3 线程。'
    current = projection(root, tid)
    if current is not None and tid not in current:
        return '原线程或项目已移出当前看板范围，可另发新任务。'
    info = t3_client.show_thread(root, tid, messages=1)
    thread = info.get('thread') or {}
    if not thread or thread.get('threadId', tid) != tid or any(thread.get(k) for k in ('archived','archivedAt','deletedAt')):
        return '原线程已归档或不存在，可另发新任务。'
    if action == 'detail':
        snap = t3_client.inspect_thread_runtime(root, tid)
        live = (current or {}).get(tid, {})
        status = snap.get('run_status') or live.get('status') or thread.get('status')
        parts = [item['title'], '有待响应的运行时请求' if live.get('pending') else '',
                 DISPLAY_STATUS.get(status, status), f'肥鱼 {job_state}' if job_state else '',
                 snap.get('run_model') or live.get('model'), tid, (snap.get('assistant_text') or '')[-320:]]
        return ' · '.join(str(part) for part in parts if part)
    if action == 'send':
        res = t3_client.send_message(root, tid, prompt, wait=False)
        if res.get('exit_code') == 0:
            return f"已转交 [{cmd['slot']}] · 会话ID：{tid}"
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
    c.execute("UPDATE status_board_commands SET state='done',result=? WHERE cid=? AND slot=?",
              (result, cmd['cid'], cmd['slot']))
    rows = c.execute('SELECT * FROM status_board_commands WHERE cid=? ORDER BY slot', (cmd['cid'],)).fetchall()
    if all(r['state'] == 'done' for r in rows):
        body = '\n'.join((f"[{r['slot']}] " if r['slot'] else '') + r['result'] for r in rows)
        agent_relay._queue_control_receipt(c, cmd['cid'], body, time.time())


def serve(stop, root):
    while not stop.is_set():
        try:
            if process_pending(root):
                chat_feedback.changed.set()
                continue
        except Exception:
            logging.exception('Status board worker failed')
        stop.wait(1.0)


def process_pending(root):
    """One claimed slot per step. Never replay a side effect after an ambiguous crash."""
    with business.db(root) as c:
        if not c.execute("SELECT 1 FROM status_board_commands WHERE state='pending' OR (state='working' AND started<?) LIMIT 1",
                         (time.time()-600,)).fetchone():
            return False
    with business.db(root, True) as c:
        for old in c.execute("SELECT * FROM status_board_commands WHERE state='working' AND started<?",
                             (time.time()-600,)).fetchall():
            finish(c, old, '上次操作回执不确定，请先核对线程。')
        cmd = c.execute("SELECT * FROM status_board_commands WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
        if not cmd:
            return False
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
        result = operate(root, cmd, item).encode()[:700].decode(errors='ignore')
    except Exception as exc:
        result = f'未能确认操作结果（{str(exc)[:180] or type(exc).__name__}），请核对原线程；若已归档或不存在可另发新任务。'
    with business.db(root, True) as c:
        finish(c, cmd, result)
    return True
