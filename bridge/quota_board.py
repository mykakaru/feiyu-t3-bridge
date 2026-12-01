"""Zero-LLM owner-private quota dashboard (Gemini web usage + Codex cache + relay status)."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.request

import agent_relay
import business_queue as business
import chat_feedback
import t3_client
from identity import resolve

GEMINI_USAGE_URL = 'https://gemini.google.com/usage'
COMMAND = re.compile(r'^【看额度】(?:\s*(刷新|refresh|强制|force|登录|login|全部|all))?[。！!\s]*$', re.I)
RESERVED = re.compile(r'^(?:[@＠]大肥鱼[\s\u2005\u200b]*)?【看额度】', re.I)
CACHE_TTL_SECONDS = 30.0
BROWSER_TIMEOUT_SECONDS = 22.0
STALE_WORKING_SECONDS = 120.0

_BROWSER_LOCK = threading.Lock()

_BROWSER_CANDIDATES = (
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
)


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS quota_board_requests(
        cid TEXT PRIMARY KEY REFERENCES cases(id),
        action TEXT NOT NULL DEFAULT 'show',
        state TEXT NOT NULL DEFAULT 'pending',
        started REAL,
        result TEXT
    )""")
    c.execute('CREATE INDEX IF NOT EXISTS quota_requests_due ON quota_board_requests(state, started)')


def intake(c, root, item, epoch, channel):
    text = (item.get('direct') or '').strip()
    trigger = COMMAND.fullmatch(text)
    if not trigger and not RESERVED.match(text):
        return False
    # Strictly owner-only private DM; swallow group/non-owner mentions silently without hitting Agent.
    if (item.get('chattype') != 'single'
            or item['sender'] != item['chatid']
            or channel not in ('private_bot', 'feiyu')
            or not resolve(root, item['sender'])['is_owner']):
        return True
    cid = business.make_case(c, item, 'control', category='control', bot_channel=channel)
    if not trigger:
        agent_relay._queue_control_receipt(
            c, cid,
            '用法：发送「【看额度】」查看当前额度，「【看额度】刷新」强制刷新 Gemini 网页端，「【看额度】登录」打开独立登录窗口。',
            epoch,
        )
        return True
    arg = (trigger[1] or '').strip().lower()
    if arg in ('刷新', 'refresh', '强制', 'force'):
        action = 'refresh'
    elif arg in ('登录', 'login'):
        action = 'login'
    else:
        action = 'show'
    c.execute(
        'INSERT OR IGNORE INTO quota_board_requests(cid, action, state) VALUES (?, ?, ?)',
        (cid, action, 'pending'),
    )
    return True


def profile_dir(root) -> Path:
    return Path(root) / 'quota-browser-profile'


def cache_path(root) -> Path:
    return Path(root) / 'gemini-web-quota-cache.json'


def find_browser_exe(root=None) -> str | None:
    cfg = t3_client.load_config(root) if root else {}
    configured = (cfg.get('quota_browser_exe') or '').strip()
    if configured and Path(configured).is_file():
        return configured
    for candidate in _BROWSER_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    for name in ('msedge', 'chrome', 'chromium'):
        found = shutil.which(name)
        if found:
            return found
    return None


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()


