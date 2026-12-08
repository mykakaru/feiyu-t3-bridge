'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const ipc = require('../bridge/card_ipc.cjs');
(async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'card-ipc-'));
  try {
    const vote = {task_id:'vote_1',card_type:'vote_interaction',checkbox:{option_list:[{id:'A'},{id:'B'},{id:'__custom__',text:'✍️ 自定义回复'}]},
      submit_button:{key:'submit',text:'选择'}};
    ipc.createCache(root).put(vote);
    const copy = ipc.createCache(root).get('vote_1');
    const locked = ipc.lockTemplateCard(copy,{eventKey:'submit',selectedIds:['B']});
    assert.equal(locked.checkbox.disable,true);
    assert.deepEqual(locked.checkbox.option_list.map(o=>o.is_checked),[false,true,false]);
    assert.equal(locked.submit_button.text,'已提交');
    const lockedCustom = ipc.lockTemplateCard(copy,{eventKey:'submit',selectedIds:['__custom__']});
    assert.deepEqual(lockedCustom.checkbox.option_list.map(o=>o.is_checked),[false,false,true]);
    assert.equal(lockedCustom.submit_button.text,'已选：自定义回复');
    assert.deepEqual(copy,vote);
    assert.throws(()=>ipc.createCache(root).put({...vote,task_id:'../secret'}));
    const multi = {task_id:'multi',card_type:'multiple_interaction',select_list:[{question_key:'q'}],
      submit_button:{key:'submit'}};
    ipc.createCache(root).put(multi);
    assert.deepEqual(ipc.lockTemplateCard(ipc.createCache(root).get('multi'),
      {eventKey:'submit',selectedMap:{q:['2']}}).select_list,[{question_key:'q',disable:true,selected_id:'2'}]);
    const button = {task_id:'btn',card_type:'button_interaction',button_list:[{key:'send',text:'原群'}],
      main_title:{title:'草稿'},horizontal_content_list:Array(6).fill({keyname:'字段',value:'值'})};
    ipc.createCache(root).put(button);
    let update;
    const mapping = {owner_ws_userids:['owner'],verified_at:'now',correlated_msgid:'fixture',owner_confirmation:true,
      verification:'authenticated ChatGPT owner confirmed this exact private message'};
    fs.writeFileSync(path.join(root,'identity_mapping.json'),JSON.stringify(mapping));
    const frame = {headers:{req_id:'r'},body:{from:{userid:'owner'},event:{eventtype:'template_card_event',
      template_card_event:{task_id:'btn',event_key:'send'}}}};
    await ipc.recordEvent(root,'feiyu',{updateTemplateCard:async (f,c)=>{assert.equal(f,frame);update=c;}},frame,ipc.createCache(root));
    assert.equal(update.card_type,'text_notice');
    assert.equal(update.button_list,undefined);
    assert.equal(update.horizontal_content_list.length,6);
    assert.equal(update.horizontal_content_list.at(-1).value,'已受理：原群');
    const events = fs.readdirSync(path.join(root,'card-events'));
    const ev = JSON.parse(fs.readFileSync(path.join(root,'card-events',events[0])));
    assert.deepEqual([ev.bot_channel,ev.chatid,ev.task_id,ev.event_key],['feiyu','owner','btn','send']);
    const out = path.join(root,'feiyu-private-outbox');
    fs.mkdirSync(out);
    const writes = [];
    for (const [id,chatid,kind] of [['good','owner','template_card'],['bad','group','template_card'],['other','owner','stream']]) {
      fs.writeFileSync(path.join(out,id+'.json'),JSON.stringify({req_id:id,kind,chatid,template_card:vote}));
    }
    await ipc.ownerOutbox(root,ipc.createCache(root))({sendMessage:async (id)=>{writes.push(id);return {errcode:0};}});
    assert.deepEqual(writes,['owner']);
    fs.writeFileSync(path.join(root,'identity_mapping.json'),JSON.stringify({...mapping,revoked:true}));
    assert.equal(ipc.verifiedOwner(root,'owner'),false);
    console.log('PASS durable cache, all three card locks, normalized callback and owner-only outbox.');
  } finally {fs.rmSync(root,{recursive:true,force:true});}
})().catch(e=>{console.error(e);process.exitCode=1;});

