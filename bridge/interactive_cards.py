"""Durable owner-private card bindings. Apply clicks and enqueue work in one transaction."""
import copy
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import time

import business_queue as business
from identity import CLI_OWNER, resolve

TASK = re.compile(r'[A-Za-z0-9_@-]{1,128}')
OPTION = re.compile(r'[A-Za-z0-9_.-]{1,120}')


def install(c):
    c.execute("""CREATE TABLE IF NOT EXISTS interactive_cards(
        task_id TEXT PRIMARY KEY, kind TEXT NOT NULL, bot_channel TEXT NOT NULL,
        owner_chat TEXT NOT NULL, target_ref TEXT NOT NULL, payload_json TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'open', created_at REAL NOT NULL, expires_at REAL,
        consumed_at REAL, consumed_by TEXT, result_detail TEXT)""")
    for table, column, kind, ref, open_state in (
            ('group_drafts','state','group_draft','draft_id','pending_confirm'),
            ('colleague_followups','status','colleague_followup','id','open'),
            ('clarifications','state','clarify','qid','open')):
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            c.execute(f"""CREATE TRIGGER IF NOT EXISTS card_close_{table} AFTER UPDATE OF {column} ON {table}
                      WHEN NEW.{column} != '{open_state}'
                      BEGIN UPDATE interactive_cards SET state='superseded' WHERE kind='{kind}'
                      AND target_ref=NEW.{ref} AND state='open'; END""")
    c.execute('CREATE INDEX IF NOT EXISTS card_target ON interactive_cards(kind,target_ref,state)')


def buttons(title, choices):
    return {'card_type': 'button_interaction', 'main_title': {'title': title[:36]},
            'button_list': [dict(text=label[:40], key=key, style=1) for key, label in choices]}


def select(title, questions, *, vote=False):
    card = dict(card_type='vote_interaction' if vote else 'multiple_interaction',
                main_title={'title': title[:36]}, submit_button={'text': '确认', 'key': 'submit'})
    selectors = []
    for key, label, choices in questions:
        opts = [dict(id=k, text=v[:40]) for k, v in choices]
        selectors.append(dict(question_key=key, title=label[:30], selected_id=opts[0]['id'], option_list=opts))
    if vote:
        sel = selectors[0]
        card['checkbox'] = dict(question_key=sel['question_key'], mode=0, option_list=sel['option_list'])
    else:
        card['select_list'] = selectors
    return card


def register(c, kind, channel, owner, ref, card, data=None):
    card = copy.deepcopy(card)
    task = card.setdefault('task_id', kind + '_' + secrets.token_hex(12))
    if not TASK.fullmatch(task) or channel not in ('feiyu', 'private_bot') or not owner:
        raise ValueError('invalid_card_binding')
    # Preserve engine IDs and all model metadata locally. The SDK sees portable keys.
    maps = {}
    for group in card.get('select_list', []) or ([card['checkbox']] if 'checkbox' in card else []):
        mapping = {}
        for idx, opt in enumerate(group['option_list']):
            raw = opt['id']
            key = raw if OPTION.fullmatch(raw) and raw not in mapping else 'opt_' + secrets.token_hex(8)
            mapping[key] = raw
            opt['id'] = key
            if group.get('selected_id') == raw:
                group['selected_id'] = key
        maps[group['question_key']] = mapping
    keys = [btn['key'] for btn in card.get('button_list', [])]
    if not all(OPTION.fullmatch(key) for key in keys):
        raise ValueError('invalid_button_key')
    payload = dict(data or {}, maps=maps, keys=keys, submit=card.get('submit_button', {}).get('key'))
    c.execute("""INSERT INTO interactive_cards(task_id,kind,bot_channel,owner_chat,target_ref,payload_json,created_at,expires_at)
                 VALUES(?,?,?,?,?,?,?,?)""", (task, kind, channel, owner, ref, json.dumps(payload, ensure_ascii=False),
                                              time.time(), time.time() + 86400))
    return card


