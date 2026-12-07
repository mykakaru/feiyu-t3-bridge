'use strict';
// A manual retry acts on one sealed, failed source and uses the same downloader as the receiver.
const fs=require('node:fs'), path=require('node:path');
const {unseal}=require('./sealed_media.cjs');
const {readRecord,receive,id}=require('./inbox.cjs');
const {downloadInWorker}=require('./media_download_worker.cjs');

function deniedPreviously(root,row){
 const denied=entry=>[401,403].includes(entry?.http_status)||entry?.service_code==='AccessDenied';
 if(row.attachments?.some(a=>denied(a.failure)))return true;
 if(!/^[A-Za-z0-9_-]{1,128}$/.test(row.msgid))return false;
 const evidence=path.join(root,'business-evidence',row.msgid+'.json');
 let data;
 try{data=JSON.parse(fs.readFileSync(evidence,'utf8'));}
 catch(error){if(error.code==='ENOENT')return false;throw error;}
 return data.msgid===row.msgid && data.sender===row.sender && denied(data.error);
}

async function retry(msgid){
 const root=__dirname;
 if(typeof msgid!=='string'||!msgid||msgid.length>1024)throw Error('invalid_source');
 const dir=path.join(root,'media-retry');fs.mkdirSync(dir,{recursive:true});
 const lock=path.join(dir,id(msgid)+'.lock');
 const fd=fs.openSync(lock,'wx');
 try{
  const row=readRecord(root,msgid);
  if(row.msgid!==msgid || row.delivery!=='pending' || !row.attachments?.length)throw Error('not_pending');
  if(row.media_status==='processing' || row.attachments.some(a=>a.state!=='unavailable'))throw Error('media_not_retryable');
  if(deniedPreviously(root,row))throw Error('source_access_denied');
  const prepared=unseal(root,msgid);
  if(!['msgid','sender','chatid','received_at'].every(k=>prepared.record[k]===row[k]))throw Error('scope_mismatch');
  if(!prepared.media?.length || prepared.media.length!==row.attachments.length)throw Error('source_mismatch');
  if(prepared.media.some((_,i)=>fs.existsSync(path.join(root,'media',id(msgid)+'-'+i+'.bin'))))throw Error('existing_bytes_require_review');
  prepared.record={...row,attachments:[]};
  const result=await receive(root,{msgid},downloadInWorker,prepared);
  return {msgid,result:result.attachments.map(({state,reason,bytes,sha256,relative_path,display_name,source_host})=>
   ({state,reason,bytes,sha256,relative_path,display_name,source_host}))};
 }finally{fs.closeSync(fd);fs.unlinkSync(lock);}
}
if(require.main===module)retry(process.argv[2]).then(result=>console.log(JSON.stringify(result))).catch(error=>{
 const known=['invalid_source','not_pending','media_not_retryable','source_access_denied','scope_mismatch','source_mismatch','existing_bytes_require_review'];
 console.error(known.includes(error.message)?error.message:error.code==='EEXIST'?'retry_in_progress_or_requires_review':'retry_failed_missing_sealed_source_or_invalid_state');
 process.exitCode=1;
});
module.exports={retry};

