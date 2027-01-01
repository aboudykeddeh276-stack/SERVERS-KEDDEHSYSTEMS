import pathlib, tempfile, sys, os, socket, struct, subprocess, json, copy, hashlib, sqlite3, unittest
from contextlib import contextmanager
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import kex_registrar_service as reg
from kex_dns import enc_name


def qualify(directory):
    p=pathlib.Path(__file__).resolve().parents[1];work=pathlib.Path(directory);work.mkdir(exist_ok=True)
    zone='replica-qualification.invalid';owner='fixture-owner-controlled';serial=2026123001
    db1=work/'authority-primary.sqlite';db2=work/'authority-secondary.sqlite'
    for db in (db1,db2):
     for suffix in ('','-wal','-shm'):
      f=pathlib.Path(str(db)+suffix)
      if f.exists():f.unlink()
    @contextmanager
    def at(db):
     original=reg.LEDGER_PATH;reg.LEDGER_PATH=db
     try:yield
     finally:reg.LEDGER_PATH=original
    checks=[]
    def check(x,condition):
     assert condition,x;checks.append(x)
    def reject(label,packet,expected,zone_arg=zone,owner_arg=owner):
     try:
      with at(db2):reg.apply_zone_snapshot(packet,expected_packet_digest=expected,expected_zone=zone_arg,expected_owner_hash=owner_arg)
     except (ValueError,sqlite3.DatabaseError,OSError) as ex:checks.append(label+' '+str(ex));return
     raise AssertionError(label+' unexpectedly admitted')
    def apply(packet):
     with at(db2):return reg.apply_zone_snapshot(packet,expected_packet_digest=packet['digest'],expected_zone=zone,expected_owner_hash=owner)
    def export(prior):
     with at(db1):return reg.export_zone_snapshot(zone,prior)
    for db in(db1,db2):
     with at(db):reg.init_registrar_db()
    with at(db1):
     reg.register_zone(zone,'ns1.'+zone,'hostmaster.'+zone,serial,owner)
     for name,typ,val,prio in [
      (zone,'NS','ns1.'+zone,None),(zone,'NS','ns2.'+zone,None),(zone,'A','192.0.2.1',None),(zone,'MX','mail.'+zone,10),(zone,'TXT','v=spf1 -all',None),
      ('ns1.'+zone,'A','192.0.2.2',None),('ns2.'+zone,'A','192.0.2.3',None),('mail.'+zone,'A','192.0.2.4',None),('www.'+zone,'CNAME',zone,None),('ns1.'+zone,'AAAA','2001:db8::2',None),('ns2.'+zone,'AAAA','2001:db8::3',None)]:
      reg.upsert_record(zone,name,typ,val,300,prio)
    first=export(None);out=apply(first);state1=out['state_digest'];check('11 exact records, first activation',len(first['payload']['state']['records'])==11 and out['status']=='APPLIED')
    check('idempotent replay',apply(first)['status']=='ALREADY_APPLIED')
    reject('wrong owner',first,first['digest'],owner_arg='not-owner')
    reject('wrong zone',first,first['digest'],zone_arg='other.invalid')
    altered=copy.deepcopy(first);altered['payload']['state']['records'][0]['ttl']=42;reject('tamper against pinned owner digest',altered,first['digest'])
    bad=copy.deepcopy(first);bad['payload']['state']['records'][0]['rrtype']='BAD';bad['digest']=reg._zone_digest(bad['payload']);reject('unsupported rrtype even if pinned',bad,bad['digest'])
    missing=copy.deepcopy(first)
    missing['payload']['state']['records']=[r for r in missing['payload']['state']['records'] if r['name']!='ns2.'+zone]
    missing['digest']=reg._zone_digest(missing['payload'])
    reject('missing in-bailiwick glue even if pinned',missing,missing['digest'])
    with at(db1):reg.upsert_record(zone,'replacement.'+zone,'A','192.0.2.5',300)
    equal=export(state1);reject('equal serial divergent content',equal,equal['digest'])
    with at(db1):reg.register_zone(zone,'ns1.'+zone,'hostmaster.'+zone,serial+1,owner)
    wrong=export('bad-prior-digest');reject('previous state mismatch',wrong,wrong['digest'])
    second=export(state1)
    with at(db2):
     with reg.transaction() as con:con.execute("CREATE TRIGGER fail_replica BEFORE INSERT ON zone_records WHEN NEW.name='replacement.replica-qualification.invalid' BEGIN SELECT RAISE(ABORT,'injected_write_failure'); END")
    reject('injected transaction failure',second,second['digest'])
    with at(db2):
     with reg.transaction() as con:
      check('rollback exact old state',reg._zone_digest(reg._read_zone_state(con,zone))==state1)
      check('rollback receipt not committed',con.execute('SELECT count(*) FROM zone_replica_receipts WHERE packet_digest=?',(second['digest'],)).fetchone()[0]==0)
      con.execute("DROP TRIGGER fail_replica")
    with at(db2):
     with reg.read_snapshot():
      check('read snapshot starts at old serial',reg.get_zone(zone)['serial']==serial)
      out2=apply(second)
      check('read snapshot does not mix new records with old serial',reg.get_zone(zone)['serial']==serial and not reg.get_records('replacement.'+zone,'A',zone))
     check('next read sees new serial and new records',reg.get_zone(zone)['serial']==serial+1 and bool(reg.get_records('replacement.'+zone,'A',zone)))
    check('retry committed new serial',out2['serial']==serial+1 and out2['status']=='APPLIED')
    reject('stale prior packet replay',first,first['digest'])
    stale=copy.deepcopy(first);stale['payload']['prior_state_digest']=out2['state_digest'];stale['digest']=reg._zone_digest(stale['payload']);reject('stale serial with current prior digest',stale,stale['digest'])
    def independent_read(db):
     env=os.environ.copy();env.update(KEX_REGISTRAR_DB=str(db),PYTHONPATH=str(p))
     code="import kex_registrar_service as r,json; print(json.dumps(r.export_zone_snapshot('replica-qualification.invalid',None)))"
     return json.loads(subprocess.check_output([sys.executable,'-c',code],env=env))['payload']['state']
    check('independent restarted process readback',independent_read(db1)==independent_read(db2))
    with sqlite3.connect(db2) as con:
     r=con.execute('SELECT packet,before_state,serial FROM zone_replica_receipts WHERE packet_digest=?',(second['digest'],)).fetchone()
     check('durable exact rollback lineage',json.loads(r[0])==second and reg._zone_digest(json.loads(r[1]))==state1 and r[2]==serial+1)
    def start(db):
     env=os.environ.copy();env.update(KEX_REGISTRAR_DB=str(db),PYTHONPATH=str(p))
     code="import kex_dns,json,sys; s=kex_dns.start_dns_mesh('127.0.0.1',0); print(json.dumps(s.listener_descriptor()),flush=True); sys.stdin.read(); s.stop()"
     pr=subprocess.Popen([sys.executable,'-c',code],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
     line=pr.stdout.readline()
     if not line: raise RuntimeError(pr.stderr.read())
     return pr,json.loads(line)
    def query(port,name,typ,tcp=False):
     packet=struct.pack('!HHHHHH',3291,0,1,0,0,0)+enc_name(name)+struct.pack('!HH',typ,1)
     if tcp:
      with socket.create_connection(('127.0.0.1',port),timeout=3) as s:
       s.sendall(struct.pack('!H',len(packet))+packet); hdr=b''
       while len(hdr)<2:
        chunk=s.recv(2-len(hdr));assert chunk,'short TCP DNS length';hdr+=chunk
       n=struct.unpack('!H',hdr)[0];buf=b''
       while len(buf)<n:
        chunk=s.recv(n-len(buf));assert chunk,'short TCP DNS body';buf+=chunk
     else:
      with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:s.settimeout(3);s.sendto(packet,('127.0.0.1',port));buf=s.recv(65535)
     flags=struct.unpack('!H',buf[2:4])[0]
     assert flags&0x0400 and not flags&15 and struct.unpack('!H',buf[6:8])[0]>0,(name,typ,flags)
     return buf
    processes=[]
    try:
     a,da=start(db1);processes.append(a);b,dd=start(db2);processes.append(b)
     check('independent original DNS processes and ports',da['pid']!=dd['pid'] and da['port']!=dd['port'])
     samples=[]
     for name,typ in [(zone,6),(zone,2),(zone,15),(zone,16),('www.'+zone,5),('ns1.'+zone,1),('ns2.'+zone,28),('replacement.'+zone,1)]:
      replies=[query(d['port'],name,typ,tcp) for d in(da,dd) for tcp in(False,True)]
      check('wire parity '+name+' '+str(typ),len(set(replies))==1);samples.append({'name':name,'rrtype':typ,'bytes':len(replies[0]),'sha256':hashlib.sha256(replies[0]).hexdigest()})
     a.stdin.close();a.wait(timeout=5);check('secondary continues after primary stops',query(dd['port'],zone,6,True)==query(dd['port'],zone,6,False))
     b.stdin.close();b.wait(timeout=5);b2,dd2=start(db2);processes.append(b2);check('secondary restart preserves authoritative serial',query(dd2['port'],zone,6,True)==query(dd2['port'],zone,6,False))
     print(json.dumps({'checks':checks,'pass':len(checks),'listeners':[da,dd,dd2],'wire':samples,'scope':'Separate persistent SQLite state and native DNS processors over local high ports only; no public ingress, transport admission or owner zone claimed'},indent=2))
    finally:
     for pr in processes:
      if pr.poll() is None:
       pr.stdin.close()
       try:pr.wait(timeout=5)
       except subprocess.TimeoutExpired:pr.terminate();pr.wait(timeout=5)
      for stream in (pr.stdin,pr.stdout,pr.stderr):
       if stream is not None and not stream.closed:stream.close()

class ZoneReplicaQualification(unittest.TestCase):
    def test_independent_authorities_and_rollback(self):
        with tempfile.TemporaryDirectory(prefix='kex-zone-replica-') as directory:
            qualify(directory)

if __name__ == '__main__':
    unittest.main()