def offer(root, kind, channel, owner, ref, card, data=None):
    import bridge_control
    import private_bot_control as pb
    try:
        target = pb.owner_ws_userid(root) if channel == 'feiyu' and owner == CLI_OWNER else owner
        if not resolve(root, target)['is_owner']:
            raise ValueError('unverified_owner')
        with business.db(root, True) as c:
            install(c)
            if kind == 'agent_ask' and c.execute("SELECT 1 FROM agent_relay_forwards WHERE ask_id=?", (data['ask_row_id'],)).fetchone():
                return {'success': False, 'errcode': -7, 'errmsg': 'already_answered'}
            wire = register(c, kind, channel, target, ref, card, dict(data or {}, source_chat=owner))
        if channel == 'private_bot':
            res = pb.send_template_card(root, target, wire)
        else:
            res = bridge_control.send_owner_template_card(root, wire, chatid=target)
        if res.get('success') is False and res.get('errcode') != -3:
            with business.db(root, True) as c:
                c.execute("UPDATE interactive_cards SET state='unavailable' WHERE task_id=? AND state='open'", (wire['task_id'],))
        return res
    except Exception as exc:
        logging.warning('Companion card %s unavailable: %s', kind, type(exc).__name__)
        return {'success': False, 'errcode': -1, 'errmsg': str(exc)}


def offer_ask(root, channel, owner, ask, options):
    choices = [(chr(65+i), f'[{chr(65+i)}] {text}') for i, text in enumerate(options)]
    title = f"{ask['session_code']} · {ask.get('title') or '请选择'}"
    card = buttons(title, choices) if all(len(v) <= 20 for _, v in choices) else select(title, [('choice','选择',choices)], vote=True)
    return offer(root, 'agent_ask', channel, owner, ask['thread_id'], card,
                 dict(thread_id=ask['thread_id'], session_code=ask['session_code'], options=options, ask_row_id=ask['id']))


def after_receipt(root, case, phase, text, channel, target):
    cid = case['id']
    with business.db(root) as c:
        if phase.startswith('clarify:'):
            ref = phase.split(':', 1)[1]
            row = c.execute("SELECT questions_json FROM clarifications WHERE qid=? AND case_id=? AND state='open'", (ref,cid)).fetchone()
            if not row:
                return
            raw = json.loads(row[0])
            if not 1 <= len(raw) <= 3:
                return
            qs = []
            for i, q in enumerate(raw):
                opts = q.get('options') if isinstance(q, dict) else None
                if not isinstance(opts, list) or not 2 <= len(opts) <= (20 if len(raw) == 1 else 10):
                    return
                qs.append((f'q{i}', str(q.get('question') or q.get('text') or ref),
                           [(str(idx), str(v)) for idx,v in enumerate(opts)]))
            spec = ('clarify', ref, select(ref, qs, vote=len(qs)==1), {'questions': raw})
        elif phase == 'colleague_push':
            ref = json.loads(case['body'])['followup_id']
            card = buttons('群友提问 F-' + ref[-6:].upper(), [('draft','🤖 Agent快查拟稿'),('ignore','🚫 忽略此条')])
            card['task_id'] = f'fup_{ref[-12:]}_{secrets.token_hex(6)}'
            spec = ('colleague_followup', ref, card, {})
        elif phase == 'final':
            row = c.execute("SELECT * FROM group_drafts WHERE case_id=? AND state='pending_confirm' ORDER BY created_at DESC LIMIT 1",(cid,)).fetchone()
            if not row or row['draft_id'] not in text:
                return
            card = buttons('草稿 ' + row['draft_id'] + ' · ' + row['target_chat_name'],
                           [('send','✅ 一键发往原群'),('cancel','🚫 作废不发')])
            spec = ('group_draft', row['draft_id'], card, {k:row[k] for k in ('draft_id','case_id','body_sha256','target_chat_id','target_chat_name','owner_chat')})
        elif phase == 'first' and '—— 看板〔' in text:
            board = c.execute('SELECT board_id FROM status_boards WHERE body=? AND bot_channel=? AND chatid=?',
                              (text, channel, case['chat'])).fetchone()
            if not board:
                return
            rows = c.execute('SELECT slot,title FROM status_board_items WHERE board_id=? ORDER BY slot',(board[0],)).fetchall()
            if not 1 <= len(rows) <= 10:
                return
            actions = [('detail','查看实时进度与步骤'),('log','查看精简对话记录'),('log_full','展开完整对话记录')]
            if channel == 'private_bot':
                actions.append(('focus','切入专注连聊'))
            actions += [('checkpoint','下发出检查点'),('relay','检查点新开接力'),('cancel','中断当前轮次'),('archive','归档此线程')]
            card = select('看板 ' + board[0], [('slot','事项',[(r[0],f'[{r[0]}] {r[1]}') for r in rows]),('action','操作', actions)])
            spec = ('status_board', board[0], card, {})
        else:
            return
    kind, ref, card, data = spec
    return offer(root, kind, channel, target, ref, card, data)


