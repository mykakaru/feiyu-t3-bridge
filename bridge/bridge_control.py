"""Official SDK receiver lifecycle; credentials use an independent Windows DPAPI store."""
from pathlib import Path
import argparse
from contextlib import nullcontext
import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

import shutil
ROOT = Path(__file__).resolve().parent


def _resolve_legacy_dir():
    env_dir = os.environ.get('FEIYU_LEGACY_RECEIVER_DIR')
    if env_dir:
        return Path(env_dir)
    direct = Path.home() / 'AppData/Local/wecom-aibot-receiver'
    if (direct / 'receiver-credentials.dpapi').is_file():
        return direct
    pkgs = Path.home() / 'AppData/Local/Packages'
    if pkgs.is_dir():
        for cand in sorted(pkgs.glob('OpenAI.Codex_*')):
            alt = cand / 'LocalCache/Local/wecom-aibot-receiver'
            if (alt / 'receiver-credentials.dpapi').is_file():
                return alt
    return direct


def _resolve_node_exe():
    env_node = os.environ.get('FEIYU_NODE_EXE')
    if env_node:
        return Path(env_node)
    codex_node = Path.home() / '.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe'
    if codex_node.is_file():
        return codex_node
    return Path(shutil.which('node') or 'node')


LEGACY = _resolve_legacy_dir()
NODE = _resolve_node_exe()
SCRIPT = Path(__file__).with_name('wecom_receiver.cjs')

class Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]

def protect(data, decrypt=False):
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    api = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    ok = api(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    if not ok: raise ctypes.WinError()
    try: return ctypes.string_at(output.pbData, output.cbData)
    finally: ctypes.windll.kernel32.LocalFree(output.pbData)

def read_state():
    from win_runtime import read_json_retry
    return read_json_retry(ROOT / 'status.json')

def live(state):
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(state['updated_at'])).total_seconds()
        if not 0 <= age < 8 or state.get('state') == 'stopped': return False
        kernel=ctypes.windll.kernel32
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        handle=kernel.OpenProcess(0x1000,False,int(state['pid']))
        if not handle:return False
        try:
            code=wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle,ctypes.byref(code))) and code.value==259
        finally:kernel.CloseHandle(handle)
    except (KeyError, ValueError): return False

def pending(limit):
    if not 1 <= limit <= 100: raise ValueError('limit must be 1..100')
    rows,errors=[],[]
    for f in (ROOT/'queue').glob('*.json'):
        try:
            row=json.loads(f.read_text(encoding='utf-8'))
            if not isinstance(row, dict) or not isinstance(row.get('received_at'),str) or not isinstance(row.get('msgid'),str):
                raise ValueError('invalid_queue_record')
            if row.get('delivery')=='pending':rows.append(row)
        except (OSError,ValueError,TypeError,AttributeError):
            errors.append({'file':f.name,'reason':'unreadable_queue_record'})
    rows.sort(key=lambda row:(row.get('received_at',''),row.get('msgid','')))
    from policy import decision
    for row in rows[:limit]:
        row['routing_policy']=decision(row,root=ROOT)
        row['owner_verified']=row['routing_policy']['sender_is_owner']
    return {'messages':rows[:limit],'pending_total':len(rows),'has_more':len(rows)>limit,'queue_errors':errors,'untrusted_external_content':True}

def send_owner_file(root, target, path, kind, *, call=None):
    import chat_feedback
    import private_files
    import wecom_cli
    from functools import partial
    from identity import CLI_OWNER

    call_fn = call or wecom_cli.cli_call
    if target != CLI_OWNER or chat_feedback.destination(call_fn) != target:
        return {'success': False, 'errmsg': 'owner_profile_mismatch'}
    upload = partial(call_fn, upload_directory=path.parent) if call_fn is wecom_cli.cli_call else call_fn
    media = private_files.api(upload, ['media', 'upload'], {'type': kind, 'file_path': str(path)})
    if media.get('errcode', 0) or not media.get('media_id') or media.get('type') != kind:
        return {**media, 'success': False, 'errmsg': media.get('errmsg') or '附件上传未确认'}
    return private_files.api(call_fn, ['message', 'aibot', 'send'],
                             {'chat_id': target, 'msg_type': kind, kind: {'media_id': media['media_id']}})


