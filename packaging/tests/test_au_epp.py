import io
import os
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET
from foundries.R19.au_epp import *
from foundries.R19.domain_adapters import default_domain_registry

D = "keddeh.com.au"
def sample():
    return {"domain":D,"period_years":1,"registrant_contact":"fixture-contact",
            "auth_info":"fixture-not-production", "au_properties":{
                "registrantName":"Synthetic test", "registrantID":{"value":"sample","type":"ABN"},
                "eligibilityType":"Company","policyReason":1}}

class SocketBytes:
    def __init__(self,b): self.b=io.BytesIO(b)
    def recv(self,n): return self.b.read(min(n,3))

class Unit(unittest.TestCase):
    def test_fragmented_frame(self):
        data=b'<epp xmlns="urn:ietf:params:xml:ns:epp-1.0"><greeting/></epp>'
        self.assertEqual(receive(SocketBytes(frame(data))).tag,q(EPP,"epp"))
    def test_truncation_and_bad_length(self):
        for v in [struct.pack("!I",4),struct.pack("!I",MAX_FRAME+1),struct.pack("!I",10)+b"aa"]:
            with self.assertRaises(ProtocolError): receive(SocketBytes(v))
    def test_dtd(self):
        with self.assertRaises(ProtocolError): receive(SocketBytes(frame(b'<!DOCTYPE epp><epp/>')))
    def test_extension_order_and_types(self):
        _,_,a,_=build("ACQUIRE",sample()); props=a.find(q(AU,"auProperties"))
        self.assertEqual([x.tag for x in props],[q(AU,s) for s in ("registrantName","registrantID","eligibilityType","policyReason")])
        self.assertEqual(props[1].get("type"),"ABN")
        p=sample();del p["au_properties"]["policyReason"]
        with self.assertRaises(ValueError):build("ACQUIRE",p)
    def test_glue(self):
        with self.assertRaises(ValueError): build("HOST_CREATE",{"domain":D,"host":"ns1."+D,"addresses":["127.0.0.1"]})
        with self.assertRaises(ValueError): build("HOST_CREATE",{"domain":D,"host":"external.example","addresses":["1.1.1.1"]})
    def test_ds(self):
        _,_,a,_=build("DNSSEC_UPDATE",{"domain":D,"add":[{"keyTag":42,"alg":13,"digestType":2,"digest":"a"*64}]})
        self.assertIsNotNone(a.find(f"{q(SECDNS,'add')}/{q(SECDNS,'dsData')}"))
        with self.assertRaises(ValueError): build("DNSSEC_UPDATE",{"domain":D,"add":[{"keyTag":42,"alg":13,"digestType":2,"digest":"abc"}]})
    def test_domain_and_mutation_guards(self):
        config=EPPConfig("localhost","127.0.0.1","none","none","fixture","fixture")
        handler=AURegistrarHandler(config,{D},session_factory=lambda *_: self.fail("network should not be called"))
        self.assertEqual(handler("ACQUIRE",sample())["status"],"MUTATION_NOT_AUTHORIZED")
        self.assertEqual(handler("DISCOVER",{"domain":"other.com.au"})["status"],"DOMAIN_NOT_AUTHORIZED")
        self.assertEqual(default_domain_registry().invoke("adapter://registrar/epp","DISCOVER",{"domain":D})["status"],"AUTHORITY_UNBOUND")
        self.assertEqual(default_domain_registry(handler).invoke("adapter://registrar/epp","ACQUIRE",sample())["status"],"MUTATION_NOT_AUTHORIZED")
    def test_uncertain_no_retry(self):
        class Fail:
            objects={DOMAIN}; extensions={AU}
            def __enter__(self): return self
            def __exit__(self,*x):pass
            def command(self,*x): calls.append(1);raise ProtocolError("lost response")
        calls=[]
        config=EPPConfig("localhost","127.0.0.1","none","none","fixture","fixture")
        handler=AURegistrarHandler(config,{D},lambda *_:True,lambda _:Fail())
        self.assertEqual(handler("ACQUIRE",sample())["status"],"MUTATION_OUTCOME_UNKNOWN")
        self.assertEqual(calls,[1])

@unittest.skipUnless(__import__("shutil").which("openssl"),"openssl required for local mTLS test")
class Wire(unittest.TestCase):
    def test_real_tls_frames_and_transaction_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Test certificates only, CA and localhost trust remain isolated.
            p=Path(tmp);cert=p/"cert.pem";key=p/"key.pem"
            subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1","-subj","/CN=localhost","-addext","subjectAltName=DNS:localhost","-keyout",str(key),"-out",str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(cert,key);server.load_verify_locations(cafile=str(cert));server.verify_mode=ssl.CERT_REQUIRED
            listener=socket.socket();listener.bind(("127.0.0.1",0));listener.listen(1);listener.settimeout(5)
            port=listener.getsockname()[1]; seen=[];errors=[]
            def send(s,r):s.sendall(frame(ET.tostring(r,encoding="utf-8")))
            def peer():
                try:
                    raw,_=listener.accept()
                    with server.wrap_socket(raw,server_side=True) as s:
                        r=ET.Element(q(EPP,"epp"));g=child(r,EPP,"greeting");m=child(g,EPP,"svcMenu")
                        child(m,EPP,"version","1.0");child(m,EPP,"lang","en");child(m,EPP,"objURI",DOMAIN);send(s,r)
                        for act in ("login","check","logout"):
                            request=receive(s).find(q(EPP,"command"));seen.append(request[0].tag)
                            self.assertEqual(request[0].tag,q(EPP,act))
                            r=ET.Element(q(EPP,"epp"));resp=child(r,EPP,"response");child(resp,EPP,"result",code="1500" if act=="logout" else "1000")
                            if act=="check":
                                res=child(resp,EPP,"resData");chk=child(res,DOMAIN,"chkData");cd=child(chk,DOMAIN,"cd");child(cd,DOMAIN,"name",D,avail="1")
                            tr=child(resp,EPP,"trID");child(tr,EPP,"clTRID",request.findtext(q(EPP,"clTRID")));child(tr,EPP,"svTRID","TEST-"+act)
                            send(s,r)
                except BaseException as e: errors.append(e)
                finally:listener.close()
            worker=threading.Thread(target=peer,daemon=True);worker.start()
            config=EPPConfig("localhost","127.0.0.1",str(cert),str(key),"test","test",str(cert),port,5)
            result=default_domain_registry(AURegistrarHandler(config,{D})).invoke("adapter://registrar/epp","DISCOVER",{"domain":D})
            worker.join(7)
            self.assertEqual(errors,[])
            self.assertFalse(worker.is_alive())
            self.assertEqual(result["status"],"REGISTRY_ACCEPTED")
            self.assertTrue(result["available"])
            self.assertEqual(result["registry_transaction_id"],"TEST-check")
            self.assertEqual(len(seen),3)

if __name__=="__main__":unittest.main()