def _format_duration_zh(seconds: float) -> str:
    sec = int(max(0, seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f'{days}天{hours}小时' if hours else f'{days}天'
    if hours > 0:
        return f'{hours}小时{mins}分' if mins else f'{hours}小时'
    return f'{max(1, mins)}分钟' if sec > 0 else '即将重置'


def _format_reset_local(iso_str: str | None, now_epoch: float | None = None) -> str:
    dt = _parse_iso_dt(iso_str)
    if dt is None:
        return ''
    now_ts = time.time() if now_epoch is None else now_epoch
    now_local = datetime.fromtimestamp(now_ts).astimezone()
    stamp = dt.strftime('%H:%M') if dt.date() == now_local.date() else dt.strftime('%m-%d %H:%M')
    diff = dt.timestamp() - now_ts
    if diff > 60:
        return f'{stamp}（{_format_duration_zh(diff)}）'
    return stamp


def _format_pct(val: float) -> str:
    rounded = round(float(val), 1)
    return str(int(rounded)) if rounded == int(rounded) else f'{rounded:.1f}'


def parse_gemini_usage_text(text: str, url: str = '') -> dict:
    """Parse Gemini web usage page innerText (zh-CN and en)."""
    raw = text or ''
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    low_url = (url or '').lower()

    plan = ''
    for idx, ln in enumerate(lines):
        if re.search(r'(?:用量限额|Usage\s+limits?)', ln, re.I):
            for nxt in lines[idx:idx + 5]:
                m_plan = re.search(r'\b(ULTRA|PRO|PLUS|FREE)\b', nxt, re.I)
                if m_plan:
                    plan = m_plan.group(1).upper()
                    break
            break
    if not plan:
        for ln in lines[:25]:
            if re.fullmatch(r'(?:ULTRA|PRO|PLUS|FREE)', ln, re.I):
                plan = ln.upper()
                break

    def extract_section(start_re: str, stop_re: str | None) -> dict | None:
        start_idx = None
        for i, ln in enumerate(lines):
            if re.search(start_re, ln, re.I):
                start_idx = i
                break
        if start_idx is None:
            return None
        block = []
        for ln in lines[start_idx + 1:start_idx + 10]:
            if stop_re and re.search(stop_re, ln, re.I):
                break
            block.append(ln)
        joined = '\n'.join([lines[start_idx]] + block)
        used = None
        m_used = (
            re.search(r'(?:已使用|已用)\s*(\d+(?:\.\d+)?)\s*%', joined, re.I)
            or re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:used|已用|已使用)', joined, re.I)
        )
        if m_used:
            used = float(m_used.group(1))
        else:
            m_left = (
                re.search(r'(?:剩余|剩)\s*(\d+(?:\.\d+)?)\s*%', joined, re.I)
                or re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:left|remaining)', joined, re.I)
            )
            if m_left:
                used = max(0.0, 100.0 - float(m_left.group(1)))
        resets = ''
        m_reset = re.search(
            r'(?:重置时间|重置于|Resets?(?:\s+(?:at|on|in))?)\s*[：:]?\s*([^\n]+)',
            joined,
            re.I,
        )
        if m_reset:
            resets = m_reset.group(1).strip()
        if used is None and not resets:
            return None
        return {'used_percent': used, 'resets_text': resets}

    current = extract_section(
        r'^(?:当前用量|Current\s+usage|5[\s-]*hour)',
        r'^(?:每周限额|Weekly\s+limit|Weekly\s+usage)',
    )
    weekly = extract_section(
        r'^(?:每周限额|Weekly\s+limit|Weekly\s+usage)',
        None,
    )

    if current or weekly:
        return {
            'status': 'ok',
            'plan': plan,
            'current': current,
            'weekly': weekly,
            'url': url,
        }

    if ('accounts.google.com' in low_url
            or 'signin' in low_url
            or any(re.fullmatch(r'(?:登录|Sign\s+in|Log\s+in)', ln, re.I) for ln in lines[:20])
            or (raw and not re.search(r'用量限额|Usage\s+limits?', raw, re.I)
                and re.search(r'Sign\s+in|登录|Get\s+started|开始使用', raw, re.I))):
        return {'status': 'needs_login', 'url': url}

    return {'status': 'loading', 'url': url, 'sample': ' / '.join(lines[:4])[:120]}


