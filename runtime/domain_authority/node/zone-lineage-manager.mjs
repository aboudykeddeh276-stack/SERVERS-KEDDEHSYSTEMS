// Architect A. Keddeh — KEX DNS stage/verify/swap, native POSIX host lane.
// Based on the owner-provided zone-lineage-manager reference. The committed
// lineage, not the active symlink, is authoritative across a crash.
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import {spawn} from 'node:child_process';
import {once} from 'node:events';

export const sha256Hex = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
const sha = x => typeof x === 'string' && /^[a-f0-9]{64}$/.test(x);
const serial = x => {
  if (!Number.isInteger(x) || x < 0 || x > 0xffffffff) throw Error('INVALID_SOA_SERIAL');
  return x;
};
export function isSerialGreater(a,b) {
  const d = (serial(a)-serial(b)) >>> 0;
  return d > 0 && d < 0x80000000;
}
export function canonical(value) {
  if (value === null || typeof value === 'string' || typeof value === 'boolean' || (typeof value === 'number' && Number.isSafeInteger(value))) return JSON.stringify(value);
  if (Array.isArray(value)) return '['+value.map(canonical).join(',')+']';
  if (value && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype) return '{'+Object.keys(value).sort().map(k=>JSON.stringify(k)+':'+canonical(value[k])).join(',')+'}';
  throw Error('NON_CANONICAL_VALUE');
}
const exact = (v,keys) => v && typeof v==='object' && !Array.isArray(v) && Object.keys(v).sort().join(',')===keys.sort().join(',');
const id = x => typeof x==='string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(x);
const fullId = (s,d) => serial(s)+'_'+d;
const filename = entry => fullId(entry.serial,entry.sha256)+'.zone';
async function syncDir(dir) { const h=await fs.open(dir,'r'); try {await h.sync()} finally {await h.close()} }
async function writeAtomicFile(target,data) {
  const dir=path.dirname(target), tmp=path.join(dir,'.tmp.'+crypto.randomUUID());
  const f=await fs.open(tmp,'wx',0o600);
  try { await f.writeFile(data); await f.sync(); } finally {await f.close()}
  try {await fs.rename(tmp,target); await syncDir(dir)} finally {await fs.rm(tmp,{force:true})}
}
async function readOptional(p) {try{return await fs.readFile(p)}catch(e){if(e.code==='ENOENT')return null;throw e}}
async function immutable(target,bytes) {
  const dir=path.dirname(target), tmp=path.join(dir,'.tmp.'+crypto.randomUUID());
  const f=await fs.open(tmp,'wx',0o440);
  try {await f.writeFile(bytes);await f.sync()}finally{await f.close()}
  try {
    try {await fs.link(tmp,target)}catch(e){if(e.code!=='EEXIST')throw e}
    const st=await fs.lstat(target);
    if(!st.isFile() || !(await fs.readFile(target)).equals(bytes)) throw Error('IMMUTABLE_REVISION_CONFLICT');
    await syncDir(dir);
  } finally {await fs.rm(tmp,{force:true});await syncDir(dir)}
}
// Kernel flock releases on owner-process loss. Bounded wait, no stale-PID lock
// deletion; every process which writes this directory must use this same lock.
async function flock(dir,fn) {
  const child=spawn('flock',['-x','-w','12',path.join(dir,'.lineage.lock'),'sh','-c','printf "LOCKED\\n"; cat >/dev/null'],{stdio:['pipe','pipe','pipe']});
  const exited=once(child,'exit'); let ready=false;
  try {
    await new Promise((resolve,reject)=>{
      let buf='';child.stdout.on('data',data=>{buf+=data;if(buf==='LOCKED\n'){ready=true;resolve()}});
      child.once('error',reject);child.once('exit',()=>{if(!ready)reject(Error('LINEAGE_LOCK_UNAVAILABLE'))});
    });
    return await fn();
  } finally {child.stdin.end();await exited}
}
function receiptPayload(r) {
  if(!exact(r,['schema','operationId','actor','zone','sha256','byteLength','serial','priorRevisionId','operation','restoredFromRevisionId','signature']) ||
    r.schema!=='kex.dns.authority-receipt.v1' || !id(r.operationId)||!id(r.actor)||!sha(r.sha256)||!Number.isSafeInteger(r.byteLength)||r.byteLength<=0 ||
    !['COMMIT','ROLLBACK_SERIAL_BUMP'].includes(r.operation) || typeof r.signature!=='string' || !/^[A-Za-z0-9+/]+={0,2}$/.test(r.signature))throw Error('AUTHORITY_RECEIPT_INVALID');
  serial(r.serial);const {signature,...payload}=r;return payload;
}
export function createAuthorityVerifier(publicKey) {
  const key=crypto.createPublicKey(publicKey);
  if(key.asymmetricKeyType!=='ec'||key.asymmetricKeyDetails?.namedCurve!=='prime256v1')throw Error('OWNER_P256_KEY_REQUIRED');
  return receipt=>{
    const payload=receiptPayload(receipt);
    if(!crypto.verify('sha256',Buffer.from(canonical(payload)),key,Buffer.from(receipt.signature,'base64')))throw Error('AUTHORITY_RECEIPT_SIGNATURE');
    return payload;
  };
}
export class ZoneLineageManager {
  constructor({zoneName,baseDir,validateZone,reloadAndProbe,withdraw,authorityPublicKey,maxBytes=4*1024*1024}) {
    if(!/^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.?$/.test(zoneName))throw Error('ZONE_NAME_INVALID');
    this.zoneName=zoneName.replace(/\.$/,'');this.baseDir=path.resolve(baseDir);
    this.stagedDir=path.join(this.baseDir,'staged');this.revisionsDir=path.join(this.baseDir,'revisions');
    this.lineagePath=path.join(this.baseDir,'lineage.json');this.activeLinkPath=path.join(this.baseDir,'active.zone');
    this.validateZone=validateZone;this.reloadAndProbe=reloadAndProbe;this.withdraw=withdraw;
    if(![validateZone,reloadAndProbe,withdraw].every(x=>typeof x==='function'))throw Error('DAEMON_HOOKS_REQUIRED');
    this.verifyAuthority=createAuthorityVerifier(authorityPublicKey);this.maxBytes=maxBytes;
  }
  async _locked(fn){
    await fs.mkdir(this.baseDir,{recursive:true,mode:0o700});
    return flock(this.baseDir,async()=>{
      for(const p of [this.stagedDir,this.revisionsDir]){await fs.mkdir(p,{recursive:true,mode:0o700});if(!(await fs.lstat(p)).isDirectory())throw Error('LINEAGE_DIRECTORY_INVALID')}
      await syncDir(this.baseDir);
      if(!(await readOptional(this.lineagePath))){
        // Missing metadata must never promote orphaned artifacts.
        if((await fs.readdir(this.revisionsDir)).length || await fs.lstat(this.activeLinkPath).catch(e=>{if(e.code==='ENOENT')return null;throw e}))throw Error('LINEAGE_MISSING_WITH_RETAINED_STATE');
        await this._save({schema:'kex.dns.lineage.v1',zone:this.zoneName,activeRevisionId:null,pending:null,history:[]});
      }
      return fn();
    });
  }
  async _save(state){await writeAtomicFile(this.lineagePath,canonical(state)+'\n')}
  async _read(){
    const state=JSON.parse(await fs.readFile(this.lineagePath,'utf8'));
    if(!exact(state,['schema','zone','activeRevisionId','pending','history'])||state.schema!=='kex.dns.lineage.v1'||state.zone!==this.zoneName||!Array.isArray(state.history))throw Error('LINEAGE_FORMAT');
    let head=null,active=null,pending=null;const operationIds=new Set();
    for(const event of state.history){
      const {eventDigest,...body}=event;
      if(!sha(eventDigest)||sha256Hex(canonical(body))!==eventDigest||body.previousEventDigest!==head)throw Error('LINEAGE_CHAIN');
      head=eventDigest;
      if(body.kind==='STAGED'){
        if(pending||operationIds.has(body.entry.operationId)||body.entry.priorRevisionId!==active)throw Error('LINEAGE_TRANSITION');
        this.verifyAuthority(body.entry.authorityReceipt);
        if(body.entry.revisionId!==fullId(body.entry.serial,body.entry.sha256)||body.entry.operationId!==body.entry.authorityReceipt.operationId||body.entry.sha256!==body.entry.authorityReceipt.sha256||body.entry.priorRevisionId!==body.entry.authorityReceipt.priorRevisionId||body.entry.serial!==body.entry.authorityReceipt.serial||body.entry.byteLength!==body.entry.authorityReceipt.byteLength||body.entry.authorityReceipt.zone!==this.zoneName)throw Error('LINEAGE_AUTHORITY_BINDING');
        operationIds.add(body.entry.operationId);pending=body.entry;
      }else if(body.kind==='COMMITTED'||body.kind==='ABORTED'){
        if(!pending||body.operationId!==pending.operationId||body.revisionId!==pending.revisionId)throw Error('LINEAGE_TRANSITION');
        if(body.kind==='COMMITTED')active=pending.revisionId;
        pending=null;
      }else throw Error('LINEAGE_TRANSITION');
    }
    if(active!==state.activeRevisionId||canonical(pending)!==canonical(state.pending))throw Error('LINEAGE_HEAD_MISMATCH');
    return state;
  }
  async readLineage(){return this._locked(()=>this._read())}
  _event(state,body){
    const event={...body,previousEventDigest:state.history.at(-1)?.eventDigest??null};
    state.history.push({...event,eventDigest:sha256Hex(canonical(event))});
  }
  _entry(state,revisionId){
    if(revisionId===null)return null;
    const committed=state.history.find(e=>e.kind==='COMMITTED'&&e.revisionId===revisionId);
    if(!committed)throw Error('REVISION_NOT_COMMITTED');
    return state.history.find(e=>e.kind==='STAGED'&&e.entry.operationId===committed.operationId)?.entry;
  }
  async _verified(entry){
    if(!entry||!sha(entry.sha256))throw Error('REVISION_INVALID');
    const p=path.join(this.revisionsDir,filename(entry));if(!(await fs.lstat(p)).isFile())throw Error('REVISION_NOT_REGULAR');
    const bytes=await fs.readFile(p);
    if(bytes.length!==entry.byteLength||sha256Hex(bytes)!==entry.sha256)throw Error('RETAINED_REVISION_CORRUPT');
    const validation=await this.validateZone(p,this.zoneName);
    if(!validation?.ok||serial(validation.serial)!==entry.serial)throw Error('RETAINED_REVISION_INVALID');
    return bytes;
  }
  async _swap(entry){
    if(!entry){await fs.rm(this.activeLinkPath,{force:true});await syncDir(this.baseDir);return}
    await this._verified(entry);
    const tmp=path.join(this.baseDir,'.active.'+crypto.randomUUID());
    await fs.symlink(path.join('revisions',filename(entry)),tmp);
    try{await fs.rename(tmp,this.activeLinkPath);await syncDir(this.baseDir)}finally{await fs.rm(tmp,{force:true})}
  }
  async _probe(entry){
    if(!entry){await this.withdraw(this.zoneName);return}
    const res=await this.reloadAndProbe(this.zoneName,entry.serial);
    if(!res?.ok)throw Error('DAEMON_PROBE_FAILED');
  }
  async _recover({live=false}={}){
    const state=await this._read(), active=this._entry(state,state.activeRevisionId);
    try{
      // Incomplete transaction never becomes the active boot target.
      await this._swap(active);
      if(state.pending){
        if(live)await this._probe(active);
        this._event(state,{kind:'ABORTED',operationId:state.pending.operationId,revisionId:state.pending.revisionId,reason:'INTERRUPTED_SWAP'});
        state.pending=null;await this._save(state);
      }
      for(const file of await fs.readdir(this.stagedDir))await fs.rm(path.join(this.stagedDir,file),{force:true});
      await syncDir(this.stagedDir);
      return state;
    }catch(e){await this.withdraw(this.zoneName);throw e}
  }
  async reconcileBoot(){return this._locked(async()=>{const s=await this._recover();return {status:s.activeRevisionId?'VERIFIED_BOOT_FILE':'UNINITIALIZED',activeRevisionId:s.activeRevisionId,serial:this._entry(s,s.activeRevisionId)?.serial??null}})}
  async commitZone(args){return this._locked(async()=>{
    const state=await this._recover({live:true}), active=this._entry(state,state.activeRevisionId);
    return this._commit(state,active,args);
  })}
  async _commit(state,active,{zoneContent,expectedSha256,authorityReceipt}){
    const buf=Buffer.isBuffer(zoneContent)?Buffer.from(zoneContent):Buffer.from(zoneContent,'utf8');
    const digest=sha256Hex(buf), payload=this.verifyAuthority(authorityReceipt);
    if(!sha(expectedSha256)||digest!==expectedSha256||buf.length>this.maxBytes||payload.zone!==this.zoneName||payload.sha256!==digest||payload.byteLength!==buf.length)throw Error('AUTHORITY_CONTENT_MISMATCH');
    const replay=state.history.find(e=>e.kind==='STAGED'&&e.entry.operationId===payload.operationId);
    if(replay){
      if(active?.operationId===payload.operationId&&canonical(replay.entry.authorityReceipt)===canonical(authorityReceipt)){await this._probe(active);return {status:'ALREADY_COMMITTED',revision:active}}
      throw Error('AUTHORITY_OPERATION_REPLAY');
    }
    if(payload.priorRevisionId!==state.activeRevisionId)throw Error('ZONE_PRIOR_REVISION_MISMATCH');
    if(active&&!isSerialGreater(payload.serial,active.serial))throw Error('SOA_SERIAL_STALE_OR_AMBIGUOUS');
    if(payload.operation==='ROLLBACK_SERIAL_BUMP'){
      const target=this._entry(state,payload.restoredFromRevisionId);
      const retained=await this._verified(target);
      if(!active||payload.serial!==((active.serial+1)>>>0)||!Buffer.from(rewriteSoaSerial(retained.toString('utf8'),payload.serial)).equals(buf))throw Error('ROLLBACK_BYTES_OR_SERIAL_MISMATCH');
    }else if(payload.restoredFromRevisionId!==null)throw Error('UNEXPECTED_ROLLBACK_TARGET');
    const staged=path.join(this.stagedDir,digest+'.zone');
    await writeAtomicFile(staged,buf);
    try{
      const check=await this.validateZone(staged,this.zoneName);
      if(!check?.ok||serial(check.serial)!==payload.serial||!(await fs.readFile(staged)).equals(buf))throw Error('STAGED_ZONE_VALIDATION_FAILED');
      const entry={revisionId:fullId(payload.serial,digest),operationId:payload.operationId,serial:payload.serial,sha256:digest,byteLength:buf.length,priorRevisionId:state.activeRevisionId,authorityReceipt};
      await immutable(path.join(this.revisionsDir,filename(entry)),buf);
      await immutable(path.join(this.revisionsDir,entry.revisionId+'.'+payload.operationId+'.receipt.json'),Buffer.from(canonical(entry)+'\n'));
      state.pending=entry;this._event(state,{kind:'STAGED',entry});await this._save(state);
      try{await this._swap(entry);await this._probe(entry)}
      catch(e){
        // Retain rejected candidate in append-only lineage. Never claim recovery
        // if the previous revision could not actually be reloaded and probed.
        try{await this._swap(active);await this._probe(active)}catch(err){await this.withdraw(this.zoneName);throw err}
        this._event(state,{kind:'ABORTED',operationId:entry.operationId,revisionId:entry.revisionId,reason:'RELOAD_FAILED'});
        state.pending=null;await this._save(state);throw e;
      }
      this._event(state,{kind:'COMMITTED',operationId:entry.operationId,revisionId:entry.revisionId});
      state.pending=null;state.activeRevisionId=entry.revisionId;await this._save(state);
      return {status:'COMMITTED',revision:entry};
    } finally {await fs.rm(staged,{force:true});await syncDir(this.stagedDir)}
  }
  async rollbackTo({targetRevisionId,authorityReceipt}){
    return this._locked(async()=>{
      const state=await this._recover({live:true}),active=this._entry(state,state.activeRevisionId);
      if(!active)throw Error('ROLLBACK_REQUIRES_ACTIVE_REVISION');
      const target=this._entry(state,targetRevisionId),bytes=await this._verified(target);
      const next=(active.serial+1)>>>0;
      const candidate=rewriteSoaSerial(bytes.toString('utf8'),next);
      if(authorityReceipt.operation!=='ROLLBACK_SERIAL_BUMP'||authorityReceipt.restoredFromRevisionId!==targetRevisionId)throw Error('ROLLBACK_AUTHORITY_REQUIRED');
      return this._commit(state,active,{zoneContent:candidate,expectedSha256:sha256Hex(candidate),authorityReceipt});
    });
  }
}
// Only explicit, one-line canonical SOA source is accepted for restoration.
// Do not rewrite comments, TXT strings or $INCLUDE content.
export function rewriteSoaSerial(zoneText,nextSerial){
  serial(nextSerial);
  const re=/^([^;\s][^\n]*?\s+IN\s+SOA\s+\S+\s+\S+\s+)(\d+)(\s+\d+\s+\d+\s+\d+\s+\d+\s*)$/gim;
  const matches=[...zoneText.matchAll(re)];
  if(matches.length!==1)throw Error('CANONICAL_SOA_REQUIRED_FOR_ROLLBACK');
  return zoneText.replace(re,(_m,prefix,_old,suffix)=>prefix+nextSerial+suffix);
}
