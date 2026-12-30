import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import {ZoneLineageManager,canonical,sha256Hex,isSerialGreater,rewriteSoaSerial} from './zone-lineage-manager.mjs';
import {parseCanonicalZone,parseSOAProbe} from './dns-daemon-adapters.mjs';
import {PeerZoneReplicator,signReplicationEnvelope} from './peer-zone-replicator.mjs';
const zone='authority-fixture.invalid', nameservers=['ns1.'+zone+'.','ns2.'+zone+'.'];
const {privateKey,publicKey}=crypto.generateKeyPairSync('ec',{namedCurve:'prime256v1'});
const pub=publicKey.export({format:'pem',type:'spki'});
const text=(serial,ip='192.0.2.10')=>[
  zone+'. 300 IN SOA '+nameservers[0]+' hostmaster.'+zone+'. '+serial+' 3600 600 1209600 300',
  ...nameservers.map(n=>zone+'. 300 IN NS '+n),
  nameservers[0]+' 300 IN A 192.0.2.1',nameservers[1]+' 300 IN A 192.0.2.2',
  zone+'. 300 IN A '+ip,zone+'. 300 IN MX 10 mail.'+zone+'.',
  'mail.'+zone+'. 300 IN A 192.0.2.3','www.'+zone+'. 300 IN CNAME '+zone+'.',
  zone+'. 300 IN TXT "v=spf1 -all"',nameservers[1]+' 300 IN AAAA 2001:db8::2'
].join('\n')+'\n';
function receipt(body,serial,prior=null,operation='COMMIT',restoredFromRevisionId=null,operationId=crypto.randomUUID()){
 const p={schema:'kex.dns.authority-receipt.v1',operationId,actor:'test-owner',zone,sha256:sha256Hex(body),byteLength:Buffer.byteLength(body),serial,priorRevisionId:prior,operation,restoredFromRevisionId};
 return {...p,signature:crypto.sign('sha256',Buffer.from(canonical(p)),privateKey).toString('base64')};
}
function fixture(dir,failSerial=null){
 let live=null,withdrawn=false;
 const manager=new ZoneLineageManager({zoneName:zone,baseDir:dir,authorityPublicKey:pub,
  validateZone:async f=>parseCanonicalZone(await fs.readFile(f,'utf8'),zone,{requiredNameservers:nameservers}),
  reloadAndProbe:async(_z,expected)=>{const actual=parseCanonicalZone(await fs.readFile(path.join(dir,'active.zone'),'utf8'),zone,{requiredNameservers:nameservers}).serial; if(expected===failSerial)return {ok:false};live=actual;return {ok:actual===expected}},
  withdraw:async()=>{withdrawn=true;live=null}
 });
 return {manager,get live(){return live},get withdrawn(){return withdrawn}};
}
const apply=(m,body,r)=>m.commitZone({zoneContent:body,expectedSha256:sha256Hex(body),authorityReceipt:r});
const setup=async t=>{const dir=await fs.mkdtemp(path.join(os.tmpdir(),'kex-lineage-'));t.after(()=>fs.rm(dir,{force:true,recursive:true}));return dir};
test('RFC1982 wrap and half-range refusal',()=>{
 assert(isSerialGreater(0,0xffffffff));assert(!isSerialGreater(5,5));assert(!isSerialGreater(0x80000000,0));assert.throws(()=>isSerialGreater(-1,0));
});
test('commit, idempotence, tamper and missing glue rejection, durable rollback with bumped serial',async t=>{
 const dir=await setup(t),f=fixture(dir),m=f.manager;
 const a=text(10),r1=receipt(a,10),one=(await apply(m,a,r1)).revision;
 assert.equal(f.live,10);assert.equal((await apply(m,a,r1)).status,'ALREADY_COMMITTED');
 const b=text(11,'192.0.2.11'),r2=receipt(b,11,one.revisionId);
 await assert.rejects(()=>apply(m,b,{...r2,actor:'untrusted'}),/SIGNATURE/);
 await assert.rejects(()=>apply(m,b,receipt(b,11,null)),/PRIOR/);
 const invalid=b.replace(nameservers[1]+' 300 IN A 192.0.2.2\n','').replace(nameservers[1]+' 300 IN AAAA 2001:db8::2\n','');
 await assert.rejects(()=>apply(m,invalid,receipt(invalid,11,one.revisionId)),/GLUE/);
 const two=(await apply(m,b,r2)).revision;
 await assert.rejects(()=>apply(m,a,r1),/REPLAY/);
 const rollback=rewriteSoaSerial(a,12),rr=receipt(rollback,12,two.revisionId,'ROLLBACK_SERIAL_BUMP',one.revisionId);
 assert.equal((await m.rollbackTo({targetRevisionId:one.revisionId,authorityReceipt:rr})).revision.serial,12);
 assert.equal(await fs.readFile(path.join(dir,'active.zone'),'utf8'),rollback);
 assert.equal((await m.readLineage()).history.length,6);
 await fs.unlink(path.join(dir,'active.zone'));assert.equal((await fixture(dir).manager.reconcileBoot()).serial,12);
});
test('reload failure restores previous verified revision and preserves failed event',async t=>{
 const dir=await setup(t),f=fixture(dir,11),m=f.manager,a=text(10),b=text(11);
 const one=(await apply(m,a,receipt(a,10))).revision;
 await assert.rejects(()=>apply(m,b,receipt(b,11,one.revisionId)),/DAEMON_PROBE_FAILED/);
 assert.equal(await fs.readFile(path.join(dir,'active.zone'),'utf8'),a);
 assert.equal(f.live,10);const state=await m.readLineage();assert.equal(state.history.at(-1).kind,'ABORTED');assert.equal(state.activeRevisionId,one.revisionId);
});
test('first reload failure withdraws service and leaves lineage uninitialized',async t=>{
 const dir=await setup(t),f=fixture(dir,10),m=f.manager,a=text(10);
 await assert.rejects(()=>apply(m,a,receipt(a,10)),/DAEMON_PROBE_FAILED/);
 assert(f.withdrawn);assert.equal((await m.readLineage()).activeRevisionId,null);
 await assert.rejects(()=>fs.lstat(path.join(dir,'active.zone')),/ENOENT/);
});
test('cold boot aborts interrupted swap, preserves artifact and detects corrupt committed bytes',async t=>{
 const dir=await setup(t),m=fixture(dir).manager,a=text(10),b=text(11);
 const one=(await apply(m,a,receipt(a,10))).revision;
 const two=(await apply(m,b,receipt(b,11,one.revisionId))).revision;
 // Reproduce crash after durable STAGED + pointer swap and before COMMITTED.
 const p=path.join(dir,'lineage.json'),state=JSON.parse(await fs.readFile(p,'utf8'));
 state.history.pop();state.activeRevisionId=one.revisionId;state.pending=two;await fs.writeFile(p,canonical(state)+'\n');
 const fresh=fixture(dir);assert.equal((await fresh.manager.reconcileBoot()).serial,10);
 assert.equal(await fs.readFile(path.join(dir,'active.zone'),'utf8'),a);
 assert.equal((await fresh.manager.readLineage()).history.at(-1).kind,'ABORTED');
 const retained=path.join(dir,'revisions',one.revisionId+'.zone');
 await fs.chmod(retained,0o600);await fs.writeFile(retained,'corrupt');
 await assert.rejects(()=>fresh.manager.reconcileBoot(),/CORRUPT/);assert(fresh.withdrawn);
});
test('separate peer files, authenticated replication, replay and stale epoch rejection',async t=>{
 const dir=await setup(t),a=fixture(path.join(dir,'a')),b=fixture(path.join(dir,'b')),secret=crypto.randomBytes(32);
 const primary=new PeerZoneReplicator({lineageManager:b.manager,localIdentity:'ns2',peerIdentity:'ns1',wireSecret:secret});
 const body=text(10),r=receipt(body,10),packet={zoneName:zone,zoneContent:body,sha256:sha256Hex(body),authorityReceipt:r};
 await apply(a.manager,body,r);
 const now=Date.now(),env=signReplicationEnvelope(packet,secret,{sender:'ns1',receiver:'ns2',now});
 assert.equal((await primary.ingestWirePush(env,{now})).status,'COMMITTED');
 assert.equal((await primary.ingestWirePush(env,{now})).status,'ALREADY_COMMITTED');
 await assert.rejects(()=>primary.ingestWirePush({...env,payload:{...packet,zoneContent:'bad'}},{now}),/BADSIG/);
 await assert.rejects(()=>primary.ingestWirePush({...env,receiver:'ns3'},{now}),/INVALID/);
 await assert.rejects(()=>primary.ingestWirePush(env,{now:now+31000}),/BADTIME/);
 assert.equal(await fs.readFile(path.join(dir,'a','active.zone'),'utf8'),await fs.readFile(path.join(dir,'b','active.zone'),'utf8'));
});
test('SOA probe binds answer owner, AA, no RA, exact serial',()=>{
 const response=';; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n;; flags: qr aa; QUERY: 1, ANSWER: 1\n;; ANSWER SECTION:\n'+text(10).split('\n')[0]+'\n;; Query time: 1 msec';
 assert(parseSOAProbe(response,zone,10));assert(!parseSOAProbe(response,zone,11));assert(!parseSOAProbe(response.replace('qr aa','qr aa ra'),zone,10));assert(!parseSOAProbe(response,'other.invalid',10));
});
test('concurrent managers serialize independent file handles and reject divergent same-head mutations',async t=>{
 const dir=await setup(t),a=fixture(dir),b=fixture(dir),base=text(10);
 const root=(await apply(a.manager,base,receipt(base,10))).revision;
 const one=text(11,'192.0.2.11'),two=text(11,'192.0.2.12');
 const results=await Promise.allSettled([apply(a.manager,one,receipt(one,11,root.revisionId)),apply(b.manager,two,receipt(two,11,root.revisionId))]);
 assert.equal(results.filter(x=>x.status==='fulfilled').length,1);
 assert.equal(results.filter(x=>x.status==='rejected'&&/PRIOR/.test(x.reason.message)).length,1);
 assert.equal((await a.manager.readLineage()).history.filter(e=>e.kind==='COMMITTED').length,2);
});
