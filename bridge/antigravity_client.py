"""Official Antigravity Desktop Sidecar adapter and transcript.jsonl parser."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

import t3_client

AGY_PREFIX = 'agy:'
AGY_PROJECT_PREFIX = 'agy::'
DEFAULT_AGY_HOME = Path.home() / '.gemini' / 'antigravity'
AGY_MODELS = [
    {'id': 'pro', 'label': 'Pro (最强)', 'provider': 'agy'},
    {'id': 'flash', 'label': 'Flash (快速)', 'provider': 'agy'},
    {'id': 'flash_lite', 'label': 'Flash Lite (极速)', 'provider': 'agy'},
]

_FILE_EDIT_TOOLS = {
    'edit_file',
    'write_file',
    'replace_file_content',
    'multi_replace_file_content',
}
_FILE_READ_TOOLS = {
    'read_file',
    'view_file',
    'view_file_outline',
    'view_code_item',
}
_USER_REQUEST_RE = re.compile(r'<user_request>\s*([\s\S]*?)\s*</user_request>', re.I)
_STRIP_TAG_BLOCKS_RE = re.compile(
    r'<(?:t3_code_instructions|runtime_info|additional_metadata|user_settings_change)\b[^>]*>'
    r'[\s\S]*?</(?:t3_code_instructions|runtime_info|additional_metadata|user_settings_change)>',
    re.I,
)
_THINKING_HEADING_RE = re.compile(r'(?m)^[ \t]*\*\*([^*\n]+)\*\*[ \t]*$')
_THINKING_BOLD_RE = re.compile(r'\*\*([^*\n]{2,80})\*\*')


def is_agy_thread_id(tid) -> bool:
    return isinstance(tid, str) and tid.startswith(AGY_PREFIX) and len(tid) > len(AGY_PREFIX)


def make_agy_thread_id(conv_id) -> str:
    raw = str(conv_id or '').strip()
    if not raw:
        return ''
    return raw if raw.startswith(AGY_PREFIX) else f'{AGY_PREFIX}{raw}'


def strip_agy_thread_id(tid) -> str:
    raw = str(tid or '').strip()
    if raw.startswith(AGY_PREFIX):
        return raw[len(AGY_PREFIX):]
    return raw


def is_agy_project_id(pid) -> bool:
    return isinstance(pid, str) and pid.startswith(AGY_PROJECT_PREFIX) and len(pid) > len(AGY_PROJECT_PREFIX)


def make_agy_project_id(project_id) -> str:
    raw = str(project_id or '').strip()
    if not raw:
        return ''
    return raw if raw.startswith(AGY_PROJECT_PREFIX) else f'{AGY_PROJECT_PREFIX}{raw}'


def strip_agy_project_id(pid) -> str:
    raw = str(pid or '').strip()
    if raw.startswith(AGY_PROJECT_PREFIX):
        return raw[len(AGY_PROJECT_PREFIX):]
    return raw


def antigravity_home(root=None) -> Path:
    cfg = t3_client.load_config(root) if root else {}
    raw = cfg.get('antigravity_home') or os.environ.get('WECOM_ANTIGRAVITY_HOME')
    return Path(str(raw)).expanduser() if raw else DEFAULT_AGY_HOME


def is_enabled(root=None) -> bool:
    cfg = t3_client.load_config(root) if root else {}
    return cfg.get('antigravity_enabled', True) is not False


def endpoint_file(root=None) -> Path:
    return antigravity_home(root) / 'sidecar_data' / 'wecom_bridge_sidecar' / 'bridge_endpoint.json'


def load_endpoint(root=None) -> dict | None:
    path = endpoint_file(root)
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get('host') != '127.0.0.1':
        return None
    port = data.get('port')
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return None
    token = data.get('token')
    if not isinstance(token, str) or not token.strip():
        return None
    return data


def _redact_token(text, token: str | None) -> str:
    s = str(text or '')
    if token:
        s = s.replace(token, '[REDACTED]')
    return s


def _request(root, method: str, path: str, payload: dict | None = None, *, timeout: float = 10.0) -> dict:
    ep = load_endpoint(root)
    if ep is None:
        raise RuntimeError('antigravity_sidecar_offline')
    token = ep['token'].strip()
    port = ep['port']
    url = f'http://127.0.0.1:{port}{path}'
    method_up = str(method or 'GET').upper()
    body_bytes = None
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    elif method_up == 'POST':
        body_bytes = b'{}'
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method_up)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            err_body = exc.read().decode('utf-8', errors='replace')
            err_json = json.loads(err_body) if err_body.strip() else {}
            if isinstance(err_json, dict) and err_json.get('error'):
                detail = str(err_json['error'])
            else:
                detail = err_body[:300]
        except Exception:
            detail = str(exc.reason or exc.code)
        raise RuntimeError(f'antigravity_http_{exc.code}: {_redact_token(detail, token)}') from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f'antigravity_connection_error: {_redact_token(exc.reason, token)}') from None
    except (OSError, TimeoutError) as exc:
        raise RuntimeError(f'antigravity_io_error: {_redact_token(exc, token)}') from None

    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f'antigravity_invalid_json: {exc}') from None
    if not isinstance(data, dict):
        raise RuntimeError('antigravity_invalid_response_type')
    return data


def server_status(root=None) -> tuple[bool, str]:
    if not is_enabled(root):
        return False, 'disabled'
    if load_endpoint(root) is None:
        return False, 'sidecar_offline'
    try:
        resp = _request(root, 'GET', '/health', timeout=1.5)
    except Exception as exc:
        return False, str(exc) or 'sidecar_unreachable'
    if resp.get('ok') and resp.get('has_ls'):
        return True, 'ok'
    if resp.get('ok') and not resp.get('has_ls'):
        return False, 'ls_unavailable'
    return False, str(resp.get('error') or 'sidecar_unhealthy')


def _map_run_state(run_state) -> str:
    s = str(run_state or '').strip().upper()
    if s in ('RUN_STATE_RUNNING', 'RUN_STATE_CANCELLING', 'RUNNING', 'CANCELLING'):
        return 'running'
    return 'idle'


def list_active_projects(root=None) -> list[dict]:
    if not is_enabled(root) or load_endpoint(root) is None:
        return []
    try:
        resp = _request(root, 'POST', '/api/list_projects', {}, timeout=10.0)
    except Exception:
        return []
    out = []
    for p in (resp.get('projects') or []):
        if not isinstance(p, dict):
            continue
        raw_pid = str(p.get('project_id') or '').strip()
        if not raw_pid:
            continue
        title = str(p.get('title') or '').strip() or raw_pid
        out.append({
            'project_id': make_agy_project_id(raw_pid),
            'raw_project_id': raw_pid,
            'title': title,
            'workspace_root': p.get('workspace_root') or '',
            'engine': 'agy',
        })
    return out


def list_recent_threads(root=None, *, limit=12, include_archived=False) -> list[dict]:
    if not is_enabled(root) or load_endpoint(root) is None:
        return []
    page_size = min(max(1, int(limit or 12)), 50)
    try:
        resp = _request(
            root,
            'POST',
            '/api/list_conversations',
            {'pageSize': page_size, 'includeArchived': bool(include_archived)},
            timeout=10.0,
        )
    except Exception:
        return []
    out = []
    for conv in (resp.get('conversations') or []):
        if not isinstance(conv, dict):
            continue
        conv_id = str(conv.get('id') or conv.get('conversationId') or '').strip()
        if not conv_id:
            continue
        annotations = conv.get('annotations') or {}
        if not isinstance(annotations, dict):
            annotations = {}
        state = conv.get('state') or {}
        if not isinstance(state, dict):
            state = {}
        meta = conv.get('metadata') or {}
        if not isinstance(meta, dict):
            meta = {}
        title = (
            annotations.get('title')
            or conv.get('annotationTitle')
            or state.get('summary')
            or conv_id[:8]
        )
        title = str(title).strip() or conv_id[:8]
        raw_pid = str(meta.get('projectId') or conv.get('projectId') or '').strip()
        if raw_pid == 'outside-of-project':
            raw_pid = ''
        project_title = conv.get('projectTitle') or ('Antigravity' if not raw_pid else raw_pid[:8])
        status = _map_run_state(state.get('runState'))
        updated_at = state.get('updateTime') or meta.get('createTime') or ''
        out.append({
            'thread_id': make_agy_thread_id(conv_id),
            'title': title,
            'project_id': make_agy_project_id(raw_pid) if raw_pid else '',
            'project_title': str(project_title).strip() or 'Antigravity',
            'status': status,
            'has_pending': False,
            'updated_at': updated_at,
            'latest_run_id': None,
            'engine': 'agy',
        })
    return out[:page_size]


def _transcript_path(app_data_dir, conv_id) -> Path | None:
    if not app_data_dir or not isinstance(conv_id, str):
        return None
    if conv_id in ('.', '..') or not re.fullmatch(r'[A-Za-z0-9._-]+', conv_id):
        return None
    try:
        brain_root = (Path(app_data_dir) / 'brain').resolve()
        candidate = (brain_root / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl').resolve()
        if os.path.commonpath([str(brain_root), str(candidate)]) != str(brain_root):
            return None
        if candidate == brain_root:
            return None
        return candidate
    except (OSError, ValueError):
        return None


def _clean_user_input(raw_content) -> str:
    s = str(raw_content or '').strip()
    if not s:
        return ''
    m = _USER_REQUEST_RE.search(s)
    if m:
        s = m.group(1).strip()
    s = _STRIP_TAG_BLOCKS_RE.sub('', s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


def _unwrap_tool_arg(val):
    if isinstance(val, str):
        s = val.strip()
        if s.startswith(('"', '[', '{')):
            try:
                return json.loads(s)
            except (ValueError, TypeError):
                return val
    return val


def _safe_basename(raw_path) -> str:
    s = str(raw_path or '').strip()
    if not s:
        return ''
    s = s.replace('\\', '/').lstrip('/')
    return Path(s).name or ''


def _extract_path_arg(args: dict) -> str:
    for key in ('Path', 'AbsolutePath', 'TargetFile', 'File', 'path', 'file_path'):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            bn = _safe_basename(val)
            if bn:
                return bn
    return ''


def _format_tool_activity(tool_name: str, args: dict) -> str:
    low = tool_name.lower()
    if low in _FILE_READ_TOOLS:
        bn = _extract_path_arg(args)
        return f'📖 读取 {bn}' if bn else '📖 读取文件'
    if low in _FILE_EDIT_TOOLS:
        bn = _extract_path_arg(args)
        return f'✏️ 编辑 {bn}' if bn else '✏️ 编辑文件'
    if low in ('run_command', 'command_status', 'send_command_input'):
        return '⚙️ 执行命令'
    if low in ('search_web', 'read_url_content'):
        return '🔍 搜索网页'
    if low in ('grep_search', 'find_by_name', 'list_dir'):
        return '🔍 检索代码'
    if low == 'invoke_subagent':
        role = str(args.get('Role') or args.get('role') or args.get('TypeName') or '').strip()
        return f'🤖 委派子代理 {role}' if role else '🤖 委派子代理'
    if low == 'update_steps':
        return '📋 更新执行步骤'
    return f'🔧 {tool_name}' if tool_name else '🔧 调用工具'


def parse_transcript(transcript_path, *, max_messages=32) -> dict:
    empty_progress = {
        'todo_steps': [],
        'active_subagents': [],
        'changed_files': [],
        'tool_count': 0,
        'latest_activity': '',
        'streaming_text': '',
    }
    if not transcript_path:
        return {
            'messages': [],
            'turn_count': 0,
            'latest_run_id': None,
            'last_error': None,
            'progress': empty_progress,
        }
    tpath = Path(transcript_path)
    if not tpath.is_file():
        return {
            'messages': [],
            'turn_count': 0,
            'latest_run_id': None,
            'last_error': None,
            'progress': empty_progress,
        }

    messages = []
    turn_count = 0
    current_run_id = None
    latest_run_id = None

    todo_steps = []
    active_subagents = []
    seen_subagents = set()
    changed_files = []
    seen_files = set()
    tool_count = 0
    latest_activity = ''
    streaming_text = ''
    last_error = None

    try:
        lines = tpath.read_text(encoding='utf-8-sig', errors='replace').splitlines()
    except OSError:
        lines = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(ev, dict):
            continue

        source = str(ev.get('source') or '')
        ev_type = str(ev.get('type') or '')
        status = str(ev.get('status') or '')
        step_index = ev.get('step_index')

        if source == 'USER_EXPLICIT' and ev_type == 'USER_INPUT':
            turn_count += 1
            current_run_id = (
                f'agy_step_{step_index}' if step_index is not None else f'agy_turn_{turn_count}'
            )
            latest_run_id = current_run_id

            todo_steps = []
            active_subagents = []
            seen_subagents = set()
            changed_files = []
            seen_files = set()
            tool_count = 0
            latest_activity = ''
            streaming_text = ''
            last_error = None

            user_text = _clean_user_input(ev.get('content') or '')
            if user_text:
                messages.append({'role': 'user', 'text': user_text, 'runId': current_run_id})
            continue

        if source == 'MODEL' and ev_type == 'PLANNER_RESPONSE':
            last_error = None
            thinking = ev.get('thinking')
            if isinstance(thinking, str) and thinking.strip():
                headings = _THINKING_HEADING_RE.findall(thinking)
                if not headings:
                    headings = _THINKING_BOLD_RE.findall(thinking)
                if headings:
                    latest_activity = f'🧠 {headings[-1].strip()}'

            tcalls = ev.get('tool_calls')
            if isinstance(tcalls, list):
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    tool_count += 1
                    tname = str(tc.get('name') or '').strip()
                    raw_args = tc.get('args') if isinstance(tc.get('args'), dict) else {}
                    args = {k: _unwrap_tool_arg(v) for k, v in raw_args.items()}

                    if tname in _FILE_EDIT_TOOLS:
                        bn = _extract_path_arg(args)
                        if bn and bn not in seen_files:
                            seen_files.add(bn)
                            changed_files.append(bn)

                    if tname == 'update_steps':
                        raw_steps = _unwrap_tool_arg(args.get('steps'))
                        if isinstance(raw_steps, list):
                            parsed_steps = []
                            for st in raw_steps:
                                if not isinstance(st, dict):
                                    continue
                                title = str(
                                    _unwrap_tool_arg(st.get('title'))
                                    or _unwrap_tool_arg(st.get('text'))
                                    or ''
                                ).strip()
                                if not title:
                                    continue
                                st_status = str(_unwrap_tool_arg(st.get('status')) or 'pending').strip().lower()
                                parsed_steps.append({'text': title, 'status': st_status})
                            todo_steps = parsed_steps

                    if tname == 'invoke_subagent':
                        role = str(
                            _unwrap_tool_arg(args.get('Role'))
                            or _unwrap_tool_arg(args.get('role'))
                            or _unwrap_tool_arg(args.get('TypeName'))
                            or '子代理'
                        ).strip()
                        if role and role not in seen_subagents:
                            seen_subagents.add(role)
                            active_subagents.append(role)

                    latest_activity = _format_tool_activity(tname, args)

            content = ev.get('content')
            if isinstance(content, str) and content.strip():
                txt = content.strip()
                streaming_text = txt
                messages.append({'role': 'assistant', 'text': txt, 'runId': current_run_id})
            continue

        if ev_type == 'ERROR_MESSAGE' or (ev_type == 'GENERIC' and status == 'ERROR'):
            err_val = ev.get('error') or ev.get('content') or ev.get('message') or 'unknown_error'
            last_error = str(err_val).strip() or 'unknown_error'
            continue

        if ev_type != 'SYSTEM_MESSAGE':
            last_error = None

    sliced = messages[-max_messages:] if (max_messages and max_messages > 0) else messages
    return {
        'messages': sliced,
        'turn_count': turn_count,
        'latest_run_id': latest_run_id,
        'last_error': last_error,
        'progress': {
            'todo_steps': todo_steps,
            'active_subagents': active_subagents,
            'changed_files': changed_files,
            'tool_count': tool_count,
            'latest_activity': latest_activity,
            'streaming_text': streaming_text,
        },
    }


def _app_data_dir(root=None) -> Path:
    ep = load_endpoint(root)
    if isinstance(ep, dict) and ep.get('app_data_dir'):
        return Path(str(ep['app_data_dir']))
    return antigravity_home(root)


def show_thread(root, thread_id, *, messages=6, timeout=30) -> dict:
    conv_id = strip_agy_thread_id(thread_id)
    resp = _request(root, 'POST', '/api/get_conversation', {'conversationId': conv_id}, timeout=timeout)
    conv = resp.get('conversation') if isinstance(resp.get('conversation'), dict) else resp
    if not isinstance(conv, dict):
        raise RuntimeError('antigravity_invalid_conversation')

    annotations = conv.get('annotations') if isinstance(conv.get('annotations'), dict) else {}
    state = conv.get('state') if isinstance(conv.get('state'), dict) else {}
    meta = conv.get('metadata') if isinstance(conv.get('metadata'), dict) else {}

    status = _map_run_state(state.get('runState'))
    title = (
        annotations.get('title')
        or conv.get('annotationTitle')
        or state.get('summary')
        or conv_id[:8]
    )
    title = str(title).strip() or conv_id[:8]
    raw_pid = str(meta.get('projectId') or conv.get('projectId') or '').strip()
    if raw_pid == 'outside-of-project':
        raw_pid = ''
    project_id = make_agy_project_id(raw_pid) if raw_pid else ''
    archived = bool(
        conv.get('archived')
        or annotations.get('archived')
        or state.get('archived')
        or meta.get('archived')
    )

    tpath = _transcript_path(_app_data_dir(root), conv_id)
    parsed = parse_transcript(tpath, max_messages=messages)
    latest_run_id = parsed['latest_run_id']
    active_run_id = (latest_run_id or 'agy_active') if status == 'running' else None

    return {
        'thread': {
            'threadId': make_agy_thread_id(conv_id),
            'projectId': project_id,
            'projectTitle': str(conv.get('projectTitle') or ('Antigravity' if not raw_pid else raw_pid[:8])),
            'title': title,
            'status': status,
            'activeRunId': active_run_id,
            'runCount': parsed['turn_count'],
            'latestRunId': latest_run_id,
            'pendingRequestCount': 0,
            'pendingBackgroundTasks': [],
            'blockedOnThreadWait': False,
            'archived': archived,
            'lastError': parsed['last_error'],
            'updatedAt': state.get('updateTime') or meta.get('createTime') or '',
            'engine': 'agy',
        },
        'messages': parsed['messages'],
        'error': None,
    }


def read_live_run_progress(root, thread_id, run_id=None) -> dict:
    conv_id = strip_agy_thread_id(thread_id)
    if not conv_id:
        return {}
    tpath = _transcript_path(_app_data_dir(root), conv_id)
    if not tpath or not tpath.is_file():
        return {}
    parsed = parse_transcript(tpath, max_messages=8)
    return parsed.get('progress') or {}


def start_thread(root, project_id, model, title, prompt, *, wait=False, options=None) -> dict:
    clean_pid = strip_agy_project_id(project_id)
    clean_model = strip_agy_project_id(model) or 'pro'
    if clean_model == 'agy':
        clean_model = 'pro'
    payload: dict = {'model': clean_model}
    if clean_pid:
        payload['projectId'] = clean_pid
    if title:
        payload['title'] = str(title)[:120]
    if prompt:
        payload['prompt'] = str(prompt)
    try:
        resp = _request(root, 'POST', '/api/create_conversation', payload, timeout=30.0)
    except Exception as exc:
        return {
            'exit_code': 1,
            'thread_id': None,
            'run_id': None,
            'status': 'failed',
            'reply': '',
            'error': str(exc)[:500],
            'waiting_for_answer': False,
            'raw': {},
        }
    conv = resp.get('conversation') if isinstance(resp.get('conversation'), dict) else resp
    conv_id = str((conv.get('id') if isinstance(conv, dict) else '') or (conv.get('conversationId') if isinstance(conv, dict) else '') or '').strip()
    if not conv_id:
        return {
            'exit_code': 1,
            'thread_id': None,
            'run_id': None,
            'status': 'failed',
            'reply': '',
            'error': 'missing_conversation_id',
            'waiting_for_answer': False,
            'raw': resp,
        }
    return {
        'exit_code': 0,
        'thread_id': make_agy_thread_id(conv_id),
        'run_id': None,
        'status': 'running',
        'reply': '',
        'error': None,
        'waiting_for_answer': False,
        'raw': resp,
    }


def send_message(root, thread_id, message, *, wait=False, timeout=45, model=None, project_id=None) -> dict:
    conv_id = strip_agy_thread_id(thread_id)
    payload: dict = {
        'conversationId': conv_id,
        'message': str(message),
    }
    if model:
        clean_model = strip_agy_project_id(model)
        if clean_model and clean_model != 'agy':
            payload['model'] = clean_model
    if project_id:
        clean_pid = strip_agy_project_id(project_id)
        if clean_pid:
            payload['projectId'] = clean_pid
    try:
        resp = _request(root, 'POST', '/api/send_as_user', payload, timeout=timeout)
    except Exception as exc:
        return {
            'exit_code': 1,
            'thread_id': make_agy_thread_id(conv_id),
            'run_id': None,
            'status': 'failed',
            'reply': '',
            'error': str(exc)[:500],
            'waiting_for_answer': False,
            'raw': {},
        }
    return {
        'exit_code': 0,
        'thread_id': make_agy_thread_id(conv_id),
        'run_id': None,
        'status': 'running',
        'reply': '',
        'error': None,
        'waiting_for_answer': False,
        'raw': resp,
    }


def interrupt_run(root, thread_id, run_id=None) -> dict:
    return {
        'ok': False,
        'error': 'Antigravity 桌面端官方接口暂不支持远程中断，请在桌面窗口点击停止按钮。',
    }


def extract_latest_reply(info) -> str:
    messages = info.get('messages') if isinstance(info, dict) and isinstance(info.get('messages'), list) else []
    for m in reversed(messages):
        if isinstance(m, dict) and m.get('role') == 'assistant':
            txt = m.get('text')
            if isinstance(txt, str) and txt.strip():
                return txt.strip()
    return ''
