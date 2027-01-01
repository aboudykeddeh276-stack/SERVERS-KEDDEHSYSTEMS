// Owner-provided peer-zone-replicator contract, with transport identity,
// receiver binding and durable operation replay admission. This is an envelope
// adapter for the existing KEX Wire transport, not a replacement transport.
import crypto from 'node:crypto';
import {canonical,sha256Hex} from './zone-lineage-manager.mjs';
const hex=x=>typeof x==='string'&&/^[a-f0-9]{64}$/.test(x);
const identity=x=>typeof x==='string'&&/^[a-zA-Z0-9_.:-]{1,128}$/.test(x);
const exact=(v,ks)=>v&&typeof v==='object'&&!Array.isArray(v)&&Object.keys(v).sort().join(',')===ks.sort().join(',');
function secretKey(x){
  if(!Buffer.isBuffer(x)||x.length<32)throw Error('PEER_SECRET_256_BITS_REQUIRED');
  return x;
}
export function signReplicationEnvelope(payload,sharedSecret,{sender,receiver,now=Date.now()}){
  if(!identity(sender)||!identity(receiver)||sender===receiver||!Number.isSafeInteger(now))throw Error('PEER_IDENTITY_REQUIRED');
  const body={schema:'kex.dns.peer-envelope.v1',sender,receiver,timestamp:now,payload};
  return {...body,hmac:crypto.createHmac('sha256',secretKey(sharedSecret)).update(canonical(body)).digest('hex')};
}
export function verifyReplicationEnvelope(envelope,sharedSecret,{sender,receiver,now=Date.now(),maxSkewMs=30_000}){
  if(!exact(envelope,['schema','sender','receiver','timestamp','payload','hmac'])||envelope.schema!=='kex.dns.peer-envelope.v1'||envelope.sender!==sender||envelope.receiver!==receiver||!identity(sender)||!identity(receiver)||sender===receiver||!hex(envelope.hmac)||!Number.isSafeInteger(envelope.timestamp))throw Error('PEER_ENVELOPE_INVALID');
  if(!Number.isSafeInteger(now)||!Number.isSafeInteger(maxSkewMs)||maxSkewMs<=0||maxSkewMs>120_000||Math.abs(now-envelope.timestamp)>maxSkewMs)throw Error('BADTIME');
  const {hmac,...body}=envelope;
  const expected=crypto.createHmac('sha256',secretKey(sharedSecret)).update(canonical(body)).digest();
  if(!crypto.timingSafeEqual(Buffer.from(hmac,'hex'),expected))throw Error('BADSIG');
  return body.payload;
}
export class PeerZoneReplicator {
  constructor({lineageManager,localIdentity,peerIdentity,wireSecret}){
    if(!identity(localIdentity)||!identity(peerIdentity)||localIdentity===peerIdentity)throw Error('PEER_IDENTITY_REQUIRED');
    this.lineageManager=lineageManager;this.localIdentity=localIdentity;this.peerIdentity=peerIdentity;this.wireSecret=secretKey(wireSecret);
  }
  async ingestWirePush(envelope,{now=Date.now()}={}){
    const payload=verifyReplicationEnvelope(envelope,this.wireSecret,{sender:this.peerIdentity,receiver:this.localIdentity,now});
    if(!exact(payload,['zoneName','zoneContent','sha256','authorityReceipt'])||payload.zoneName!==this.lineageManager.zoneName||typeof payload.zoneContent!=='string'||!hex(payload.sha256)||sha256Hex(payload.zoneContent)!==payload.sha256)throw Error('NOTZONE_OR_CONTENT_MISMATCH');
    // Manager verifies owner signature, prior revision, serial and operation ID.
    // Peer HMAC alone is not owner authorization.
    return this.lineageManager.commitZone({zoneContent:payload.zoneContent,expectedSha256:payload.sha256,authorityReceipt:payload.authorityReceipt});
  }
}