def supersede(c, kind, ref):
    c.execute("UPDATE interactive_cards SET state='superseded' WHERE kind=? AND target_ref=? AND state='open'", (kind, ref))


def _selection(ev, p):
    key = ev.get('event_key')
    if p['keys']:
        if key not in p['keys']:
            raise ValueError('unexpected_button')
        return key, {}
    if key != p['submit']:
        raise ValueError('unexpected_submit')
    selected = ev.get('selected_map') or {}
    result = {}
    for q, allowed in p['maps'].items():
        values = selected.get(q) if isinstance(selected,dict) else None
        if not values and len(p['maps']) == 1:
            values = ev.get('selected_ids')
        if not isinstance(values,list) or len(values) != 1 or values[0] not in allowed:
            raise ValueError('unexpected_option')
        result[q] = allowed[values[0]]
    return key, result


def _dispatch(c, root, row, ev, p, key, choices, now):
    import agent_relay
    import clarifications
    import group_relay
    import chat_feedback
    kind, ref, channel = row['kind'], row['target_ref'], row['bot_channel']
    owner = row['owner_chat']
    mid = 'card_' + row['task_id']
    item = dict(msgid=mid, chatid=owner, sender=owner, received_at=datetime.fromtimestamp(now,timezone.utc).isoformat(),
                chattype='single', msgtype='text', direct='', quotes=[], attachments=[], bot_channel=channel,
                delivery_at_import='pending')
    def command(action, arg='', extra=None):
        if channel != 'private_bot':
            raise ValueError('private_bot_required')
        c.execute("""INSERT INTO focus_commands(owner_chat,bot_channel,action,arg,extra_json,msgid,created_at)
                     VALUES(?,?,?,?,?,?,?)""", (owner, channel, action, arg, json.dumps(extra or {}), mid, now))
    if kind == 'focus_list':
        command('switch', p['listing'][choices['focus_pick_thread']])
    elif kind == 'focus_new':
        command('new_config', extra={q:[value] for q,value in choices.items()})
    elif kind == 'bridge_update':
        if key == 'apply':
            command('update', ref)
    elif kind == 'agent_ask':
        opt = choices.get('choice', key)
        ask = c.execute('SELECT * FROM agent_outbound_asks WHERE id=? AND thread_id=? AND bot_channel=?',
                        (p['ask_row_id'], ref, channel)).fetchone()
        if (not ask or json.loads(ask['options_json']) != p['options'] or c.execute(
                'SELECT 1 FROM agent_relay_forwards WHERE ask_id=?',(ask['id'],)).fetchone()):
            raise ValueError('ask_changed')
        answer = agent_relay.expand_selection(opt, ask['options_json'])
        item['direct'] = answer
        business.insert_source(c,item)
        cid = business.make_case(c,item,'agent_relay',category='agent_relay')
        c.execute("""INSERT INTO agent_relay_forwards(mid,case_id,session_code,thread_id,title,ask_id,match_kind,
            reply_text,quoted_summary,state,attempts,due,created_at,updated_at) VALUES(?,?,?,?,?,?,'card',?,'','pending',0,?,?,?)""",
                  (mid,cid,ask['session_code'],ref,ask['title'],ask['id'],answer,now,now,now))
        supersede(c, kind, ref)
    elif kind == 'clarify':
        q = c.execute("SELECT * FROM clarifications WHERE qid=? AND state='open'", (ref,)).fetchone()
        if not q or json.loads(q['questions_json']) != p['questions']:
            raise ValueError('question_changed')
        answer = '\n'.join(str(question['options'][int(choices[f'q{i}'])]) for i,question in enumerate(p['questions']))
        clarifications.accept_answer(c, q, mid, answer, now)
    elif kind == 'status_board':
        slot, action = choices['slot'], choices['action']
        slotrow = c.execute('SELECT thread_id FROM status_board_items WHERE board_id=? AND slot=?',(ref,slot)).fetchone()
        if not slotrow:
            raise ValueError('invalid_slot')
        if action == 'focus':
            if not slotrow[0]:
                raise ValueError('missing_thread')
            command('switch', slotrow[0])
        else:
            cid = business.make_case(c,item,'control',category='control')
            c.execute("INSERT INTO status_board_commands(cid,board_id,slot,action,prompt) VALUES(?,?,?,?,'')",(cid,ref,slot,action))
    elif kind == 'group_draft':
        d = c.execute("SELECT * FROM group_drafts WHERE draft_id=? AND state='pending_confirm' AND bot_channel=?", (ref,channel)).fetchone()
        from hashlib import sha256
        if not d or sha256(d['body'].encode()).hexdigest() != p['body_sha256'] or any(p[k] != d[k] for k in ('body_sha256','target_chat_id','target_chat_name','case_id','owner_chat')):
            raise ValueError('draft_changed')
        if not resolve(root, d['owner_chat'])['is_owner']:
            raise ValueError('draft_owner_changed')
        item.update(chatid=d['owner_chat'],sender=d['owner_chat'],direct=('发 ' if key == 'send' else '不发 ') + ref)
        if not group_relay.handle_owner_private_command(c,root,item,now,bot_channel=channel):
            raise ValueError('draft_unavailable')
    elif kind == 'colleague_followup':
        f = c.execute("SELECT * FROM colleague_followups WHERE id=? AND status='open'",(ref,)).fetchone()
        if not f:
            raise ValueError('followup_closed')
        code = 'F-' + ref[-6:].upper()
        if key == 'ignore':
            item['direct'] = f'【忽略 {code}】'
            group_relay.handle_owner_private_command(c,root,item,now,bot_channel=channel)
        else:
            item['direct'] = f'请针对群友提问 {code} 快查并拟原群回复草稿，发到 {code}'
            item['followup_card_id'] = ref
            item['quotes'] = [f'【群友提问待处理 · {code}】\n问题：' + f['question']]
            business.insert_source(c,item)
            cid = business.make_case(c,item,'t3')
            chat_feedback.enroll(c,root,cid,item,now)
            c.execute("INSERT OR IGNORE INTO request_routes VALUES(?,'cross_group_draft','private')", (cid,))
            if c.execute('SELECT destination FROM request_routes WHERE case_id=?',(cid,)).fetchone()[0] != 'cross_group_draft':
                raise ValueError('draft_route_conflict')
    else:
        raise ValueError('unknown_kind')


