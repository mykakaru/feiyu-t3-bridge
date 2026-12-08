'use strict';
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');
const {createRequire} = require('node:module');
const TASK = /^[A-Za-z0-9_@-]{1,128}$/;

function sdkPackage() {
  const local = path.join(os.homedir(), 'AppData', 'Local');
  const candidates = [process.env.WECOM_SDK_PACKAGE_JSON, path.join(__dirname, 'package.json'),
    path.join(local, 'wecom-aibot-receiver', 'package.json')];
  const packages = path.join(local, 'Packages');
  if (fs.existsSync(packages)) {
    for (const name of fs.readdirSync(packages).filter(n => n.startsWith('OpenAI.Codex_'))) {
      candidates.push(path.join(packages, name, 'LocalCache', 'Local', 'wecom-aibot-receiver', 'package.json'));
    }
  }
  for (const file of candidates) {
    if (!file || !fs.existsSync(file)) continue;
    try { createRequire(path.resolve(file)).resolve('@wecom/aibot-node-sdk'); return path.resolve(file); } catch {}
  }
  throw Error('official_sdk_not_found');
}

function atomic(file, value) {
  fs.mkdirSync(path.dirname(file), {recursive: true});
  const tmp = file + '.' + crypto.randomUUID() + '.tmp';
  try {
    fs.writeFileSync(tmp, JSON.stringify(value), {flag: 'wx'});
    fs.renameSync(tmp, file);
  } finally { fs.rmSync(tmp, {force: true}); }
}

function lockTemplateCard(cachedCard, {eventKey, selectedIds = [], selectedMap = {}}) {
  const card = structuredClone(cachedCard);
  if (card.card_type === 'button_interaction') {
    const button = card.button_list?.find(b => b.key === eventKey);
    if (!button) return null;
    const locked = {card_type: 'text_notice'};
    for (const key of ['task_id','source','main_title','sub_title_text','quote_area','card_action']) {
      if (card[key] !== undefined) locked[key] = card[key];
    }
    locked.horizontal_content_list = [...(card.horizontal_content_list || []).slice(0, 5),
      {keyname: '状态', value: Array.from('已受理：' + button.text).slice(0, 26).join('')}];
    return locked;
  }
  if (card.submit_button?.key !== eventKey) return null;
  if (card.card_type === 'vote_interaction') {
    card.checkbox.disable = true;
    let choseCustom = false;
    for (const opt of card.checkbox.option_list) {
      opt.is_checked = selectedIds.includes(opt.id);
      if (opt.is_checked && (opt.id === '__custom__' || String(opt.text || '').startsWith('✍️'))) {
        choseCustom = true;
      }
    }
    card.submit_button.text = choseCustom ? '已选：自定义回复' : '已提交';
  } else if (card.card_type === 'multiple_interaction') {
    for (const sel of card.select_list) {
      sel.disable = true;
      if (selectedMap[sel.question_key]?.length) sel.selected_id = selectedMap[sel.question_key][0];
    }
    card.submit_button.text = '已确认';
  } else return null;
  return card;
}

function createCache(root) {
  const dir = path.join(root, 'sent-cards');
  const memory = new Map();
  function remember(id, card) {
    memory.delete(id);
    memory.set(id, card);
    if (memory.size > 200) memory.delete(memory.keys().next().value);
    return card;
  }
  return {
    put(card) {
      if (!TASK.test(card.task_id || '')) throw Error('invalid_task_id');
      atomic(path.join(dir, card.task_id + '.json'), card);
      remember(card.task_id, card);
      const files = fs.readdirSync(dir).filter(f => f.endsWith('.json'));
      if (files.length > 200) {
        const entries = files.map(f => [f, fs.statSync(path.join(dir, f), {throwIfNoEntry:false})?.mtimeMs || 0]);
        for (const [name] of entries.sort((a,b) => b[1]-a[1]).slice(200)) {
          fs.rmSync(path.join(dir, name), {force:true});
          memory.delete(name.slice(0,-5));
        }
      }
    },
    get(id) {
      if (!TASK.test(id || '')) return null;
      if (memory.has(id)) return remember(id, memory.get(id));
      try { return remember(id, JSON.parse(fs.readFileSync(path.join(dir, id + '.json'), 'utf8'))); }
      catch { return null; }
    }
  };
}