def _cdp_ws_session(ws_url: str, timeout: float = 10.0):
    m = re.match(r'^ws://([^:/]+):(\d+)(/.*)$', ws_url)
    if not m:
        raise RuntimeError('invalid_cdp_ws_url')
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    key = base64.b64encode(os.urandom(16)).decode('ascii')
    req = (
        f'GET {path} HTTP/1.1\r\n'
        f'Host: {host}:{port}\r\n'
        f'Upgrade: websocket\r\n'
        f'Connection: Upgrade\r\n'
        f'Sec-WebSocket-Key: {key}\r\n'
        f'Sec-WebSocket-Version: 13\r\n\r\n'
    )
    sock.sendall(req.encode('ascii'))
    buf = b''
    while b'\r\n\r\n' not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            sock.close()
            raise RuntimeError('cdp_ws_handshake_eof')
        buf += chunk
    hdr, rest = buf.split(b'\r\n\r\n', 1)
    if b' 101 ' not in hdr.split(b'\r\n', 1)[0]:
        sock.close()
        raise RuntimeError('cdp_ws_handshake_failed')
    state = {'rest': rest, 'mid': 0}

    def send_frame(data: bytes, opcode: int = 1):
        mask = os.urandom(4)
        out = bytearray([0x80 | (opcode & 0x0F)])
        n = len(data)
        if n < 126:
            out.append(0x80 | n)
        elif n < 65536:
            out.append(0x80 | 126)
            out.extend(struct.pack('!H', n))
        else:
            out.append(0x80 | 127)
            out.extend(struct.pack('!Q', n))
        out.extend(mask)
        out.extend(bytes(b ^ mask[i & 3] for i, b in enumerate(data)))
        sock.sendall(out)

    def recv_exact(n: int) -> bytes:
        while len(state['rest']) < n:
            chunk = sock.recv(65536)
            if not chunk:
                raise EOFError('cdp_ws_closed')
            state['rest'] += chunk
        out = state['rest'][:n]
        state['rest'] = state['rest'][n:]
        return out

    def recv_json() -> dict:
        chunks = []
        while True:
            b1, b2 = recv_exact(2)
            fin, op = bool(b1 & 0x80), b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack('!H', recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack('!Q', recv_exact(8))[0]
            mask = recv_exact(4) if (b2 & 0x80) else None
            payload = recv_exact(ln)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if op == 9:
                send_frame(payload, opcode=10)
                continue
            if op == 10:
                continue
            if op == 8:
                raise EOFError('cdp_ws_server_close')
            chunks.append(payload)
            if fin:
                return json.loads(b''.join(chunks).decode('utf-8', errors='replace'))

    def call(method: str, params: dict | None = None) -> dict:
        state['mid'] += 1
        mid = state['mid']
        send_frame(json.dumps({'id': mid, 'method': method, 'params': params or {}}).encode('utf-8'))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = recv_json()
            if msg.get('id') == mid:
                return msg
        raise TimeoutError(f'cdp_timeout:{method}')

    return sock, call


def fetch_gemini_web_quota(root, *, force: bool = False, timeout: float = BROWSER_TIMEOUT_SECONDS) -> dict:
    """Fetch Gemini web usage page via headless Edge/Chrome using an isolated persistent profile."""
    cpath = cache_path(root)
    now = time.time()
    if not force and cpath.is_file():
        try:
            cached = json.loads(cpath.read_text(encoding='utf-8'))
            if (isinstance(cached, dict)
                    and cached.get('status') == 'ok'
                    and now - float(cached.get('checked_at') or 0) <= CACHE_TTL_SECONDS):
                return {**cached, 'from_cache': True}
        except (OSError, ValueError):
            pass

    exe = find_browser_exe(root)
    if not exe:
        return {'status': 'error', 'error': '未找到本机 Edge/Chrome 浏览器'}

    prof = profile_dir(root)
    prof.mkdir(parents=True, exist_ok=True)

    with _BROWSER_LOCK:
        # Re-check cache after acquiring lock in case a concurrent caller just refreshed.
        if not force and cpath.is_file():
            try:
                cached = json.loads(cpath.read_text(encoding='utf-8'))
                if (isinstance(cached, dict)
                        and cached.get('status') == 'ok'
                        and time.time() - float(cached.get('checked_at') or 0) <= CACHE_TTL_SECONDS):
                    return {**cached, 'from_cache': True}
            except (OSError, ValueError):
                pass

        port_file = prof / 'DevToolsActivePort'
        try:
            if port_file.exists():
                port_file.unlink()
        except OSError:
            pass

        creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
        proc = subprocess.Popen(
            [
                exe,
                '--headless=new',
                '--disable-gpu',
                '--no-first-run',
                '--no-default-browser-check',
                '--disable-extensions',
                '--lang=zh-CN',
                f'--user-data-dir={prof}',
                '--remote-debugging-port=0',
                'about:blank',
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        sock = None
        try:
            deadline = time.monotonic() + min(12.0, timeout)
            port = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return {
                        'status': 'profile_busy',
                        'error': '独立登录浏览器窗口仍开着，请先关闭它再发【看额度】',
                    }
                if port_file.is_file():
                    try:
                        lines = port_file.read_text(encoding='utf-8', errors='replace').splitlines()
                        if lines and lines[0].strip().isdigit():
                            port = int(lines[0].strip())
                            break
                    except OSError:
                        pass
                time.sleep(0.1)
            if not port:
                return {'status': 'error', 'error': '无头浏览器未能启动 DevTools 端口'}

            with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list', timeout=5) as resp:
                targets = json.loads(resp.read().decode('utf-8', errors='replace'))
            page = next((t for t in targets if t.get('type') == 'page' and t.get('webSocketDebuggerUrl')), None)
            if not page:
                return {'status': 'error', 'error': '未找到无头浏览器页面会话'}

            sock, cdp = _cdp_ws_session(page['webSocketDebuggerUrl'], timeout=10.0)
            cdp('Page.enable')
            cdp('Page.navigate', {'url': GEMINI_USAGE_URL})

            eval_expr = (
                'JSON.stringify({url: location.href, title: document.title, '
                'ready: document.readyState, text: (document.body ? document.body.innerText : "")})'
            )
            poll_deadline = time.monotonic() + max(8.0, timeout - 6.0)
            started_poll = time.monotonic()
            last_parsed = {'status': 'loading', 'url': GEMINI_USAGE_URL}
            while time.monotonic() < poll_deadline:
                time.sleep(0.45)
                res = cdp('Runtime.evaluate', {'expression': eval_expr, 'returnByValue': True})
                val = ((res.get('result') or {}).get('result') or {}).get('value')
                if not isinstance(val, str):
                    continue
                try:
                    snap = json.loads(val)
                except ValueError:
                    continue
                parsed = parse_gemini_usage_text(snap.get('text') or '', snap.get('url') or '')
                last_parsed = parsed
                if parsed['status'] == 'ok':
                    result = {**parsed, 'checked_at': time.time(), 'from_cache': False}
                    try:
                        cpath.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
                    except OSError:
                        pass
                    return result
                if parsed['status'] == 'needs_login' and (
                    'accounts.google.com' in (snap.get('url') or '').lower()
                    or time.monotonic() - started_poll >= 4.0
                ):
                    return {'status': 'needs_login', 'url': snap.get('url') or GEMINI_USAGE_URL}

            if last_parsed.get('status') == 'needs_login':
                return {'status': 'needs_login', 'url': last_parsed.get('url') or GEMINI_USAGE_URL}
            return {
                'status': 'timeout',
                'error': '页面加载超时，可能尚未登录或网络较慢',
                'sample': last_parsed.get('sample') or '',
            }
        except Exception as exc:
            return {'status': 'error', 'error': str(exc)[:180] or type(exc).__name__}
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
            t3_client._kill_process_tree(proc)


def launch_login_browser(root) -> tuple[bool, str]:
    """Open a visible Edge/Chrome window on the isolated quota profile for one-time Google sign-in."""
    exe = find_browser_exe(root)
    if not exe:
        return False, '未找到本机 Edge/Chrome 浏览器，无法打开登录窗口。'
    prof = profile_dir(root)
    prof.mkdir(parents=True, exist_ok=True)
    flags = 0
    if os.name == 'nt':
        flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    try:
        subprocess.Popen(
            [
                exe,
                '--no-first-run',
                '--no-default-browser-check',
                '--lang=zh-CN',
                f'--user-data-dir={prof}',
                GEMINI_USAGE_URL,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError as exc:
        return False, f'打开独立登录窗口失败：{exc}'
    return True, (
        '已在电脑桌面打开独立浏览器窗口（直达 gemini.google.com/usage）。\n'
        '请在该窗口完成 Google 登录直到看到「用量限额」页面，然后关闭该窗口，再发送「【看额度】」即可 0 Agent 自动查看。'
    )


def read_codex_cache(root, now_epoch: float | None = None) -> dict:
    path = t3_client.t3_home(root) / 'caches' / 'codex.json'
    if not path.is_file():
        return {'status': 'missing'}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'status': 'error'}
    if not isinstance(data, dict):
        return {'status': 'error'}
    auth = data.get('auth') or {}
    label = (auth.get('label') or '').replace(' Subscription', '').strip()
    ul = data.get('usageLimits') or {}
    windows = []
    for w in ul.get('windows') or []:
        if not isinstance(w, dict):
            continue
        used = w.get('usedPercent')
        if used is None:
            continue
        windows.append({
            'label': w.get('label') or w.get('kind') or w.get('id') or 'Window',
            'used_percent': float(used),
            'resets_at': w.get('resetsAt'),
        })
    credits = ul.get('resetCredits') if isinstance(ul.get('resetCredits'), dict) else None
    unavailable = ul.get('unavailable') if isinstance(ul.get('unavailable'), dict) else None
    return {
        'status': 'ok' if windows or credits else ('unavailable' if unavailable else 'empty'),
        'plan': label,
        'checked_at': ul.get('checkedAt') or data.get('checkedAt'),
        'windows': windows,
        'reset_credits': credits,
        'unavailable': unavailable,
    }


def read_relay_cooldowns(root, now_epoch: float | None = None) -> list[dict]:
    path = Path(root) / 'quota-relay-status.json'
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    cooldowns = data.get('cooldowns') if isinstance(data, dict) else None
    if not isinstance(cooldowns, dict):
        return []
    now_ts = time.time() if now_epoch is None else now_epoch
    active = []
    for pool, entry in sorted(cooldowns.items()):
        until = entry.get('until') if isinstance(entry, dict) else entry
        try:
            until_ts = float(until)
        except (TypeError, ValueError):
            continue
        if until_ts > now_ts:
            active.append({'pool': pool, 'until': until_ts})
    return active


def format_report(root, gemini: dict, codex: dict, cooldowns: list[dict], *, now_epoch: float | None = None) -> str:
    now_ts = time.time() if now_epoch is None else now_epoch
    now_str = datetime.fromtimestamp(now_ts).astimezone().strftime('%Y-%m-%d %H:%M')
    lines = [f'【看额度】{now_str}', '']

    # 1. Gemini (Web Usage)
    g_status = gemini.get('status')
    if g_status == 'ok':
        plan = gemini.get('plan') or '网页端'
        suffix = '（30s内缓存）' if gemini.get('from_cache') else ''
        lines.append(f'■ Gemini（网页端 · {plan}）{suffix}')
        cur = gemini.get('current')
        if cur:
            used = cur.get('used_percent')
            pct_part = f'已用 {_format_pct(used)}%（剩 {_format_pct(max(0.0, 100.0 - used))}%）' if used is not None else '已读取'
            rst = f' · 重置 {cur["resets_text"]}' if cur.get('resets_text') else ''
            lines.append(f'- 当前用量：{pct_part}{rst}')
        wk = gemini.get('weekly')
        if wk:
            used = wk.get('used_percent')
            pct_part = f'已用 {_format_pct(used)}%（剩 {_format_pct(max(0.0, 100.0 - used))}%）' if used is not None else '已读取'
            rst = f' · 重置 {wk["resets_text"]}' if wk.get('resets_text') else ''
            lines.append(f'- 每周限额：{pct_part}{rst}')
    elif g_status == 'needs_login':
        lines.append('■ Gemini（网页端）')
        lines.append('- 独立查询浏览器尚未登录 Google，请发「【看额度】登录」在桌面登录一次后关闭窗口。')
    elif g_status == 'profile_busy':
        lines.append('■ Gemini（网页端）')
        lines.append(f'- {gemini.get("error") or "独立登录窗口仍开着，请关闭后重试。"}')
    else:
        lines.append('■ Gemini（网页端）')
        detail = gemini.get('error') or '暂未读到额度'
        lines.append(f'- 读取失败：{detail}（可发「【看额度】刷新」重试，或发「【看额度】登录」检查登录态）')

    lines.append('')

    # 2. Codex (T3 local cache)
    c_plan = f'（{codex["plan"]}）' if codex.get('plan') else ''
    lines.append(f'■ Codex{c_plan}')
    if codex.get('status') == 'ok':
        for w in codex.get('windows') or []:
            used = w['used_percent']
            left = max(0.0, 100.0 - used)
            rst = _format_reset_local(w.get('resets_at'), now_ts)
            rst_part = f' · 重置 {rst}' if rst else ''
            lines.append(f'- {w["label"]}：已用 {_format_pct(used)}%（剩 {_format_pct(left)}%）{rst_part}')
        credits = codex.get('reset_credits')
        if credits is not None:
            cnt = credits.get('availableCount', 0)
            exp = _format_reset_local(credits.get('nextExpiresAt'), now_ts)
            exp_part = f' · 下张过期 {exp}' if exp and cnt else ''
            lines.append(f'- 重置卡：可用 {cnt} 张{exp_part}')
        checked_dt = _parse_iso_dt(codex.get('checked_at'))
        if checked_dt:
            lines.append(f'- 缓存时间：{checked_dt.strftime("%H:%M")}')
    elif codex.get('status') == 'missing':
        lines.append('- 未找到 T3 的 codex.json 缓存')
    else:
        msg = (codex.get('unavailable') or {}).get('message') or '暂无可用额度数据'
        lines.append(f'- {msg}')

    # 3. Quota relay cooldowns
    lines.append('')
    if cooldowns:
        parts = []
        for cd in cooldowns:
            dt = datetime.fromtimestamp(cd['until']).astimezone()
            parts.append(f'{cd["pool"]} 冷却至 {dt.strftime("%H:%M")}（{_format_duration_zh(cd["until"] - now_ts)}）')
        lines.append('■ 配额接力：' + '；'.join(parts))
    else:
        lines.append('■ 配额接力：当前无冷却池')

    lines.append('—— 0 Agent 本地直查 | 发「【看额度】刷新」强刷，「【看额度】登录」重登 Google')
    return '\n'.join(lines)


def build_report(root, *, force: bool = False) -> str:
    gemini = fetch_gemini_web_quota(root, force=force)
    codex = read_codex_cache(root)
    cooldowns = read_relay_cooldowns(root)
    return format_report(root, gemini, codex, cooldowns)


def _finish(c, cid: str, result: str):
    c.execute(
        "UPDATE quota_board_requests SET state='done', result=? WHERE cid=?",
        (result, cid),
    )
    agent_relay._queue_control_receipt(c, cid, result, time.time())


def process_pending(root) -> bool:
    with business.db(root) as c:
        if not c.execute(
            "SELECT 1 FROM quota_board_requests WHERE state='pending' OR (state='working' AND started<?) LIMIT 1",
            (time.time() - STALE_WORKING_SECONDS,),
        ).fetchone():
            return False
    with business.db(root, True) as c:
        for old in c.execute(
            "SELECT * FROM quota_board_requests WHERE state='working' AND started<?",
            (time.time() - STALE_WORKING_SECONDS,),
        ).fetchall():
            _finish(c, old['cid'], '上次【看额度】执行超时中断，请重新发送「【看额度】」。')
        req = c.execute(
            "SELECT * FROM quota_board_requests WHERE state='pending' ORDER BY rowid LIMIT 1"
        ).fetchone()
        if not req:
            return False
        case = c.execute('SELECT * FROM cases WHERE id=?', (req['cid'],)).fetchone()
        if not business.enabled(root) or case['chat'] != case['sender'] or not resolve(root, case['sender'])['is_owner']:
            _finish(c, req['cid'], '主人身份绑定已变更。')
            return True
        c.execute(
            "UPDATE quota_board_requests SET state='working', started=? WHERE cid=?",
            (time.time(), req['cid']),
        )
    try:
        action = req['action']
        if action == 'login':
            _, result = launch_login_browser(root)
        else:
            result = build_report(root, force=(action == 'refresh'))
    except Exception as exc:
        result = f'【看额度】执行异常：{str(exc)[:180] or type(exc).__name__}'
    with business.db(root, True) as c:
        _finish(c, req['cid'], result)
    return True


def serve(stop, root):
    while not stop.is_set():
        try:
            if process_pending(root):
                chat_feedback.changed.set()
                continue
        except Exception:
            logging.exception('Quota board worker failed')
        stop.wait(1.0)


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description='Zero-LLM quota dashboard CLI')
    parser.add_argument('cmd', nargs='?', default='show', choices=['show', 'refresh', 'login'])
    parser.add_argument('--root', default=str(Path(__file__).resolve().parent))
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if args.cmd == 'login':
        ok, msg = launch_login_browser(root)
        print(msg)
        return 0 if ok else 1
    print(build_report(root, force=(args.cmd == 'refresh')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
