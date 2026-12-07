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

ROOT = Path(__file__).resolve().parent
import shutil as _shutil
LEGACY = Path(os.environ.get('FEIYU_LEGACY_RECEIVER_DIR', str(Path.home() / 'AppData/Local/wecom-aibot-receiver')))
_node_env = os.environ.get('FEIYU_NODE_EXE') or _shutil.which('node') or 'node'
NODE = Path(_node_env)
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
        agent_relay.register_ask(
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


def main():
    if sys.stdout is not None:sys.stdout.reconfigure(encoding='utf-8')
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['start','status','read','stop','worker','send','ask','case-note','send-desktop-video'])
    import desktop_video_delivery
    desktop_video_delivery.options(p)
    p.add_argument('--limit',type=int,default=10)
    p.add_argument('--root',default=str(ROOT))
    p.add_argument('--chatid',default='')
    p.add_argument('--text',default='')
    p.add_argument('--text-file',default='')
    p.add_argument('--stdin',action='store_true')
    p.add_argument('--thread-id',default='')
    p.add_argument('--no-thread-id',action='store_true')
    p.add_argument('--attach', action='append', default=[], metavar='PATH')
    p.add_argument('--checkpoint', action='store_true')
    p.add_argument('--option', action='append', default=[], metavar='LABEL')
    p.add_argument('--title',default='')
    p.add_argument('--dry-run',action='store_true')
    p.add_argument('--case-id', default='')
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
