"""Zero-LLM workspace P4 version dashboard and update-summary ledger."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import time

import agent_relay
import business_queue as business
import chat_feedback
import group_replies
from identity import resolve

TZ_SHANGHAI = timezone(timedelta(hours=8))

COMMAND = re.compile(
    r'^(?:[@＠]大肥鱼[\s\u2005\u200b]*)?【看版本】'
    r'(?:\s*(快查|cache|本地|local|刷新|refresh|详细|detail))?[。！!\s]*$',
    re.I,
)
RESERVED = re.compile(r'^(?:[@＠]大肥鱼[\s\u2005\u200b]*)?【看版本】', re.I)

STALE_WORKING_SECONDS = 120.0
P4_TIMEOUT_SECONDS = 12.0
MAX_HISTORY_PER_WORKSPACE = 15

P4_EXE = os.environ.get('FEIYU_P4_EXE', 'p4')
P4_PORT = os.environ.get('P4PORT', '')
P4_USER = os.environ.get('P4USER', '')
DEPOT_ROOT = os.environ.get('FEIYU_DEPOT_ROOT', '//example/main')
ENGINE_WATCH_SUMMARY = Path(os.environ.get('FEIYU_ENGINE_WATCH_SUMMARY', 'engine-watch-summary.json'))
WORKSPACES = {name: {'label': name, 'root': os.environ.get('FEIYU_' + name.upper() + '_ROOT', ''),
                     'client': os.environ.get('FEIYU_' + name.upper() + '_CLIENT', '')}
              for name in ('dev1', 'dev2')}
WORKSPACE_ALIASES = {'dev': 'dev1', 'dev1': 'dev1', 'old': 'dev1', '老工程': 'dev1',
                     'dev2': 'dev2', 'new': 'dev2', '新工程': 'dev2'}
for name, workspace in WORKSPACES.items():
    for alias in (workspace['client'], workspace['root']):
        if alias:
            WORKSPACE_ALIASES[alias.lower()] = name

SYNC_STATUS_LABELS = {
    'ok': '完整同步',
    'partial': '部分同步',
    'skipped': '已跳过',
    'failed': '同步失败',
    'no_update': '无新改动',
}

BUILD_STATUS_LABELS = {
    'succeeded': '编译通过',
    'up_to_date': '无需重编',
    'skipped': '跳过编译',
    'failed': '编译失败',
    'not_needed': '无需编译',
}

SOURCE_LABELS = {
    'morning_0810': '晨更',
    'manual': '手动更新',
    'adhoc_agent': '临时更新',
}


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS version_board_requests(
        cid TEXT PRIMARY KEY REFERENCES cases(id),
        action TEXT NOT NULL DEFAULT 'live',
        is_group INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'pending',
        started REAL,
        result TEXT
    )""")
    c.execute('CREATE INDEX IF NOT EXISTS version_requests_due ON version_board_requests(state, started)')


def _queue_reply(c, item, cid: str, text: str, epoch: float, *, is_group: bool):
    if is_group:
        chat = item.get('chatid') or ''
        safe_text = text
        try:
            safe_text = group_replies.public_body(text, {'chatid': chat, 'members': []}, allow_web_links=False)
        except ValueError:
            safe_text = '【看版本】结果包含受限字段，请改在私聊发送「【看版本】」查看。'
        c.execute('INSERT OR IGNORE INTO request_routes VALUES(?,?,?)', (cid, 'version_board', 'group'))
        c.execute(
            "INSERT OR IGNORE INTO chat_receipts(case_id,phase,state,due,body) VALUES(?,?,'ready',?,?)",
            (cid, 'origin_received', epoch, safe_text),
        )
    else:
        agent_relay._queue_control_receipt(c, cid, text, epoch)


