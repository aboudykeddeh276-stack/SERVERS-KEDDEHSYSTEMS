"""Regression checks for native registrar / UDP+TCP domain authority."""
import os, socket, struct, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import kex_registrar_service as registrar
from kex_dns import KexDNSServer, enc_name, enc_rdata

def query(name, typ):
    return struct.pack('!HHHHHH',0x4b45,0x0100,1,0,0,0)+enc_name(name)+struct.pack('!HH',typ,1)

def parse_name(buf, offset):
    labels=[]
    while buf[offset]:
        n=buf[offset]; offset+=1
        assert not n&0xc0
        labels.append(buf[offset:offset+n].decode('ascii'));offset+=n
    return '.'.join(labels),offset+1

def decode(buf):
    id,flags,qd,an,ns,ar=struct.unpack('!HHHHHH',buf[:12])
    assert id==0x4b45 and qd==1
    _,off=parse_name(buf,12);off+=4
    groups=[]
    for count in (an,ns,ar):
        records=[]
        for _ in range(count):
            name,off=parse_name(buf,off)
            typ,cls,ttl,n=struct.unpack('!HHIH',buf[off:off+10]);off+=10
            records.append((name,typ,buf[off:off+n]));off+=n
        groups.append(records)
    assert off==len(buf)
    return flags,*groups

class TestNativeAuthority(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.old=registrar.LEDGER_PATH
        registrar.LEDGER_PATH=Path(self.temp.name)/'authority.sqlite'
        registrar.init_registrar_db()
        registrar.register_zone('example.test','ns.example.test','hostmaster.example.test',1,'owner')
        registrar.upsert_record('example.test','example.test','NS','ns.example.test')
        registrar.upsert_record('example.test','ns.example.test','A','192.0.2.1')
        registrar.upsert_record('example.test','child.example.test','NS','ns.child.example.test')
        registrar.upsert_record('example.test','ns.child.example.test','A','192.0.2.2')
        registrar.upsert_record('example.test','ns.child.example.test','AAAA','2001:db8::2')
        registrar.upsert_record('example.test','secret.child.example.test','A','192.0.2.3')
        registrar.upsert_record('example.test','dkim.example.test','TXT','X'*410)
        self.server=KexDNSServer()
    def tearDown(self):
        self.server.stop()
        registrar.LEDGER_PATH=self.old; self.temp.cleanup()
    def test_registrar_record_contract(self):
        flags,ans,authority,additionals=decode(self.server._build_response(query('ns.example.test',1)))
        self.assertTrue(flags&0x0400);self.assertEqual(ans,[('ns.example.test',1,bytes([192,0,2,1]))])
    def test_long_txt(self):
        flags,ans,*_=decode(self.server._build_response(query('dkim.example.test',16)))
        self.assertTrue(flags&0x0400)
        raw=ans[0][2]; self.assertEqual((raw[0],raw[256]),(255,155));self.assertEqual(raw[1:256]+raw[257:],b'X'*410)
        val='💡'*100;raw=enc_rdata('TXT',val)
        off=0;out=b''
        while off<len(raw):
            n=raw[off];out+=raw[off+1:off+1+n];off+=1+n
        self.assertEqual(out,val.encode())
    def test_child_referral(self):
        for name in ('child.example.test','secret.child.example.test','missing.child.example.test'):
            flags,ans,auth,glue=decode(self.server._build_response(query(name,1)))
            self.assertEqual(flags&0x040f,0);self.assertFalse(ans)
            self.assertEqual(len(auth),1);self.assertEqual(auth[0][:2],('child.example.test',2))
            self.assertEqual([x[:2] for x in glue],[('ns.child.example.test',1),('ns.child.example.test',28)])
    def test_child_zone_separate_and_parent_ds(self):
        registrar.register_zone('child.example.test','ns.child.example.test','hostmaster.child.example.test',2,'owner')
        registrar.upsert_record('child.example.test','ns.child.example.test','A','192.0.2.99')
        flags,ans,*_=decode(self.server._build_response(query('ns.child.example.test',1)))
        self.assertTrue(flags&0x0400);self.assertEqual(ans[0][2],bytes([192,0,2,99]))
        flags,ans,auth,_=decode(self.server._build_response(query('child.example.test',43)))
        self.assertTrue(flags&0x0400);self.assertFalse(ans);self.assertEqual(auth[0][:2],('example.test',6))
        registrar.upsert_record('example.test','child.example.test','DS','12345 13 2 '+'ab'*32)
        flags,ans,auth,_=decode(self.server._build_response(query('child.example.test',43)))
        self.assertTrue(flags&0x0400);self.assertEqual(ans[0][2],struct.pack('!HBB',12345,13,2)+bytes.fromhex('ab'*32))
    def test_outside_zone_refused(self):
        flags,ans,auth,glue=decode(self.server._build_response(query('outside.test',1)))
        self.assertEqual(flags&0x040f,5);self.assertFalse(ans+auth+glue)
    def test_empty_nonterminal(self):
        registrar.upsert_record('example.test','leaf.branch.example.test','A','192.0.2.4')
        flags,ans,auth,_=decode(self.server._build_response(query('branch.example.test',1)))
        self.assertTrue(flags&0x0400);self.assertEqual(flags&15,0);self.assertFalse(ans);self.assertEqual(auth[0][:2],('example.test',6))
    def test_referral_truncation(self):
        for n in range(3,45):
            registrar.upsert_record('example.test','ns.child.example.test','A','192.0.2.'+str(n))
        full=self.server._build_response(query('child.example.test',1))
        truncated=self.server._build_response(query('child.example.test',1),max_bytes=512)
        flags,ans,auth,additional=decode(truncated)
        self.assertTrue(flags&0x0200);self.assertLessEqual(len(truncated),512)
        self.assertLess(len(additional),len(decode(full)[3]))
    def test_actual_udp_tcp(self):
        self.server=KexDNSServer('127.0.0.1',0);self.server.start()
        descriptor=self.server.listener_descriptor();port=descriptor['port']
        self.assertEqual(descriptor['bindAddress'],'127.0.0.1')
        self.assertEqual(descriptor['udp'],descriptor['tcp'])
        self.assertEqual(descriptor['public_ingress'],'UNVERIFIED')
        for name,typ in [('ns.example.test',1),('dkim.example.test',16),('child.example.test',1)]:
            msg=query(name,typ)
            with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
                s.settimeout(2);s.sendto(msg,('127.0.0.1',port));udp=s.recv(65535)
            with socket.create_connection(('127.0.0.1',port),timeout=2) as s:
                s.sendall(struct.pack('!H',len(msg))+msg);n=struct.unpack('!H',KexDNSServer._recv_exact(s,2))[0];tcp=KexDNSServer._recv_exact(s,n)
            self.assertEqual(udp,tcp);decode(udp)
if __name__=='__main__':unittest.main(verbosity=2)