def consume(root, ev):
    if not isinstance(ev,dict) or ev.get('chattype') not in (None,'single'):
        return False
    owner = ev.get('sender')
    if not owner or ev.get('chatid') not in (None, owner) or not resolve(root,owner)['is_owner']:
        return False
    now = time.time()
    with business.db(root,True) as c:
        row = c.execute("""SELECT * FROM interactive_cards WHERE task_id=? AND bot_channel=? AND owner_chat=? AND state='open'""",
                        (ev.get('task_id'), ev.get('bot_channel'), owner)).fetchone()
        if not row:
            return False
        if not business.enabled(root):
            return False
        if row['expires_at'] is not None and now >= row['expires_at']:
            c.execute("UPDATE interactive_cards SET state='expired' WHERE task_id=?",(row['task_id'],))
            return False
        payload = json.loads(row['payload_json'])
        key, choices = _selection(ev,payload)
        if not c.execute("""UPDATE interactive_cards SET state='consumed',consumed_at=?,consumed_by=? WHERE task_id=? AND state='open'""",
                         (now,owner,row['task_id'])).rowcount:
            return False
        _dispatch(c,root,row,ev,payload,key,choices,now)
    return True


def ingest_card_events(root):
    count = 0
    for file in sorted((Path(root)/'card-events').glob('*.json')):
        try:
            if consume(root, json.loads(file.read_text(encoding='utf-8-sig'))):
                count += 1
        except (OSError, sqlite3.OperationalError):
            logging.exception('Card event temporarily unavailable')
            continue
        except (ValueError, TypeError, KeyError, IndexError, sqlite3.IntegrityError):
            logging.warning('Rejected invalid card event %s', file.name)
        file.unlink(missing_ok=True)
    if count:
        import chat_feedback, focus_chat, t3_dispatch
        chat_feedback.changed.set()
        focus_chat.wake_event.set()
        t3_dispatch.wake(root)
    return count

