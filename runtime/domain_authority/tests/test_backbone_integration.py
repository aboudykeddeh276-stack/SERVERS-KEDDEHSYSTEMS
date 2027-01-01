"""Exercise the existing native backbone entry point against temporary state."""
import json,os,secrets,socket,struct,subprocess,sys,tempfile,time,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_authority import query,decode
def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0));return s.getsockname()[1]
class BackboneIntegration(unittest.TestCase):
    def test_native_backbone_binding_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp); dns=free_port(); mesh=free_port()
            while dns==mesh:mesh=free_port()
            env={**os.environ,'KEX_REGISTRAR_DB':str(p/'registrar.sqlite'),'KEX_BACKBONE_STATE':str(p/'state'),
                 'KEX_DNS_BIND':'127.0.0.1','KEX_DNS_PORT':str(dns),'KEX_MESH_BIND':'127.0.0.1','KEX_MESH_PORT':str(mesh),
                 'KEX_AUTHORITY_IPV4':'127.0.0.1','KEX_NODE_ID':'qualification','KEX_MESH_SECRET':secrets.token_hex(32),
                 'KEX_MESH_PEERS':'','KEX_MESH_TLS_CERT':'','KEX_MESH_TLS_KEY':'','KEX_MESH_TLS_CA':''}
            entry=Path(__file__).resolve().parents[2]/'backbone'/'keddeh_mesh_backbone.py'
            proc=subprocess.Popen([sys.executable,str(entry)],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=env)
            try:
                log=p/'state'/'backbone_receipts.jsonl';deadline=time.monotonic()+8
                while time.monotonic()<deadline:
                    if proc.poll() is not None:self.fail('native process exited before ready')
                    if log.exists() and '"event":"BACKBONE_READY"' in log.read_text():break
                    time.sleep(.05)
                else:self.fail('BACKBONE_NOT_READY')
                rows=[json.loads(line) for line in log.read_text().splitlines()]
                listener=next(row['listener'] for row in rows if row['event']=='DNS_LISTENING')
                self.assertEqual(listener['pid'],proc.pid);self.assertEqual(listener['port'],dns)
                self.assertEqual(listener['udp'],listener['tcp']);self.assertEqual(listener['public_ingress'],'UNVERIFIED')
                msg=query('qualification.keddeh.systems',1)
                with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
                    s.settimeout(2);s.sendto(msg,('127.0.0.1',dns));u=s.recv(4096)
                with socket.create_connection(('127.0.0.1',dns),timeout=2) as s:
                    s.sendall(struct.pack('!H',len(msg))+msg)
                    def exact(n):
                        b=b''
                        while len(b)<n:
                            part=s.recv(n-len(b))
                            if not part:raise EOFError
                            b+=part
                        return b
                    t=exact(struct.unpack('!H',exact(2))[0])
                self.assertEqual(u,t); flags,ans,_,_=decode(u)
                self.assertTrue(flags&0x0400);self.assertEqual(ans[0][2],b'\x7f\x00\x00\x01')
                print(json.dumps({'native_process_pid':proc.pid,'listener':listener,'udp_tcp':'AUTHORITATIVE_MATCH'}))
            finally:
                if proc.poll() is None:proc.terminate()
                proc.communicate(timeout=10)
                self.assertEqual(proc.returncode,0)
if __name__=='__main__':unittest.main(verbosity=2)