def send_owner_markdown(root, text, *, chatid='', call=None):
    """Send a markdown message to the verified owner via Feiyu (`wecom-cli`)."""
    import chat_feedback
    from identity import CLI_OWNER
    import wecom_cli

    target = str(chatid or '').strip()
    if target and target != CLI_OWNER:
        return {'success': False, 'errcode': -12, 'errmsg': 'feiyu_ask_owner_only'}
    call_fn = call or wecom_cli.cli_call
    try:
        owner_id = chat_feedback.destination(call_fn)
    except Exception as exc:
        return {'success': False, 'errcode': -13, 'errmsg': str(exc) or 'owner_profile_mismatch'}
    payload = {'chat_id': owner_id, 'msg_type': 'markdown', 'markdown': {'content': str(text)}}
    return call_fn(['message', 'aibot', 'send', '--json', json.dumps(payload, ensure_ascii=False)])


def send_owner_template_card(root, template_card, *, chatid='', timeout=15.0):
    import private_bot_control as pb
    from identity import resolve, CLI_OWNER
    target = pb.owner_ws_userid(root)
    if target == CLI_OWNER or chatid not in ('', CLI_OWNER, target) or not resolve(root, target)['is_owner']:
        return {'success': False, 'errcode': -12, 'errmsg': 'owner_binding_missing'}
    return pb._send_ipc(root, dict(kind='template_card', chatid=target, template_card=template_card),
                        timeout, channel='feiyu')


def ask_owner(root, thread_id, text, *, title='', chatid='', dry_run=False, call=None,
              attach=(), checkpoint=False, options=()):
    import agent_relay
    from identity import CLI_OWNER
    target = CLI_OWNER
    if attach or options or checkpoint:
        if chatid and chatid != target:
            return {'success': False, 'errmsg': '断点与附件仅可发往主人私聊。'}
        if not agent_relay.valid_thread_id(thread_id) or not str(text or '').strip():
            return {'success': False, 'errmsg': '需要有效的 threadId 和正文。'}
        return agent_relay.send_checkpoint(
            text, attach, options, checkpoint, dry_run,
            lambda body, choices: _ask_owner(root, thread_id, body, title=title, chatid=target, options=choices,
                                             dry_run=dry_run, call=call),
            lambda path, kind: send_owner_file(root, target, path, kind, call=call),
        )
    return _ask_owner(root, thread_id, text, title=title, chatid=chatid, dry_run=dry_run, call=call)


def _ask_owner(root, thread_id, text, *, title='', chatid='', dry_run=False, options=(), call=None):
    """Send an Agent-initiated message to the owner via Feiyu with embedded threadId/session code."""
    import agent_relay
    from identity import CLI_OWNER

    root = Path(root)
    target = str(chatid or '').strip() or CLI_OWNER
    if target != CLI_OWNER:
        return {'success': False, 'errcode': -12, 'errmsg': 'feiyu_ask_owner_only'}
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
            'bot_channel': 'feiyu',
            'session_code': prep['session_code'],
            'thread_id': prep['thread_id'],
            'title': prep['title'],
            'footer': prep['footer'],
            'text': prep['full_text'],
            'registered': False,
        }

    res = send_owner_markdown(root, prep['full_text'], chatid=target, call=call)
    registered = False
    if res.get('success'):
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
            bot_channel='feiyu', options=options,
        )
        registered = True
        if options and res.get('success'):
            import interactive_cards
            interactive_cards.offer_ask(root, 'feiyu', target, ask, options)
    return {
        **res,
        'chatid': target,
        'bot_channel': 'feiyu',
        'session_code': prep['session_code'],
        'thread_id': prep['thread_id'],
        'title': prep['title'],
        'footer': prep['footer'],
        'registered': registered,
    }