def intake(c, root, item, epoch, channel):
    text = (item.get('direct') or '').strip()
    trigger = COMMAND.fullmatch(text)
    if not trigger and not RESERVED.match(text):
        return False

    is_single_owner = (
        item.get('chattype') == 'single'
        and item.get('sender') == item.get('chatid')
        and channel in ('private_bot', 'feiyu')
        and resolve(root, item.get('sender'))['is_owner']
    )
    is_group_owner = (
        item.get('chattype') == 'group'
        and channel == 'feiyu'
        and group_replies.owner_mention(root, item)
    )
    if not (is_single_owner or is_group_owner):
        # Swallow unauthorized / non-owner requests silently without hitting an LLM.
        return True

    cid = business.make_case(c, item, 'control', category='control', bot_channel=channel)
    if not trigger:
        _queue_reply(
            c, item, cid,
            '用法：发送「【看版本】」查看两工程版本（概要+实时P4），「【看版本】快查」仅读已记概要，「【看版本】详细」附完整备注。',
            epoch,
            is_group=is_group_owner,
        )
        return True

    arg = (trigger[1] or '').strip().lower()
    if arg in ('快查', 'cache', '本地', 'local'):
        action = 'cache'
    elif arg in ('详细', 'detail'):
        action = 'detail'
    else:
        action = 'live'

    c.execute(
        'INSERT OR IGNORE INTO version_board_requests(cid, action, is_group, state) VALUES (?, ?, ?, ?)',
        (cid, action, 1 if is_group_owner else 0, 'pending'),
    )
    return True


def ledger_path(root) -> Path:
    return Path(root) / 'workspace-versions.json'


def normalize_workspace(name: str) -> str:
    key = (name or '').strip().lower().rstrip('\\/')
    if key in WORKSPACE_ALIASES:
        return WORKSPACE_ALIASES[key]
    raise ValueError(f'未知工程标识: {name!r}（仅支持 dev1 / dev2）')


@contextmanager
def _ledger_lock(root: Path, timeout: float = 10.0):
    lock_file = Path(root) / 'workspace-versions.lock'
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            break
        except FileExistsError:
            try:
                if time.time() - lock_file.stat().st_mtime > 30.0:
                    lock_file.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError('等待 workspace-versions.lock 超时')
            time.sleep(0.05)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def read_ledger(root) -> dict:
    path = ledger_path(root)
    if not path.is_file():
        return {'schema_version': 1, 'updated_at': None, 'workspaces': {}}
    for delay in (0.0, 0.03, 0.08):
        if delay:
            time.sleep(delay)
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
            if isinstance(data, dict) and isinstance(data.get('workspaces'), dict):
                return data
        except (OSError, ValueError):
            continue
    return {'schema_version': 1, 'updated_at': None, 'workspaces': {}}


def _atomic_write_json(path: Path, payload: dict):
    tmp = path.with_name(f'{path.name}.{secrets.token_hex(6)}.tmp')
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        for delay in (0.0, 0.02, 0.05, 0.1, 0.2):
            if delay:
                time.sleep(delay)
            try:
                tmp.replace(path)
                return
            except OSError:
                if delay == 0.2:
                    raise
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_cl_int(val) -> int | None:
    if val is None or val == '':
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    text = str(val).strip()
    m = re.search(r'(\d{4,9})', text)
    return int(m.group(1)) if m else None


