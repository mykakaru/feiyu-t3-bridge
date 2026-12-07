"""Optional live bubble over the existing durable private receipt workflow."""
import hashlib
import logging
import threading
import time

import business_queue as business
import engine_router
import private_bot_control

# Receipt workers and the progress worker may touch the same WS stream.
_locks = [threading.RLock() for _ in range(32)]


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS case_streams(
        case_id TEXT PRIMARY KEY, anchor_msgid TEXT NOT NULL, owner_chat TEXT NOT NULL,
        stream_id TEXT NOT NULL, started_at REAL NOT NULL, last_push_at REAL NOT NULL,
        last_sig TEXT, closed INTEGER NOT NULL DEFAULT 0)""")


def _send(root, mid, stream, text, finish):
    try:
        res = private_bot_control.send_stream(root, mid, stream, text, finish=finish)
        if res.get('success') is not False and res.get('errcode') == 0:
            return {**res, 'success': True}
    except Exception:
        logging.exception('Private stream delivery failed')
    return None


def _render(root, c, row, now):
    import chat_feedback
    job = chat_feedback._progress_job(c, root, row['case_id'])
    plan = c.execute("SELECT body FROM chat_receipts WHERE case_id=? AND phase='plan_handshake' AND state='accepted'",
                     (row['case_id'],)).fetchone()
    head = plan[0] if plan else f"⏳ 已收到〔{row['case_id'][-7:]}〕，正在启动..."
    progress = {}
    if job and job['t3_thread_id']:
        run_id = job['t3_run_id'] if 't3_run_id' in job.keys() else None
        if not run_id:
            import t3_client
            run_id = t3_client.inspect_thread_runtime(root, job['t3_thread_id']).get('run_id')
        progress = engine_router.read_live_run_progress(root, job['t3_thread_id'], run_id)
    body, _ = engine_router.format_live_progress('当前事项', now-row['started_at'], progress)
    return head + '\n\n' + body


def _close(c, cid):
    c.execute('UPDATE case_streams SET closed=1 WHERE case_id=?',(cid,))


def deliver(root, case, phase, target, text, *, can_finish=True, now=None):
    """Return a successful WS ACK only for a receipt actually delivered via stream."""
    cid = case['id']
    if (case['bot_channel'] != 'private_bot' or target != case['chat'] or
            (phase == 'first' and case['category'] != 'work')):
        return None
    now = time.time() if now is None else now
    with _locks[hash(cid) % len(_locks)]:
        with business.db(root) as c:
            row = c.execute('SELECT * FROM case_streams WHERE case_id=?',(cid,)).fetchone()
        if phase == 'first' and not row and not case['expected'] and case['mode']=='t3':
            stream = 'case_' + hashlib.sha256(cid.encode()).hexdigest()[:32]
            res = _send(root, case['anchor'],stream,f'⏳ 已收到〔{cid[-7:]}〕，正在启动...',False)
            if res:
                with business.db(root,True) as c:
                    c.execute('INSERT OR IGNORE INTO case_streams VALUES(?,?,?,?,?,?,?,0)',
                              (cid,case['anchor'],target,stream,now,now,''))
            return res
        if not row or row['closed'] or row['owner_chat'] != target:
            return None
        expired = now - row['started_at'] >= 540
        ask = phase.startswith(('clarify:', 'case_note:blocker:'))
        if phase == 'plan_handshake' and not expired:
            return _send(root,row['anchor_msgid'],row['stream_id'],text,False)
        if not (phase == 'final' or expired or ask):
            return None
        inline = phase == 'final' and not expired and can_finish and len(text.encode()) <= 18000
        if inline:
            body = text
        else:
            with business.db(root) as c:
                body = _render(root,c,row,now)
            body += '\n\n' + ('等待你的确认。' if ask else '前 9 分钟执行摘要，仍在后台继续运行，完结将单独推送通知。' if expired else '结果将单独推送。')
        res = _send(root,row['anchor_msgid'],row['stream_id'],body,True)
        with business.db(root,True) as c:
            _close(c,cid)
        return res if inline else None


def refresh(root, now=None):
    import chat_feedback
    now = time.time() if now is None else now
    with business.db(root) as c:
        ids = [r[0] for r in c.execute('SELECT case_id FROM case_streams WHERE closed=0 AND last_push_at<=?',(now-3,))]
    for cid in ids:
        with _locks[hash(cid) % len(_locks)]:
            with business.db(root) as c:
                row = c.execute('SELECT * FROM case_streams WHERE case_id=? AND closed=0',(cid,)).fetchone()
                if not row or row['last_push_at'] > now-3:
                    continue
                case = c.execute('SELECT * FROM cases WHERE id=?',(cid,)).fetchone()
                authorized = case and case['bot_channel']=='private_bot' and case['chat']==row['owner_chat'] and chat_feedback.verified_owner(root,case)
                if not authorized:
                    with business.db(root,True) as writer:
                        _close(writer,cid)
                    continue
                job = chat_feedback._progress_job(c,root,cid)
                waiting = case['category']=='awaiting_clarification' or (job and job['state'] in ('blocked','awaiting_clarification'))
                seal = bool(waiting or now-row['started_at']>=540 or case['category'] in ('cancelled','expired'))
                body = _render(root,c,row,now)
            if seal:
                body += '\n\n' + ('等待你的确认。' if waiting else '前 9 分钟执行摘要，仍在后台继续运行，完结将单独推送通知。')
            sig = hashlib.sha256(body.encode()).hexdigest()
            if seal or sig != row['last_sig']:
                res = _send(root,row['anchor_msgid'],row['stream_id'],body,seal)
            else:
                res = True
            with business.db(root,True) as c:
                c.execute('UPDATE case_streams SET last_push_at=?,last_sig=?,closed=? WHERE case_id=?',
                          (now,sig if res else '',int(seal or not res),cid))
    return bool(ids)

