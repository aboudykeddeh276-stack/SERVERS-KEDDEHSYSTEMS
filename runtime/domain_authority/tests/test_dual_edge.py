"""Exercise two real UDP/TCP relay listeners against the existing native authority."""
import asyncio
import json
import os
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'deploy'))
from keddeh_dns_edge import EdgeConfig, EdgeRelay, profile_config, wireguard_config
from test_authority import query, decode

def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]

class DualEdge(unittest.IsolatedAsyncioTestCase):
    async def test_native_udp_tcp_and_ingress_failover(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            dns, mesh = free_port(), free_port()
            env = {**os.environ, 'KEX_REGISTRAR_DB': str(p/'registrar.sqlite'),
                   'KEX_BACKBONE_STATE': str(p/'state'), 'KEX_DNS_BIND': '127.0.0.1',
                   'KEX_DNS_ADDITIONAL_BINDS': '127.0.0.2',
                   'KEX_DNS_PORT': str(dns), 'KEX_MESH_BIND': '127.0.0.1',
                   'KEX_MESH_PORT': str(mesh), 'KEX_AUTHORITY_IPV4': '127.0.0.1',
                   'KEX_NODE_ID': 'edge-qualification', 'KEX_MESH_SECRET': secrets.token_hex(32),
                   'KEX_MESH_PEERS': '', 'KEX_MESH_TLS_CERT': '', 'KEX_MESH_TLS_KEY': '', 'KEX_MESH_TLS_CA': ''}
            proc = subprocess.Popen([sys.executable, str(ROOT/'runtime/backbone/keddeh_mesh_backbone.py')],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            edges = []
            try:
                log = p/'state'/'backbone_receipts.jsonl'
                for _ in range(160):
                    if proc.poll() is not None: self.fail('native authority exited')
                    if log.exists() and '"event":"BACKBONE_READY"' in log.read_text(): break
                    await asyncio.sleep(.05)
                else: self.fail('native authority not ready')
                receipts = [json.loads(l) for l in log.read_text().splitlines()]
                self.assertEqual({r['listener']['bindAddress'] for r in receipts if r['event']=='DNS_LISTENING'},
                                 {'127.0.0.1','127.0.0.2'})
                for address in ('127.0.0.1','127.0.0.2'):
                    edge = EdgeRelay(EdgeConfig('127.0.0.1', 0, address, dns, '127.0.0.1', 1.0, 16))
                    await edge.start()
                    edges.append(edge)
                msg = query('edge-qualification.keddeh.systems', 1)
                def probe(port, tcp):
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as s:
                        s.settimeout(2); s.connect(('127.0.0.1',port))
                        if not tcp: s.send(msg); return s.recv(4096)
                        s.sendall(struct.pack('!H',len(msg))+msg)
                        with s.makefile('rb') as f:
                            first = f.read(struct.unpack('!H', f.read(2))[0])
                            if port != dns:
                                s.sendall(struct.pack('!H',len(msg))+msg)
                                self.assertEqual(f.read(struct.unpack('!H', f.read(2))[0]), first)
                            return first
                expected = await asyncio.to_thread(probe, dns, False)
                for edge in edges:
                    for tcp in (False, True):
                        self.assertEqual(await asyncio.to_thread(probe, edge.port, tcp), expected)
                await edges[0].close()
                for tcp in (False, True):
                    self.assertEqual(await asyncio.to_thread(probe, edges[1].port, tcp), expected)
                flags, ans, _, _ = decode(expected)
                self.assertTrue(flags & 0x0400); self.assertEqual(ans[0][2], b'\x7f\x00\x00\x01')
            finally:
                for edge in edges: await edge.close()
                if proc.poll() is None: proc.terminate()
                proc.communicate(timeout=10)

class Profile(unittest.TestCase):
    def setUp(self):
        import base64
        self.a = base64.b64encode(b'a'*32).decode()
        self.b = base64.b64encode(b'b'*32).decode()
        self.private = base64.b64encode(b'c'*32).decode()
        self.p = {'role':'ns2', 'public_ipv4':'8.8.4.4', 'listen_ipv4':'10.2.3.4',
                  'edge_tunnel_ipv4':'100.64.20.1','authority_tunnel_ipv4':'100.64.20.2',
                  'edge_public_key':self.a,'workstation_public_key':self.b}
    def test_ns2_port_is_consistent_both_ends(self):
        edge = wireguard_config(self.p, 'edge', self.private)
        workstation = wireguard_config(self.p, 'workstation', self.private)
        self.assertIn('ListenPort = 51821', edge)
        self.assertIn('Endpoint = 8.8.4.4:51821', workstation)
        self.assertIn('AllowedIPs = 100.64.20.2/32', edge)
        self.assertIn('AllowedIPs = 100.64.20.1/32', workstation)
        self.assertEqual(profile_config(self.p).upstream_port, 5353)
    def test_documentation_public_ip_refused(self):
        self.p['public_ipv4'] = '203.0.113.11'
        with self.assertRaises(ValueError): profile_config(self.p)
    def test_no_wildcard_or_public_authority_target(self):
        for field,value in [('listen_ipv4','0.0.0.0'),('authority_tunnel_ipv4','8.8.8.8')]:
            q = {**self.p,field:value}
            with self.assertRaises(ValueError): profile_config(q)
    def test_extra_secret_fields_rejected(self):
        self.p['private_key'] = self.private
        with self.assertRaises(ValueError): profile_config(self.p)
    def test_tunnel_addresses_must_be_distinct(self):
        self.p['authority_tunnel_ipv4'] = self.p['edge_tunnel_ipv4']
        with self.assertRaises(ValueError): profile_config(self.p)

if __name__ == '__main__': unittest.main()