def _normalize_skipped_cls(items) -> list[str]:
    if not items:
        return []
    if isinstance(items, str):
        raw = [x.strip() for x in re.split(r'[,，;\s]+', items) if x.strip()]
    elif isinstance(items, (list, tuple)):
        raw = [str(x).strip() for x in items if str(x).strip()]
    else:
        raw = [str(items).strip()]
    out = []
    seen = set()
    for item in raw:
        clean = item.removeprefix('CL').removeprefix('cl').strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _run_p4_ztag(client: str | None, args: list[str], *, timeout: float = P4_TIMEOUT_SECONDS) -> tuple[bool, list[dict], str]:
    if not Path(P4_EXE).is_file():
        return False, [], '未找到 p4.exe'
    env = os.environ.copy()
    env.pop('P4CONFIG', None)
    env['P4PORT'] = P4_PORT
    env['P4USER'] = P4_USER
    env['P4CHARSET'] = 'utf8'
    if client:
        env['P4CLIENT'] = client
    try:
        proc = subprocess.run(
            [P4_EXE, '-ztag', '-Mj', *args],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            env=env,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
    except subprocess.TimeoutExpired:
        return False, [], f'p4 命令超时（>{int(timeout)}s）'
    except OSError as exc:
        return False, [], f'p4 启动失败: {exc}'

    rows = []
    for line in (proc.stdout or '').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue

    if proc.returncode != 0:
        err = (proc.stderr or '').strip()
        if not err and rows:
            err = str(rows[0].get('data') or rows[0].get('error') or '').strip()
        return False, rows, err[:160] or f'p4 退出码 {proc.returncode}'
    return True, rows, ''


def query_workspace_p4(ws_name: str) -> dict:
    ws = normalize_workspace(ws_name)
    meta = WORKSPACES[ws]
    client = meta['client']
    result = {
        'workspace': ws,
        'client': client,
        'ok': False,
        'have_cl': None,
        'have_desc': '',
        'opened_count': None,
        'error': '',
    }
    ok, rows, err = _run_p4_ztag(client, ['changes', '-m', '1', f'//{client}/...#have'])
    if not ok:
        result['error'] = err
        return result
    if rows:
        result['have_cl'] = _parse_cl_int(rows[0].get('change'))
        result['have_desc'] = str(rows[0].get('desc') or '').strip().splitlines()[0][:60]
    result['ok'] = True

    ok_open, open_rows, _ = _run_p4_ztag(client, ['opened'])
    if ok_open:
        result['opened_count'] = len([r for r in open_rows if r.get('depotFile')])
    return result


def query_depot_head() -> dict:
    ok, rows, err = _run_p4_ztag(None, ['changes', '-s', 'submitted', '-m', '1', f'{DEPOT_ROOT}/...'])
    if not ok or not rows:
        return {'ok': False, 'head_cl': None, 'error': err}
    return {
        'ok': True,
        'head_cl': _parse_cl_int(rows[0].get('change')),
        'head_user': str(rows[0].get('user') or ''),
        'error': '',
    }


def query_all_live_p4() -> dict:
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_head = pool.submit(query_depot_head)
        f_dev1 = pool.submit(query_workspace_p4, 'dev1')
        f_dev2 = pool.submit(query_workspace_p4, 'dev2')
        return {
            'head': f_head.result(),
            'workspaces': {
                'dev1': f_dev1.result(),
                'dev2': f_dev2.result(),
            },
        }


def read_engine_watch_summary(path: Path = ENGINE_WATCH_SUMMARY) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def record_update(
    root,
    workspace: str,
    *,
    synced_cl=None,
    target_cl=None,
    sync_status: str = 'ok',
    skipped_cls=None,
    skipped_files=None,
    skipped_summary: str = '',
    build_status: str = '',
    build_summary: str = '',
    source: str = 'adhoc_agent',
    scope: str = '',
    note: str = '',
    thread_id: str = '',
    updated_at: str = '',
    auto_p4: bool = False,
) -> dict:
    root = Path(root)
    ws = normalize_workspace(workspace)
    meta = WORKSPACES[ws]

    parsed_target = _parse_cl_int(target_cl)
    parsed_synced = _parse_cl_int(synced_cl)
    if parsed_synced is None and parsed_target is not None:
        parsed_synced = parsed_target
    if parsed_synced is None and auto_p4:
        live = query_workspace_p4(ws)
        parsed_synced = live.get('have_cl')

    clean_skipped_cls = _normalize_skipped_cls(skipped_cls)
    clean_skipped_files = [str(x).strip() for x in (skipped_files or []) if str(x).strip()]
    if not skipped_summary and clean_skipped_cls:
        skipped_summary = '跳过 CL ' + ', '.join(clean_skipped_cls[:6])
        if len(clean_skipped_cls) > 6:
            skipped_summary += f' 等{len(clean_skipped_cls)}项'

    clean_sync_status = (sync_status or 'ok').strip().lower()
    if clean_sync_status not in SYNC_STATUS_LABELS:
        clean_sync_status = 'partial' if clean_skipped_cls else 'ok'

    clean_build_status = (build_status or '').strip().lower()
    clean_source = (source or 'adhoc_agent').strip()
    clean_scope = (scope or ('full' if clean_source == 'morning_0810' else 'adhoc')).strip().lower()
    ts_str = (updated_at or '').strip() or datetime.now(TZ_SHANGHAI).isoformat(timespec='seconds')
    tid = (thread_id or '').strip() or os.environ.get('T3CODE_THREAD_ID', '').strip()

    entry = {
        'workspace': ws,
        'client': meta['client'],
        'updated_at': ts_str,
        'source': clean_source,
        'scope': clean_scope,
        'target_cl': parsed_target,
        'synced_cl': parsed_synced,
        'sync_status': clean_sync_status,
        'skipped_cls': clean_skipped_cls,
        'skipped_files': clean_skipped_files[:20],
        'skipped_summary': (skipped_summary or '').strip(),
        'build_status': clean_build_status,
        'build_summary': (build_summary or '').strip(),
        'note': (note or '').strip(),
        'thread_id': tid,
    }

    with _ledger_lock(root):
        ledger = read_ledger(root)
        workspaces = ledger.setdefault('workspaces', {})
        ws_bucket = workspaces.setdefault(ws, {'latest': None, 'latest_full': None, 'history': []})
        ws_bucket['latest'] = entry
        if clean_scope == 'full':
            ws_bucket['latest_full'] = entry
        history = list(ws_bucket.get('history') or [])
        history.insert(0, entry)
        ws_bucket['history'] = history[:MAX_HISTORY_PER_WORKSPACE]
        ledger['updated_at'] = ts_str
        _atomic_write_json(ledger_path(root), ledger)

    return entry


def _format_short_time(iso_str: str | None) -> str:
    if not iso_str:
        return '未知时间'
    try:
        dt = datetime.fromisoformat(iso_str.replace('Z', '+00:00')).astimezone(TZ_SHANGHAI)
        return dt.strftime('%m-%d %H:%M')
    except ValueError:
        return str(iso_str)[:16]


def _format_record_line(rec: dict, *, detail: bool = False) -> list[str]:
    lines = []
    when = _format_short_time(rec.get('updated_at'))
    src = SOURCE_LABELS.get(rec.get('source', ''), rec.get('source') or '更新')
    scope_tag = '·局部' if rec.get('scope') not in ('full', '') else ''
    sync_label = SYNC_STATUS_LABELS.get(rec.get('sync_status', ''), rec.get('sync_status') or '')
    cl_val = rec.get('synced_cl') or rec.get('target_cl')
    cl_txt = f'CL {cl_val}' if cl_val else 'CL 未填'

    parts = [f'{when} {src}{scope_tag}至 {cl_txt}（{sync_label}）']
    if rec.get('skipped_summary'):
        parts.append(rec['skipped_summary'])
    elif rec.get('skipped_cls'):
        parts.append('跳过 ' + ', '.join(rec['skipped_cls'][:4]))

    build_txt = (rec.get('build_summary') or '').strip()
    if not build_txt and rec.get('build_status'):
        build_txt = BUILD_STATUS_LABELS.get(rec['build_status'], rec['build_status'])
    if build_txt:
        parts.append(f'编译：{build_txt}')
    lines.append('- 最近记录：' + '｜'.join(parts))

    if detail:
        if rec.get('note'):
            lines.append(f'  · 备注：{rec["note"]}')
        if rec.get('skipped_files'):
            shown = ', '.join(rec['skipped_files'][:3])
            more = f' 等{len(rec["skipped_files"])}个' if len(rec['skipped_files']) > 3 else ''
            lines.append(f'  · 跳过文件：{shown}{more}')
    return lines


def format_report(
    root,
    ledger: dict,
    live_p4: dict | None,
    watch_summary: dict | None,
    *,
    mode: str = 'live',
    is_group: bool = False,
    now_epoch: float | None = None,
) -> str:
    now_ts = time.time() if now_epoch is None else now_epoch
    now_str = datetime.fromtimestamp(now_ts, tz=TZ_SHANGHAI).strftime('%Y-%m-%d %H:%M')
    detail = (mode == 'detail')
    cache_only = (mode == 'cache')

    head_info = (live_p4 or {}).get('head') or {}
    head_cl = head_info.get('head_cl')
    header = f'【看版本】{now_str}'
    if head_cl:
        header += f' · 仓库 HEAD: CL {head_cl}'
    elif not cache_only and head_info.get('error'):
        header += f' · HEAD 查询失败（{head_info["error"]}）'
    lines = [header, '']

    ws_ledger = (ledger or {}).get('workspaces') or {}
    live_map = (live_p4 or {}).get('workspaces') or {}

    for ws in ('dev1', 'dev2'):
        meta = WORKSPACES[ws]
        bucket = ws_ledger.get(ws) or {}
        latest = bucket.get('latest')
        latest_full = bucket.get('latest_full')
        live = live_map.get(ws) or {}

        lines.append(f'■ {meta["label"]}（{meta["client"]}）')

        if not cache_only:
            if live.get('ok') and live.get('have_cl'):
                have_cl = live['have_cl']
                gap_txt = ''
                if head_cl:
                    gap = head_cl - have_cl
                    gap_txt = '（已对齐 HEAD）' if gap <= 0 else f'（落后 HEAD {gap} 个 CL）'
                open_txt = f'｜opened {live["opened_count"]}' if live.get('opened_count') is not None else ''
                lines.append(f'- 实时 P4：#have 最高 CL {have_cl}{gap_txt}{open_txt}')
            else:
                err = live.get('error') or '未查询'
                lines.append(f'- 实时 P4：查询失败（{err}）')

        if latest:
            lines.extend(_format_record_line(latest, detail=detail))
            if latest_full and latest_full is not latest and latest_full.get('updated_at') != latest.get('updated_at'):
                full_cl = latest_full.get('synced_cl') or latest_full.get('target_cl')
                lines.append(f'  · 上次全库基线：{_format_short_time(latest_full.get("updated_at"))} CL {full_cl}')
            base_cl = (latest_full or latest).get('synced_cl') or (latest_full or latest).get('target_cl')
            live_cl = live.get('have_cl') if not cache_only else None
            if live_cl and base_cl and live_cl > base_cl:
                lines.append(f'  · 注：实时 #have 高于上次登记基线（{base_cl} → {live_cl}），期间可能有局部拉取/提交')
        else:
            lines.append('- 最近记录：尚未在肥鱼桥登记更新概要')

        if detail and bucket.get('history') and len(bucket['history']) > 1:
            hist_items = [
                f'{_format_short_time(h.get("updated_at"))} CL {h.get("synced_cl") or h.get("target_cl") or "?"}'
                for h in bucket['history'][1:3]
            ]
            lines.append('  · 更早记录：' + '；'.join(hist_items))

        lines.append('')

    if watch_summary and isinstance(watch_summary.get('workspaces'), dict):
        snap_cl = watch_summary.get('snapshot_head_cl')
        w_parts = []
        for ws in ('dev1', 'dev2'):
            winfo = watch_summary['workspaces'].get(ws) or {}
            cnt = winfo.get('pending_cl_count')
            band = winfo.get('compile_band')
            if cnt:
                w_parts.append(f'{ws} 待评估 {cnt} 笔（{band}）')
        if w_parts:
            snap_txt = f'（至 CL {snap_cl}）' if snap_cl else ''
            lines.append(f'■ 大编译台账{snap_txt}：' + '；'.join(w_parts))

    if is_group:
        lines.append('—— 0 Agent 本地直查')
    elif cache_only:
        lines.append('—— 0 Agent 本地快查（仅读肥鱼桥概要）| 发「【看版本】」实时核对 P4')
    else:
        lines.append('—— 0 Agent 本地直查 | 发「【看版本】快查」仅读概要，「【看版本】详细」看备注')
    report = '\n'.join(lines).strip()
    if is_group:
        report = re.sub(r'[A-Za-z]:[\\/][^\s|｜，,。；;）)\]]*', '[本地路径已省略]', report)
    return report


def build_report(root, *, mode: str = 'live', is_group: bool = False) -> str:
    ledger = read_ledger(root)
    live_p4 = None if mode == 'cache' else query_all_live_p4()
    watch_summary = read_engine_watch_summary()
    return format_report(root, ledger, live_p4, watch_summary, mode=mode, is_group=is_group)


def _finish(c, cid: str, result: str, *, is_group: bool = False):
    c.execute(
        "UPDATE version_board_requests SET state='done', result=? WHERE cid=?",
        (result, cid),
    )
    if is_group:
        case = c.execute('SELECT chat FROM cases WHERE id=?', (cid,)).fetchone()
        chat = case['chat'] if case else ''
        safe_text = result
        try:
            safe_text = group_replies.public_body(result, {'chatid': chat, 'members': []}, allow_web_links=False)
        except ValueError:
            safe_text = '【看版本】结果包含受限字段，请改在私聊发送「【看版本】」查看。'
        c.execute('INSERT OR IGNORE INTO request_routes VALUES(?,?,?)', (cid, 'version_board', 'group'))
        c.execute(
            "INSERT OR IGNORE INTO chat_receipts(case_id,phase,state,due,body) VALUES(?,?,'ready',?,?)",
            (cid, 'origin_received', time.time(), safe_text),
        )
    else:
        agent_relay._queue_control_receipt(c, cid, result, time.time())


def process_pending(root) -> bool:
    with business.db(root) as c:
        if not c.execute(
            "SELECT 1 FROM version_board_requests WHERE state='pending' OR (state='working' AND started<?) LIMIT 1",
            (time.time() - STALE_WORKING_SECONDS,),
        ).fetchone():
            return False
    with business.db(root, True) as c:
        for old in c.execute(
            "SELECT * FROM version_board_requests WHERE state='working' AND started<?",
            (time.time() - STALE_WORKING_SECONDS,),
        ).fetchall():
            _finish(
                c, old['cid'],
                '上次【看版本】执行超时中断，请重新发送「【看版本】」。',
                is_group=bool(old['is_group']),
            )
        req = c.execute(
            "SELECT * FROM version_board_requests WHERE state='pending' ORDER BY rowid LIMIT 1"
        ).fetchone()
        if not req:
            return False
        case = c.execute('SELECT * FROM cases WHERE id=?', (req['cid'],)).fetchone()
        is_group = bool(req['is_group'])
        authorized = False
        if business.enabled(root) and case:
            if is_group:
                orig = group_replies.original(c, req['cid'], case['chat'])
                authorized = group_replies.owner_mention(root, orig)
            else:
                authorized = (case['chat'] == case['sender'] and resolve(root, case['sender'])['is_owner'])
        if not authorized:
            _finish(c, req['cid'], '主人身份绑定已变更。', is_group=is_group)
            return True
        c.execute(
            "UPDATE version_board_requests SET state='working', started=? WHERE cid=?",
            (time.time(), req['cid']),
        )
    try:
        result = build_report(root, mode=req['action'], is_group=bool(req['is_group']))
    except Exception as exc:
        result = f'【看版本】执行异常：{str(exc)[:180] or type(exc).__name__}'
    with business.db(root, True) as c:
        _finish(c, req['cid'], result, is_group=bool(req['is_group']))
    return True


def serve(stop, root):
    while not stop.is_set():
        try:
            if process_pending(root):
                chat_feedback.changed.set()
                continue
        except Exception:
            logging.exception('Version board worker failed')
        stop.wait(1.0)


def main(argv=None):
    import argparse
    import sys

    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    parser = argparse.ArgumentParser(description='Zero-LLM workspace P4 version dashboard & summary ledger')
    parser.add_argument('--root', default=str(Path(__file__).resolve().parent))
    sub = parser.add_subparsers(dest='cmd')

    p_show = sub.add_parser('show', help='Print version report')
    p_show.add_argument('--mode', choices=['live', 'cache', 'detail'], default='live')
    p_show.add_argument('--group', action='store_true')

    p_rec = sub.add_parser('record', help='Record a workspace P4 update summary')
    p_rec.add_argument('-w', '--workspace', required=True, help='dev1 or dev2')
    p_rec.add_argument('--synced-cl', default=None, help='Actual synced CL')
    p_rec.add_argument('--target-cl', default=None, help='Frozen target CL')
    p_rec.add_argument('--sync-status', default='ok', choices=sorted(SYNC_STATUS_LABELS))
    p_rec.add_argument('--skipped-cls', default='', help='Comma-separated skipped CLs')
    p_rec.add_argument('--skipped-file', action='append', default=[], help='Skipped depot path (repeatable)')
    p_rec.add_argument('--skipped-summary', default='')
    p_rec.add_argument('--build-status', default='', choices=['', *sorted(BUILD_STATUS_LABELS)])
    p_rec.add_argument('--build-summary', default='')
    p_rec.add_argument('--source', default='adhoc_agent', help='morning_0810 | manual | adhoc_agent')
    p_rec.add_argument('--scope', default='', help='full | adhoc | partial_path')
    p_rec.add_argument('--note', default='')
    p_rec.add_argument('--thread-id', default='')
    p_rec.add_argument('--updated-at', default='')
    p_rec.add_argument('--auto-p4', action='store_true', help='Query #have CL if synced-cl omitted')

    args = parser.parse_args(argv)
    root = Path(args.root).resolve()

    if args.cmd == 'record':
        entry = record_update(
            root,
            args.workspace,
            synced_cl=args.synced_cl,
            target_cl=args.target_cl,
            sync_status=args.sync_status,
            skipped_cls=args.skipped_cls,
            skipped_files=args.skipped_file,
            skipped_summary=args.skipped_summary,
            build_status=args.build_status,
            build_summary=args.build_summary,
            source=args.source,
            scope=args.scope,
            note=args.note,
            thread_id=args.thread_id,
            updated_at=args.updated_at,
            auto_p4=args.auto_p4,
        )
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    mode = getattr(args, 'mode', 'live')
    is_group = getattr(args, 'group', False)
    print(build_report(root, mode=mode, is_group=is_group))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
