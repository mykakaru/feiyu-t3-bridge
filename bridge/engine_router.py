"""Unified dual-engine router over T3 Code and Antigravity Desktop Sidecar."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import re
import json
from pathlib import Path
import sqlite3

import antigravity_client
import t3_client

_RUNNING_ITEM_STATUSES = {'running', 'starting', 'working', 'in_progress'}
_TOOL_ITEM_TYPES = {'command_execution', 'file_change', 'file_search', 'dynamic_tool', 'subagent'}


def is_agy_thread(thread_id) -> bool:
    return antigravity_client.is_agy_thread_id(thread_id)


def is_agy_project(project_id) -> bool:
    return antigravity_client.is_agy_project_id(project_id)


def engine_of_thread(thread_id) -> str:
    return 'agy' if is_agy_thread(thread_id) else 't3'


def engine_badge(engine_or_tid) -> str:
    if engine_or_tid == 'agy' or is_agy_thread(engine_or_tid):
        return '[AGY]'
    return '[T3]'


def antigravity_available(root=None) -> tuple[bool, str]:
    if not antigravity_client.endpoint_file(root).is_file():
        return False, "sidecar_offline"
    try:
        return antigravity_client.server_status(root)
    except Exception as exc:
        return False, f'error:{type(exc).__name__}'


def t3_available(root=None) -> tuple[bool, str]:
    try:
        st = t3_client.server_status(root)
        return bool(st.get('ok')), str(st.get('reason') or '')
    except Exception as exc:
        return False, f'error:{type(exc).__name__}'


def _parse_ts_epoch(value) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return 0.0
    s = value.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _list_t3_recent_threads(root, *, limit=12) -> list[dict]:
    limit = max(1, min(100, int(limit or 12)))
    sql = """
        SELECT
            t.thread_id,
            t.title,
            t.project_id,
            p.title AS project_title,
            t.updated_at AS thread_updated_at,
            r.run_id AS latest_run_id,
            r.status AS run_status,
            r.requested_at AS run_requested_at,
            r.completed_at AS run_completed_at,
            EXISTS(
                SELECT 1 FROM orchestration_v2_projection_runtime_requests rq
                WHERE rq.thread_id = t.thread_id AND rq.status IN ('pending', 'waiting')
            ) AS has_pending
        FROM orchestration_v2_projection_threads t
        JOIN projection_projects p ON p.project_id = t.project_id
        LEFT JOIN orchestration_v2_projection_runs r ON r.run_id = (
            SELECT r2.run_id FROM orchestration_v2_projection_runs r2
            WHERE r2.thread_id = t.thread_id
            ORDER BY r2.ordinal DESC
            LIMIT 1
        )
        WHERE t.deleted_at IS NULL
          AND t.archived_at IS NULL
          AND p.deleted_at IS NULL
          AND p.archived_at IS NULL
          AND t.thread_id NOT LIKE 'thread:subagent:%'
          AND t.thread_id NOT LIKE 'thread:delegated-task:%'
          AND COALESCE(
              json_extract(t.payload_json, '$.lineage.relationshipToParent'),
              json_extract(t.payload_json, '$.relationshipToParent'),
              json_extract(t.payload_json, '$.relationship_to_parent'),
              ''
          ) <> 'subagent'
        ORDER BY MAX(
            COALESCE(t.updated_at, ''),
            COALESCE(r.completed_at, ''),
            COALESCE(r.requested_at, '')
        ) DESC
        LIMIT ?
    """
    try:
        with closing(t3_client._projection(root)) as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
    except Exception:
        return []

    results = []
    for row in rows:
        candidates = [
            x for x in (
                row['thread_updated_at'],
                row['run_completed_at'],
                row['run_requested_at'],
            )
            if isinstance(x, str) and x
        ]
        updated_at = max(candidates) if candidates else ''
        results.append({
            'thread_id': row['thread_id'],
            'title': (row['title'] or '').strip() or row['thread_id'],
            'project_id': row['project_id'],
            'project_title': (row['project_title'] or '').strip() or row['project_id'],
            'status': str(row['run_status'] or 'idle').lower(),
            'has_pending': bool(row['has_pending']),
            'updated_at': updated_at,
            'latest_run_id': row['latest_run_id'],
            'engine': 't3',
        })
    return results


def list_recent_threads(root, *, limit=12, engine_filter=None) -> list[dict]:
    limit = max(1, min(100, int(limit or 12)))
    filt = str(engine_filter).strip().lower() if engine_filter else 'all'
    if filt not in ('all', 't3', 'agy'):
        filt = 'all'

    items = []
    if filt in ('all', 't3'):
        items.extend(_list_t3_recent_threads(root, limit=limit))

    if filt in ('all', 'agy') and antigravity_client.endpoint_file(root).is_file() and antigravity_client.is_enabled(root):
        try:
            agy_items = antigravity_client.list_recent_threads(root, limit=limit)
            for item in agy_items:
                if isinstance(item, dict):
                    tagged = dict(item)
                    tagged['engine'] = 'agy'
                    items.append(tagged)
        except Exception:
            pass

    items.sort(key=lambda item: _parse_ts_epoch(item.get('updated_at')), reverse=True)
    return items[:limit]


def list_active_projects(root, *, engine_filter=None) -> list[dict]:
    filt = str(engine_filter).strip().lower() if engine_filter else 'all'
    if filt not in ('all', 't3', 'agy'):
        filt = 'all'

    projects = []
    if filt in ('all', 't3'):
        try:
            for p in (t3_client.list_active_projects(root) or []):
                if isinstance(p, dict) and p.get('project_id'):
                    item = dict(p)
                    item['engine'] = 't3'
                    projects.append(item)
        except Exception:
            pass

    if filt in ('all', 'agy') and antigravity_client.endpoint_file(root).is_file() and antigravity_client.is_enabled(root):
        try:
            for p in (antigravity_client.list_active_projects(root) or []):
                if isinstance(p, dict) and p.get('project_id'):
                    item = dict(p)
                    item['engine'] = 'agy'
                    projects.append(item)
        except Exception:
            pass

    return projects


def show_thread(root, thread_id, *, messages=6, timeout=30) -> dict:
    if is_agy_thread(thread_id):
        return antigravity_client.show_thread(root, thread_id, messages=messages, timeout=timeout)
    return t3_client.show_thread(root, thread_id, messages=messages, timeout=timeout)


def start_thread(root, engine, project_id, provider, model, title, prompt, *, wait=False, options=None) -> dict:
    eng = str(engine or '').strip().lower()
    if not eng:
        eng = 'agy' if (is_agy_project(project_id) or str(provider or '').strip().lower() == 'agy') else 't3'
    if eng == 'agy':
        return antigravity_client.start_thread(
            root, project_id, model, title, prompt, wait=wait, options=options,
        )
    return t3_client.start_thread(
        root, project_id, provider, model, title, prompt, wait=wait, options=options,
    )


def send_message(root, thread_id, message, *, wait=False, timeout=45) -> dict:
    if is_agy_thread(thread_id):
        return antigravity_client.send_message(root, thread_id, message, wait=wait, timeout=timeout)
    return t3_client.send_message(root, thread_id, message, wait=wait, timeout=timeout, mode="auto")


def interrupt_run(root, thread_id, run_id=None) -> dict:
    if is_agy_thread(thread_id):
        return antigravity_client.interrupt_run(root, thread_id, run_id=run_id)
    return t3_client.interrupt_run(root, thread_id, run_id)


def _safe_basename(raw_path) -> str:
    s = str(raw_path or '').strip()
    if not s:
        return ''
    s = s.replace('\\', '/').lstrip('/')
    return Path(s).name or ''


def _extract_dynamic_read_basename(payload) -> str:
    inp = payload.get('input')
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except (ValueError, TypeError):
            inp = None
    if isinstance(inp, dict):
        for key in ('Path', 'path', 'file_path', 'fileName', 'target_file', 'TargetFile', 'AbsolutePath'):
            val = inp.get(key)
            if isinstance(val, str) and val.strip():
                b = _safe_basename(val)
                if b:
                    return b
    title_val = str(payload.get('title') or '').strip()
    if title_val.lower().startswith('read '):
        b = _safe_basename(title_val[5:].strip())
        if b:
            return b
    return ''


def _derive_latest_activity(item_type, item_status, payload) -> str:
    if item_type == 'command_execution':
        return '⚙️ 正在执行命令' if item_status in _RUNNING_ITEM_STATUSES else '⚙️ 已执行命令'
    if item_type == 'file_change':
        basename = _safe_basename(payload.get('fileName') or payload.get('path'))
        return f'✏️ 修改文件 {basename}' if basename else '✏️ 修改文件中'
    if item_type == 'file_search':
        return '🔍 检索代码中'
    if item_type == 'dynamic_tool':
        tool_name = str(payload.get('toolName') or '').strip()
        low = tool_name.lower()
        if low in ('read', 'read_file'):
            basename = _extract_dynamic_read_basename(payload)
            return f'📖 读取 {basename}' if basename else '📖 读取文件'
        if low in ('edit', 'write', 'edit_file', 'write_file'):
            return '✏️ 编辑文件'
        if low in ('search', 'grep', 'grep_search', 'search_web'):
            return '🔍 检索代码'
        return f'🔧 调用工具 {tool_name}' if tool_name else '🔧 调用工具中'
    if item_type == 'reasoning':
        return '🧠 思考分析中'
    if item_type == 'assistant_message':
        return '✍️ 正在生成回复'
    if item_type == 'todo_list':
        return '📋 更新执行步骤'
    return '⏳ 思考处理中'


def _read_t3_live_run_progress(root, thread_id, run_id, *, after_ordinal=None) -> dict:
    if not thread_id or not run_id:
        return {}
    sql = """
        SELECT type, status, payload_json
        FROM orchestration_v2_projection_turn_items
        WHERE thread_id=? AND run_id=? AND (? IS NULL OR ordinal>?)
        ORDER BY ordinal ASC
    """
    try:
        with closing(t3_client._projection(root)) as conn:
            rows = conn.execute(sql, (thread_id, run_id, after_ordinal, after_ordinal)).fetchall()
    except (OSError, sqlite3.Error):
        return {}

    if not rows:
        return {}

    todo_steps = []
    active_subagents = []
    changed_files = []
    seen_files = set()
    tool_count = 0
    streaming_text = ''
    latest_non_user = None

    for row in rows:
        item_type = str(row['type'] or '').strip()
        item_status = str(row['status'] or '').strip().lower()
        raw_json = row['payload_json']
        try:
            payload = json.loads(raw_json) if raw_json else {}
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        if item_type == 'todo_list':
            raw_steps = payload.get('steps')
            if isinstance(raw_steps, list):
                parsed_steps = []
                for st in raw_steps:
                    if not isinstance(st, dict):
                        continue
                    st_text = str(st.get('text') or '').strip()
                    if not st_text:
                        continue
                    parsed_steps.append({
                        'text': st_text,
                        'status': str(st.get('status') or 'pending').strip().lower(),
                    })
                todo_steps = parsed_steps

        if item_type == 'subagent' and item_status in _RUNNING_ITEM_STATUSES:
            sub_title = str(payload.get('title') or payload.get('subagentId') or '子代理').strip()
            if sub_title:
                active_subagents.append(sub_title)

        if item_type == 'file_change':
            bn = _safe_basename(payload.get('fileName') or payload.get('path'))
            if bn and bn not in seen_files:
                seen_files.add(bn)
                changed_files.append(bn)

        if item_type in _TOOL_ITEM_TYPES:
            tool_count += 1

        if item_type == 'assistant_message':
            txt = str(payload.get('text') or '').strip()
            if txt:
                streaming_text = txt

        if item_type not in ('user_message', 'checkpoint'):
            latest_non_user = (item_type, item_status, payload)

    if active_subagents:
        latest_activity = f"🤖 子代理执行中：{'、'.join(active_subagents[:2])}"
    elif latest_non_user is not None:
        latest_activity = _derive_latest_activity(*latest_non_user)
    else:
        latest_activity = '⏳ 思考处理中'

    return {
        'todo_steps': todo_steps,
        'active_subagents': active_subagents,
        'changed_files': changed_files,
        'tool_count': tool_count,
        'latest_activity': latest_activity,
        'streaming_text': streaming_text,
    }


def read_live_run_progress(root, thread_id, run_id=None, *, after_ordinal=None) -> dict:
    if is_agy_thread(thread_id):
        return antigravity_client.read_live_run_progress(root, thread_id, run_id=run_id)
    return _read_t3_live_run_progress(root, thread_id, run_id, after_ordinal=after_ordinal)


def extract_latest_reply(thread_id, info) -> str:
    if is_agy_thread(thread_id):
        return antigravity_client.extract_latest_reply(info)
    return t3_client._extract_latest_reply(info)


_T3_HEADER_RE = re.compile(r'(?m)^[ \t]*\[T3 Code:[^\n]*\][ \t]*\n?')
_FEIYU_JSON_RE = re.compile(r'<<<FEIYU_JSON>>>[\s\S]*?(?:<<<END_FEIYU_JSON>>>|$)')
_FILE_LINK_RE = re.compile(r'\[([^\]]+)\]\(file://[^)\n]+\)')
_FENCED_CODE_RE = re.compile(r'```[^\n]*\n([\s\S]*?)```')
_HR_LINE_RE = re.compile(r'(?m)^[ \t]*(?:-{3,}|={3,}|\*{3,})[ \t]*$\n?')
_TABLE_SEP_RE = re.compile(
    r'(?m)^[ \t]*\|?(?:[ \t]*:?-{1,}:?[ \t]*\|)+[ \t]*(?::?-{1,}:?[ \t]*\|?)?[ \t]*$\n?'
)
_TABLE_ROW_RE = re.compile(r'(?m)^[ \t]*\|(.+)\|[ \t]*$')


def _msg_run_id(msg):
    rid = msg.get('runId')
    if isinstance(rid, str):
        return rid.strip()
    return str(rid or '').strip()


def dedupe_turn_messages(messages):
    valid = [
        m for m in (messages or [])
        if isinstance(m, dict)
        and m.get('role') in ('user', 'assistant')
        and isinstance(m.get('text'), str)
        and m.get('text').strip()
    ]
    last_by_run = {}
    for i, m in enumerate(valid):
        if m.get('role') == 'assistant':
            rid = _msg_run_id(m)
            if rid:
                last_by_run[rid] = i

    stage1 = []
    for i, m in enumerate(valid):
        if m.get('role') == 'assistant':
            rid = _msg_run_id(m)
            if rid and i != last_by_run[rid]:
                continue
        stage1.append(m)

    deduped = []
    for m in stage1:
        rid = _msg_run_id(m)
        if (
            m.get('role') == 'assistant'
            and not rid
            and deduped
            and deduped[-1].get('role') == 'assistant'
            and not _msg_run_id(deduped[-1])
        ):
            deduped[-1] = m
        else:
            deduped.append(m)
    return deduped


def strip_protocol_noise(text):
    s = (text or '').replace('\r\n', '\n')
    s = _T3_HEADER_RE.sub('', s)
    s = _FEIYU_JSON_RE.sub('', s)
    s = re.sub(r'(?m)[ \t]+$', '', s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


def compact_history_text(text):
    s = strip_protocol_noise(text)
    if not s:
        return ''
    s = _FILE_LINK_RE.sub(r'\1', s)

    placeholders = {}

    def _replace_code(m):
        body = m.group(1)
        non_empty = [ln for ln in body.splitlines() if ln.strip()]
        if len(non_empty) > 3:
            return f'[代码块，共 {len(non_empty)} 行]'
        if not non_empty:
            return ''
        token = f'__FOCUS_CB_{len(placeholders)}__'
        while token in s:
            token = f'__FOCUS_CB_{len(placeholders)}_{len(token)}__'
        placeholders[token] = m.group(0)
        return token

    s = _FENCED_CODE_RE.sub(_replace_code, s)
    s = _HR_LINE_RE.sub('', s)
    s = _TABLE_SEP_RE.sub('', s)
    s = _TABLE_ROW_RE.sub(
        lambda m: ' · '.join(c for c in (x.strip() for x in m.group(1).split('|')) if c),
        s,
    )
    s = re.sub(r'(?m)[ \t]+$', '', s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    for token, original in placeholders.items():
        s = s.replace(token, original)
    return s.strip()


def _trim_text(text, max_chars):
    s = (text or '').strip()
    if len(s) <= max_chars:
        return s
    return s[:max_chars].rstrip() + '\n…（已截断）'


def format_recent_messages(messages, max_count=4, *, full=False, latest_limit=None):
    deduped = dedupe_turn_messages(messages)
    recent = deduped[-max_count:] if max_count > 0 else []
    if not recent:
        return '（暂无历史消息）'

    cleaner = strip_protocol_noise if full else compact_history_text
    older_limit = 1000 if full else 140
    assistant_latest_limit = (4000 if full else 500) if latest_limit is None else int(latest_limit)

    cleaned_items = []
    for m in recent:
        cleaned = cleaner(m['text'])
        if cleaned:
            cleaned_items.append((m.get('role'), cleaned))
    if not cleaned_items:
        return '（暂无历史消息）'

    last_assistant_idx = -1
    for i, (role, _) in enumerate(cleaned_items):
        if role == 'assistant':
            last_assistant_idx = i

    blocks = []
    for i, (role, cleaned) in enumerate(cleaned_items):
        role_label = '🧑 **我**' if role == 'user' else '🤖 **助手**'
        limit = assistant_latest_limit if i == last_assistant_idx else older_limit
        trimmed = _trim_text(cleaned, limit)
        if '\n' in trimmed:
            blocks.append(f'{role_label}：\n{trimmed}')
        else:
            blocks.append(f'{role_label}：{trimmed}')
    return '\n\n'.join(blocks)


def _format_elapsed(elapsed_s):
    secs = max(0, int(elapsed_s))
    if secs < 60:
        return f'{secs}秒'
    mins, rem = divmod(secs, 60)
    return f'{mins}分{rem}秒'


def format_live_progress(title, elapsed_s, progress):
    """Format a compact Markdown progress card (<=3000 chars) and structural signature."""
    prog = progress if isinstance(progress, dict) else {}
    latest_activity = str(prog.get('latest_activity') or '⏳ 思考处理中').strip() or '⏳ 思考处理中'
    todo_steps = prog.get('todo_steps') or []
    changed_files = prog.get('changed_files') or []
    tool_count = int(prog.get('tool_count') or 0)
    streaming_text = str(prog.get('streaming_text') or '').strip()

    duration = f'（{_format_elapsed(elapsed_s)}）' if elapsed_s is not None else ''
    lines = [f'⏳ **「{title}」处理中**{duration}']

    status_parts = [latest_activity]
    if tool_count > 0:
        status_parts.append(f'已执行 {tool_count} 步')
    if changed_files:
        preview = ', '.join(changed_files[:3]) + (' 等' if len(changed_files) > 3 else '')
        status_parts.append(f'已改 {len(changed_files)} 个文件（{preview}）')
    lines.append(' · '.join(status_parts))

    if prog.get('active_subagents'):
        lines.append('子 Agent：' + '、'.join(map(str, prog['active_subagents'])))

    if todo_steps:
        icon_map = {
            'completed': '✅',
            'done': '✅',
            'in_progress': '🔄',
            'running': '🔄',
            'working': '🔄',
            'pending': '⬜',
            'failed': '❌',
            'error': '❌',
        }
        step_lines = []
        for st in todo_steps[:6]:
            if not isinstance(st, dict):
                continue
            st_text = str(st.get('text') or '').strip()
            if not st_text:
                continue
            st_status = str(st.get('status') or 'pending').lower()
            step_lines.append(f"{icon_map.get(st_status, '⬜')} {st_text}")
        if step_lines:
            lines.append('')
            lines.extend(step_lines)

    if streaming_text:
        cleaned = strip_protocol_noise(streaming_text)
        if cleaned:
            lines.append('\n---\n' + _trim_text(cleaned, 600))

    rendered = '\n'.join(lines)
    if len(rendered) > 3000:
        rendered = _trim_text(rendered, 2985)

    stream_hash = hashlib.sha256(streaming_text.encode('utf-8')).hexdigest()[:16] if streaming_text else ''
    bucket = int(max(0.0, float(elapsed_s or 0)) // 15)
    sig_obj = {
        'act': latest_activity,
        'todo': todo_steps,
        'files': changed_files,
        'tools': tool_count,
        'stream': stream_hash,
        'bucket': bucket,
    }
    progress_sig = hashlib.sha256(
        json.dumps(sig_obj, sort_keys=True, ensure_ascii=False).encode('utf-8')
    ).hexdigest()[:24]
    return rendered, progress_sig


