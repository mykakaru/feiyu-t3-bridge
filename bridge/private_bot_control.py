"""Lifecycle & bidirectional WebSocket IPC client for the owner's dedicated API-mode Private Bot."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import bridge_control
from identity import CLI_OWNER

ROOT = Path(__file__).resolve().parent
CRED_FILE = 'private-bot-credentials.dpapi'
STATUS_FILE = 'private-bot-status.json'
STOP_FILE = 'private-bot.stop'
OUTBOX_DIR = 'private-bot-outbox'
RESULTS_DIR = 'private-bot-results'
SCRIPT = Path(__file__).with_name('private_bot_receiver.cjs')


def is_configured(root=ROOT):
    return (Path(root) / CRED_FILE).is_file()


def read_state(root=ROOT):
    from win_runtime import read_json_retry
    return read_json_retry(Path(root) / STATUS_FILE)


def live(state):
    return bridge_control.live(state)


def status(root=ROOT):
    root = Path(root)
    st = read_state(root)
    running = live(st)
    return {
        'configured': is_configured(root),
        'running': running,
        'authenticated': running and st.get('state') == 'authenticated',
        **st,
    }


def owner_ws_userid(root=ROOT):
    root = Path(root)
    try:
        mapped = json.loads((root / 'identity_mapping.json').read_text(encoding='utf-8-sig'))
        ids = mapped.get('owner_ws_userids') or []
        if ids and isinstance(ids[0], str) and ids[0].strip():
            return ids[0].strip()
    except (OSError, ValueError, TypeError):
        pass
    return CLI_OWNER


def _atomic_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(6) + '.tmp')
    try:
        with tmp.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _send_ipc(root, payload, timeout=25.0, *, channel="private_bot"):
    root = Path(root)
    if channel == 'feiyu':
        from win_runtime import read_json_retry
        st = read_json_retry(root / 'status.json')
        authenticated = bridge_control.live(st) and st.get('state') == 'authenticated'
        out_dir, res_dir = 'feiyu-private-outbox', 'feiyu-private-results'
    else:
        st = status(root)
        authenticated = st['authenticated']
        out_dir, res_dir = OUTBOX_DIR, RESULTS_DIR
    if not authenticated:
        return {'success': False, 'errcode': -2, 'errmsg': channel + '_not_authenticated'}
    if payload.get('kind') in ('template_card', 'stream') and st.get('card_ipc_version') != 1:
        return {'success': False, 'errcode': -6, 'errmsg': 'receiver_card_ipc_not_available'}
    req_id = 'pb_' + secrets.token_hex(10)
    payload = {**payload, 'req_id': req_id}
    outbox = root / out_dir
    results = root / res_dir
    outbox.mkdir(parents=True, exist_ok=True)
    results.mkdir(parents=True, exist_ok=True)
    _atomic_json(outbox / f'{req_id}.json', payload)
    res_path = results / f'{req_id}.json'
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if res_path.is_file():
            try:
                data = json.loads(res_path.read_text(encoding='utf-8-sig'))
                try:
                    res_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return data
            except (OSError, ValueError):
                pass
        time.sleep(0.1)
    return {'success': False, 'errcode': -3, 'errmsg': 'private_bot_send_timeout', 'req_id': req_id}


def send_markdown(root, chatid, text, *, timeout=25.0):
    if not chatid:
        chatid = owner_ws_userid(root)
    return _send_ipc(root, {'kind': 'markdown', 'chatid': str(chatid), 'text': str(text)}, timeout=timeout)


def send_template_card(root, chatid, template_card, *, timeout=25.0):
    if not chatid:
        chatid = owner_ws_userid(root)
    if not isinstance(template_card, dict) or not template_card.get('card_type'):
        return {'success': False, 'errcode': -10, 'errmsg': 'invalid_template_card'}
    return _send_ipc(
        root,
        {'kind': 'template_card', 'chatid': str(chatid), 'template_card': template_card},
        timeout=timeout,
    )


def send_stream(
    root,
    msgid,
    stream_id,
    content,
    *,
    finish=False,
    with_card=False,
    template_card=None,
    feedback=None,
    msg_item=None,
    timeout=25.0,
):
    if not msgid or not stream_id:
        return {'success': False, 'errcode': -11, 'errmsg': 'stream_msgid_or_id_missing'}
    payload = {
        'kind': 'stream',
        'msgid': str(msgid),
        'stream_id': str(stream_id),
        'content': str(content or ''),
        'finish': bool(finish),
    }
    if with_card or template_card is not None:
        payload['with_card'] = True
    if template_card is not None:
        payload['template_card'] = template_card
    if feedback is not None:
        payload['feedback'] = feedback
    if msg_item is not None:
        payload['msg_item'] = msg_item
    return _send_ipc(root, payload, timeout=timeout)


def ask_owner(root, thread_id, text, *, title='', chatid='', dry_run=False, timeout=25.0,
              attach=(), checkpoint=False, options=()):
    import agent_relay
    if attach or options or checkpoint:
        from identity import resolve
        target = owner_ws_userid(root)
        if (chatid and chatid != target) or not resolve(root, target)['is_owner']:
            return {'success': False, 'errmsg': '断点与附件仅可发往主人私聊。'}
        if not agent_relay.valid_thread_id(thread_id) or not str(text or '').strip():
            return {'success': False, 'errmsg': '需要有效的 threadId 和正文。'}
        return agent_relay.send_checkpoint(
            text, attach, options, checkpoint, dry_run,
            lambda body, choices: _ask_owner(root, thread_id, body, title=title, chatid=target, options=choices,
                                             dry_run=dry_run, timeout=timeout),
            lambda path, kind: send_file(root, target, path, media_type=kind),
        )
    return _ask_owner(root, thread_id, text, title=title, chatid=chatid, dry_run=dry_run, timeout=timeout)


def _ask_owner(root, thread_id, text, *, title='', chatid='', dry_run=False, options=(), timeout=25.0):
    """Send an Agent-initiated message to the owner via Claude with embedded threadId/session code.

    Automatically appends `—— 来自 Agent〔A-XXXX〕... threadId: <id>` and registers the outbound
    mapping in `business.sqlite3` (`agent_outbound_asks`) so owner replies route back into the
    originating T3 thread.
    """
    import agent_relay

    root = Path(root)
    target = str(chatid or '').strip() or owner_ws_userid(root)
    ok, prep = agent_relay.prepare_outbound_ask(
        root, thread_id, text, title=title, dry_run=dry_run,
    )
    if not ok:
        return prep
    if dry_run:
        return {
            'success': True,
            'dry_run': True,
            'errcode': 0,
            'errmsg': 'dry_run',
            'chatid': target,
            'session_code': prep['session_code'],
            'thread_id': prep['thread_id'],
            'title': prep['title'],
            'footer': prep['footer'],
            'text': prep['full_text'],
            'registered': False,
        }

    res = send_markdown(root, target, prep['full_text'], timeout=timeout)
    registered = False
    if res.get('success') or res.get('errcode') == -3:
        ask = agent_relay.register_ask(
            root,
            thread_id=prep['thread_id'],
            body=prep['full_text'],
            chatid=target,
            session_code=prep['session_code'],
            title=prep['title'],
            req_id=res.get('req_id'),
            ws_req_id=res.get('ws_req_id'),
            msgid=res.get('msgid'),
            bot_channel='private_bot', options=options,
        )
        registered = True
        if options and res.get('success'):
            import interactive_cards
            interactive_cards.offer_ask(root, 'private_bot', target, ask, options)
    return {
        **res,
        'chatid': target,
        'session_code': prep['session_code'],
        'thread_id': prep['thread_id'],
        'title': prep['title'],
        'footer': prep['footer'],
        'registered': registered,
    }


def send_file(root, chatid, file_path, *, media_type='file', filename=None, title=None, description=None, timeout=180.0):
    if not chatid:
        chatid = owner_ws_userid(root)
    p = Path(file_path).resolve()
    payload = {
        'kind': 'media',
        'chatid': str(chatid),
        'file_path': str(p),
        'media_type': media_type,
        'filename': filename or p.name,
    }
    if title:
        payload['title'] = str(title)
    if description:
        payload['description'] = str(description)
    return _send_ipc(root, payload, timeout=timeout)


def start(root=ROOT):
    root = Path(root).resolve()
    cred = root / CRED_FILE
    if not cred.is_file():
        return {'configured': False, 'running': False, 'error': 'private_bot_credentials_missing'}
    st = read_state(root)
    if live(st) and st.get('state') == 'authenticated':
        return {'configured': True, 'running': True, 'authenticated': True, **st}
    (root / STOP_FILE).unlink(missing_ok=True)
    launched_at = datetime.now(timezone.utc)
    from win_runtime import spawn_detached_or_delegate
    delegated_via = None
    with (root / 'private-bot-launcher.log').open('ab') as logf:
        cmd = [sys.executable, str(Path(__file__).resolve()), 'worker', '--root', str(root)]
        mode, via = spawn_detached_or_delegate(
            cmd, cwd=root, root=root, service_name='private_bot',
            stdout=subprocess.DEVNULL, stderr=logf,
        )
    if mode == 'blocked':
        return {'configured': True, 'running': False, 'authenticated': False, 'error': via, **st}
    if mode == 'delegated':
        delegated_via = via
    for _ in range(45):
        time.sleep(0.4)
        st = read_state(root)
        try:
            if datetime.fromisoformat(st['started_at'].replace('Z', '+00:00')) < launched_at:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        if live(st) and st.get('state') == 'authenticated':
            break
        if st.get('state') == 'stopped' and st.get('reason') != 'local stop request':
            break
    out = status(root)
    if delegated_via:
        out['delegated_via'] = delegated_via
    return out


def stop(root=ROOT):
    root = Path(root).resolve()
    (root / STOP_FILE).touch()
    for _ in range(25):
        if not live(read_state(root)):
            break
        time.sleep(0.3)
    st = status(root)
    st['stopped'] = not st['running']
    return st


def run_worker(root=ROOT):
    root = Path(root).resolve()
    cred = root / CRED_FILE
    config = bridge_control.protect(cred.read_bytes(), decrypt=True)
    for attempt in range(7):
        with (root / 'private-bot-worker.log').open('ab') as logf:
            child = subprocess.Popen(
                [str(bridge_control.NODE), str(SCRIPT), str(root), 'private_bot'],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=logf,
                shell=False, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            child.communicate(config)
        st = read_state(root)
        if child.returncode == 0 or st.get('error_type') == 'WSAuthFailureError' or 'replaced' in str(st.get('reason', '')).lower():
            return child.returncode
        for _ in range(min(30, 2 ** attempt)):
            if (root / STOP_FILE).exists():
                return 0
            time.sleep(1)
    return 1


def main():
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding='utf-8')
    import agent_relay

    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['start', 'status', 'stop', 'worker', 'send', 'ask', 'send-file'])
    p.add_argument('--root', default=str(ROOT))
    p.add_argument('--chatid', default='')
    p.add_argument('--text', default='')
    p.add_argument('--text-file', default='')
    p.add_argument('--stdin', action='store_true')
    p.add_argument('--thread-id', default='')
    p.add_argument('--no-thread-id', action='store_true')
    p.add_argument('--attach', action='append', default=[], metavar='PATH')
    p.add_argument('--checkpoint', action='store_true')
    p.add_argument('--option', action='append', default=[], metavar='LABEL')
    p.add_argument('--title', default='')
    p.add_argument('--dry-run', action='store_true')
    args = p.parse_args()
    root = Path(args.root)
    from win_runtime import SingleInstance
    guard = SingleInstance('PrivateBot' + args.action, root) if args.action in ('start', 'worker') else nullcontext()
    with guard as inst:
        if inst is not None and not inst.acquired:
            print(json.dumps({'already_running_or_starting': True}))
            return 0
        if args.action == 'worker':
            return run_worker(root)
        if args.action == 'start':
            res = start(root)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('authenticated') else 1
        if args.action == 'stop':
            res = stop(root)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('stopped') else 1
        if args.action == 'send-file':
            from identity import resolve
            target = owner_ws_userid(root)
            if not args.attach or (args.chatid and args.chatid != target) or not resolve(root, target)['is_owner']:
                p.error('send-file 需要 --attach PATH，且只支持主人私聊')
            res = agent_relay.send_checkpoint('', args.attach, [], False, args.dry_run,
                                              lambda *_: {'success': True},
                                              lambda path, kind: send_file(root, target, path, media_type=kind))
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('success') else 1
        if args.action == 'ask':
            text = agent_relay.read_cli_text(args)
            tid = agent_relay.resolve_thread_id(args.thread_id, allow_env=not args.no_thread_id)
            res = ask_owner(
                root,
                tid,
                text,
                title=args.title,
                chatid=args.chatid or owner_ws_userid(root),
                dry_run=args.dry_run, attach=args.attach, checkpoint=args.checkpoint, options=args.option,
            )
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('success') else 1
        if args.action == 'send':
            text = agent_relay.read_cli_text(args)
            target = args.chatid or owner_ws_userid(root)
            tid = ''
            if target == owner_ws_userid(root):
                tid = agent_relay.resolve_thread_id(args.thread_id, allow_env=not args.no_thread_id)
            if tid:
                res = ask_owner(
                    root,
                    tid,
                    text,
                    title=args.title,
                    chatid=target,
                    dry_run=args.dry_run,
                )
            else:
                res = send_markdown(root, target, text)
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res.get('success') else 1
        print(json.dumps(status(root), ensure_ascii=False))
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