def publish_group(
    root,
    *,
    case_id='',
    draft_id='',
    thread_id='',
    followup_id='',
    chat_id='',
    text='',
    from_result=False,
    force_resend=False,
    notify_owner=True,
    dry_run=False,
    call=None,
    private_send=None,
):
    """Publish directly to a Feiyu case's bound origin group from desktop T3 and sync bridge state."""
    import group_relay

    return group_relay.publish_case_to_origin_group(
        root,
        case_id=case_id,
        thread_id=thread_id,
        draft_id=draft_id,
        followup_id=followup_id,
        chat_id=chat_id,
        text=text,
        from_result=from_result,
        force_resend=force_resend,
        notify_owner=notify_owner,
        dry_run=dry_run,
        call=call,
        private_send=private_send,
    )


def main():
    if sys.stdout is not None:sys.stdout.reconfigure(encoding='utf-8')
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['start','status','read','stop','worker','send','ask','publish-group','case-note','send-desktop-video'])
    import desktop_video_delivery
    desktop_video_delivery.options(p)
    p.add_argument('--limit',type=int,default=10)
    p.add_argument('--root',default=str(ROOT))
    p.add_argument('--chatid',default='')
    p.add_argument('--chat-id',default='')
    p.add_argument('--case-id',default='')
    p.add_argument('--draft-id',default='')
    p.add_argument('--followup-id',default='')
    p.add_argument('--text',default='')
    p.add_argument('--text-file',default='')
    p.add_argument('--stdin',action='store_true')
    p.add_argument('--from-result',action='store_true')
    p.add_argument('--force-resend',action='store_true')
    p.add_argument('--no-notify-owner',action='store_true')
    p.add_argument('--thread-id',default='')
    p.add_argument('--no-thread-id',action='store_true')
    p.add_argument('--attach', action='append', default=[], metavar='PATH')
    p.add_argument('--checkpoint', action='store_true')
    p.add_argument('--option', action='append', default=[], metavar='LABEL')
    p.add_argument('--title',default='')
    p.add_argument('--dry-run',action='store_true')
    p.add_argument('--kind', choices=('plan', 'blocker'))
    args=p.parse_args()
    if args.action == 'send-desktop-video':
        return desktop_video_delivery.run(Path(args.root).resolve(), args)
    if args.action == 'case-note':
        import agent_relay
        import chat_feedback
        root = Path(args.root)
        if not args.kind or sum(map(bool, (args.text, args.text_file, args.stdin))) != 1:
            p.error('case-note requires --kind and exactly one of --text, --text-file or --stdin')
        text = agent_relay.read_cli_text(args)
        cid = args.case_id
        with chat_feedback.db(root, True) as c:
            if not cid:
                tid = agent_relay.resolve_thread_id(args.thread_id)
                if not tid or not chat_feedback._progress_jobs_available(c, root):
                    p.error('case-note requires a case ID or an active T3 thread')
                slots = ','.join('?' for _ in chat_feedback.CASE_NOTE_TERMINAL)
                matches = c.execute(f"""SELECT msgid FROM expiry_native.t3_jobs
                    WHERE (t3_thread_id=? OR t3_triage_thread_id=?)
                    AND state NOT IN ({slots}) LIMIT 2""", (tid, tid, *chat_feedback.CASE_NOTE_TERMINAL)).fetchall()
                if len(matches) != 1:
                    p.error('thread does not identify exactly one active case')
                cid = matches[0][0]
            try:
                queued = chat_feedback.queue_case_note(c, root, cid, args.kind, text)
            except ValueError as exc:
                p.error(str(exc))
        if queued:
            chat_feedback.changed.set()
        print(json.dumps({'case_id': cid, 'queued': queued}))
        return 0
    if args.action == 'publish-group':
        import agent_relay
        root = Path(args.root)
        text = agent_relay.read_cli_text(args) if (args.text or args.text_file or args.stdin) else ''
        allow_env_tid = (not args.no_thread_id) and (not args.case_id) and (not args.draft_id)
        tid = agent_relay.resolve_thread_id(args.thread_id, allow_env=allow_env_tid)
        res = publish_group(
            root,
            case_id=args.case_id,
            draft_id=args.draft_id,
            thread_id=tid,
            followup_id=args.followup_id,
            chat_id=args.chat_id or args.chatid,
            text=text,
            from_result=args.from_result or not text,
            force_resend=args.force_resend,
            notify_owner=not args.no_notify_owner,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get('success') else 1
    if args.action in ('ask', 'send'):
        import agent_relay
        root = Path(args.root)
        text = agent_relay.read_cli_text(args)
        tid = agent_relay.resolve_thread_id(args.thread_id, allow_env=not args.no_thread_id)
        if args.action == 'ask':
            res = ask_owner(root, tid, text, title=args.title, chatid=args.chatid, dry_run=args.dry_run,
                            attach=args.attach, checkpoint=args.checkpoint, options=args.option)
        elif tid:
            res = ask_owner(root, tid, text, title=args.title, chatid=args.chatid, dry_run=args.dry_run)
        else:
            res = send_owner_markdown(root, text, chatid=args.chatid)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get('success') else 1
    from win_runtime import SingleInstance
    guard = SingleInstance('Receiver'+args.action, ROOT) if args.action in ('start','worker') else nullcontext()
    with guard as instance:
        if instance is not None and not instance.acquired:
            print(json.dumps({'already_running_or_starting':True}))
            return 0
        return execute(args)

def execute(args):
    ROOT.mkdir(parents=True,exist_ok=True)
    cred=LEGACY/'receiver-credentials.dpapi'
    if args.action=='worker':
        config=protect(cred.read_bytes(),decrypt=True)
        for attempt in range(7):
            with (ROOT/'worker.stderr.log').open('ab') as log:
                child=subprocess.Popen([str(NODE),str(SCRIPT),str(ROOT)],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=log,shell=False,creationflags=subprocess.CREATE_NO_WINDOW)
                child.communicate(config)
            state=read_state()
            if child.returncode==0 or state.get('error_type')=='WSAuthFailureError' or 'replaced' in state.get('reason','').lower():
                return child.returncode
            for _ in range(min(30,2**attempt)):
                if (ROOT/'stop.request').exists(): return 0
                time.sleep(1)
        return child.returncode
    elif args.action=='start':
        state=read_state()
        delegated_via=None
        if not live(state):
            if not cred.is_file(): raise RuntimeError('Receiver credentials not configured')
            (ROOT/'stop.request').unlink(missing_ok=True)
            launched_at=datetime.now(timezone.utc)
            from win_runtime import spawn_detached_or_delegate
            with (ROOT/'launcher.stderr.log').open('ab') as log:
                cmd=[sys.executable,str(Path(__file__).resolve()),'worker']
                mode, via = spawn_detached_or_delegate(
                    cmd, cwd=ROOT, root=ROOT, service_name='feiyu_receiver',
                    stdout=subprocess.DEVNULL, stderr=log,
                )
            if mode == 'blocked':
                print(json.dumps({'running':False,'error':via,**state},ensure_ascii=False))
                return 1
            if mode == 'delegated':
                delegated_via = via
            for _ in range(65):
                time.sleep(.5)
                state=read_state()
                try:
                    if datetime.fromisoformat(state['started_at']) < launched_at:
                        continue
                except (KeyError, ValueError):
                    continue
                if live(state) and state.get('state')=='authenticated': break
                if state.get('state')=='stopped' and state.get('reason') not in ['local stop request']: break
        out={'running':live(state),**state}
        if delegated_via:
            out['delegated_via']=delegated_via
        print(json.dumps(out,ensure_ascii=False))
        return 0 if live(state) and state.get('state')=='authenticated' else 1
    elif args.action=='status':
        state=read_state()
        print(json.dumps({'running':live(state),**state},ensure_ascii=False))
    elif args.action=='read':
        print(json.dumps(pending(args.limit),ensure_ascii=False))
    elif args.action=='stop':
        (ROOT/'stop.request').touch()
        for _ in range(15):
            if not live(read_state()):break
            time.sleep(.3)
        state=read_state()
        print(json.dumps({'stopped':not live(state),**state},ensure_ascii=False))
        return 0 if not live(state) else 1
    return 0

if __name__=='__main__':
    raise SystemExit(main())