function verifiedOwner(root, chatid) {
  try {
    const m = JSON.parse(fs.readFileSync(path.join(root, 'identity_mapping.json'), 'utf8').replace(/^\uFEFF/, ''));
    return Boolean(chatid && Array.isArray(m.owner_ws_userids) && m.owner_ws_userids.includes(chatid)
      && m.verified_at && m.correlated_msgid && m.owner_confirmation && !m.revoked
      && m.verification === 'authenticated ChatGPT owner confirmed this exact private message');
  } catch { return false; }
}

async function recordEvent(root, channel, client, frame, cache) {
  const body = frame?.body || {};
  const event = body.event || {};
  if ((event.eventtype || body.eventtype) !== 'template_card_event') return;
  const card = event.template_card_event || event;
  const sender = body.from?.userid;
  const chatid = body.chatid || sender;
  const selectedMap = Object.create(null);
  const selectedIds = new Set();
  const items = card.selected_items?.selected_item || card.selected_items || [];
  for (const item of [].concat(items)) {
    const values = [].concat(item?.option_ids?.option_id ?? item?.option_ids ?? item?.option_id ?? item?.selected_id ?? item)
      .filter(v => typeof v === 'string');
    if (typeof item?.question_key === 'string') selectedMap[item.question_key] = values;
    for (const id of values) selectedIds.add(id);
  }
  for (const id of [].concat(card.selected_ids || [])) if (typeof id === 'string') selectedIds.add(id);
  const id = crypto.randomUUID();
  atomic(path.join(root, 'card-events', id + '.json'), {received_at: new Date().toISOString(), bot_channel:channel,
    req_id:frame.headers?.req_id || null, msgid:body.msgid || null, chattype:body.chattype ?? null, chatid, sender,
    task_id:card.task_id, event_key:card.event_key, card_type:card.card_type || null,
    selected_ids:[...selectedIds], selected_map:selectedMap, event});
  if (body.chattype && body.chattype !== 'single' || chatid !== sender || !verifiedOwner(root, sender)) return;
  const cached = cache.get(card.task_id);
  const locked = cached && lockTemplateCard(cached, {eventKey:card.event_key,selectedIds:[...selectedIds],selectedMap});
  if (locked) await client.updateTemplateCard(frame, locked);
}

function ownerOutbox(root, cache) {
  const dir = path.join(root, 'feiyu-private-outbox');
  const results = path.join(root, 'feiyu-private-results');
  let busy = false;
  return async function drain(client) {
    if (busy || !fs.existsSync(dir)) return;
    busy = true;
    try {
      for (const file of fs.readdirSync(dir).filter(f => /^[\w-]+\.json$/.test(f))) {
        const src = path.join(dir, file);
        const claimed = src + '.sending';
        fs.renameSync(src, claimed);
        let result;
        try {
          const req = JSON.parse(fs.readFileSync(claimed, 'utf8'));
          if (req.kind !== 'template_card' || file !== req.req_id + '.json' || !verifiedOwner(root, req.chatid)
              || !TASK.test(req.template_card?.task_id || '')) throw Error('invalid_owner_card');
          cache.put(req.template_card);
          const ack = await client.sendMessage(req.chatid, {msgtype:'template_card', template_card:req.template_card});
          const errcode = ack?.errcode ?? ack?.body?.errcode ?? -1;
          result = {success:errcode === 0, errcode};
        } catch (err) { result = {success:false, errcode:-1, errmsg:String(err.message)}; }
        atomic(path.join(results, file), result);
        fs.unlinkSync(claimed);
      }
    } finally { busy = false; }
  };
}
module.exports = {sdkPackage, lockTemplateCard, createCache, recordEvent, ownerOutbox, verifiedOwner};

