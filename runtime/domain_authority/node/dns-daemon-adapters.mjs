// Actual BIND9 adapters. Canonical zone output from named-checkzone is parsed;
// comments and line-count heuristics never count as DNS records.
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import fs from 'node:fs/promises';
import path from 'node:path';
import crypto from 'node:crypto';
const run=promisify(execFile);
const opts={timeout:15000,maxBuffer:8*1024*1024,windowsHide:true};
const fqdn=x=>x.toLowerCase().replace(/\.?$/,'.');
const safeZone=x=>typeof x==='string'&&/^[a-z0-9.-]+$/.test(x)&&!x.startsWith('-');
export function parseCanonicalZone(text,zoneName,{requiredNameservers,requiredRecords=[]}){
  const apex=fqdn(zoneName), rows=[];
  if(!Array.isArray(requiredNameservers)||new Set(requiredNameservers.map(fqdn)).size<2)throw Error('TWO_NAMESERVERS_REQUIRED');
  // named-checkzone -D emits absolute names and explicit type/class/TTL.
  for(const line of text.split(/\r?\n/)){
    if(!line.trim()||line.trim().startsWith(';'))continue;
    const match=line.match(/^(\S+)\s+(\d+)\s+IN\s+(\S+)\s+(.+)$/i);
    if(!match)throw Error('CANONICAL_RR_REQUIRED');
    const [,name,ttl,type,data]=match;const owner=fqdn(name),rrtype=type.toUpperCase();
    if(owner!==apex&&!owner.endsWith('.'+apex))throw Error('RR_OUTSIDE_ZONE');
    rows.push({name:owner,ttl:Number(ttl),type:rrtype,data:data.trim()});
  }
  const soa=rows.filter(r=>r.type==='SOA');
  if(soa.length!==1||soa[0].name!==apex)throw Error('EXACT_APEX_SOA_REQUIRED');
  const m=soa[0].data.match(/^(\S+)\s+(\S+)\s+(\d+)\s+\d+\s+\d+\s+\d+\s+\d+$/);
  if(!m||Number(m[3])>0xffffffff)throw Error('SOA_SERIAL_INVALID');
  const ns=new Set(rows.filter(r=>r.name===apex&&r.type==='NS').map(r=>fqdn(r.data)));
  if(!ns.has(fqdn(m[1])))throw Error('SOA_MNAME_NOT_AUTHORITATIVE');
  for(const name of requiredNameservers.map(fqdn)){
    if(!ns.has(name))throw Error('REQUIRED_APEX_NS_MISSING');
    if((name===apex||name.endsWith('.'+apex))&&!rows.some(r=>r.name===name&&['A','AAAA'].includes(r.type)))throw Error('REQUIRED_GLUE_MISSING');
  }
  for(const requirement of requiredRecords){
    if(!rows.some(r=>r.name===fqdn(requirement.name)&&r.type===requirement.type&&r.data===requirement.data))throw Error('BASELINE_RECORD_MISSING');
  }
  return {ok:true,serial:Number(m[3]),records:rows};
}
export function createValidateZoneAdapter({requiredNameservers,requiredRecords=[]}){
  return async (input,zone)=>{
    if(!safeZone(zone))throw Error('INVALID_ZONE');
    const output=path.join(path.dirname(input),'.canonical.'+crypto.randomUUID());
    try{
      // Reject directives which can dereference unrelated host files.
      const bytes=await fs.readFile(input,'utf8');
      if(/^\s*\$INCLUDE\b/im.test(bytes))throw Error('ZONE_INCLUDE_FORBIDDEN');
      await run('named-checkzone',['-D','-o',output,zone,input],opts);
      return parseCanonicalZone(await fs.readFile(output,'utf8'),zone,{requiredNameservers,requiredRecords});
    } finally {await fs.rm(output,{force:true})}
  }
}
export function parseSOAProbe(output,zone,expectedSerial){
  const status=output.match(/status:\s*(\w+)/)?.[1];
  const flags=output.match(/;; flags:\s*([^;]*);/)?.[1]?.split(/\s+/)??[];
  const answer=output.split(';; ANSWER SECTION:')[1]?.split(/\n;;/)[0]??'';
  const records=answer.split('\n').map(x=>x.match(/^(\S+)\s+\d+\s+IN\s+SOA\s+\S+\s+\S+\s+(\d+)\s+\d+\s+\d+\s+\d+\s+\d+\s*$/i)).filter(Boolean);
  return status==='NOERROR'&&flags.includes('qr')&&flags.includes('aa')&&!flags.includes('ra')&&!flags.includes('tc')&&records.length===1&&fqdn(records[0][1])===fqdn(zone)&&Number(records[0][2])===expectedSerial;
}
export function createReloadAndProbeAdapter({probeHost='127.0.0.1',port=53}={}){
  if(!Number.isInteger(port)||port<1||port>65535||!/^\d[\d.:]*$/.test(probeHost))throw Error('INVALID_PROBE_TARGET');
  return async (zone,expectedSerial)=>{
    if(!safeZone(zone))throw Error('INVALID_ZONE');
    await run('rndc',['reload',zone],opts);
    for(const proto of ['+notcp','+tcp']){
      const {stdout}=await run('dig',['@'+probeHost,'-p',String(port),zone,'SOA','+norecurse','+time=3','+tries=1',proto],opts);
      if(!parseSOAProbe(stdout,zone,expectedSerial))return {ok:false};
    }
    return {ok:true};
  };
}
export function createWithdrawAdapter({serviceUnit}){
  // Explicit separately scoped service only; never remove the zone or KEX history.
  if(typeof serviceUnit!=='string'||!/^kex-dns@[a-z0-9.-]+\.service$/.test(serviceUnit))throw Error('SCOPED_AUTHORITY_SERVICE_REQUIRED');
  return async ()=>{await run('systemctl',['stop',serviceUnit],opts)};
}
