#!/usr/bin/env python3
"""ServerSpace transport only: forward DNS unchanged to native KEX authority.

A connected UDP socket per transaction and TCP framing over the explicitly
bound tunnel source preserve the edge return path. No DNS records or authority
are generated here. No firewall or system routing changes are performed.
"""
import argparse
import asyncio
import base64
import binascii
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess

ROLES = {'ns1': ('wg10', 51820), 'ns2': ('wg20', 51821)}

@dataclass(frozen=True)
class EdgeConfig:
    listen: str
    port: int
    upstream: str
    upstream_port: int
    source: str
    timeout: float = 5
    max_pending: int = 256

def ipv4(value):
    ip = ipaddress.IPv4Address(value)
    if ip.is_unspecified or ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_reserved:
        raise ValueError('CONCRETE_IPV4_REQUIRED')
    return ip

def tunnel(value):
    ip = ipv4(value)
    allowed = ('100.64.0.0/10', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')
    if not any(ip in ipaddress.IPv4Network(net) for net in allowed):
        raise ValueError('PRIVATE_TUNNEL_IPV4_REQUIRED')
    return ip

def key(value):
    try:
        if len(base64.b64decode(value, validate=True)) != 32: raise ValueError()
    except (TypeError, ValueError, binascii.Error):
        raise ValueError('WIREGUARD_KEY_INVALID') from None
    return value

def profile_config(p):
    if set(p) != {'role','public_ipv4','listen_ipv4','edge_tunnel_ipv4','authority_tunnel_ipv4','edge_public_key','workstation_public_key'}:
        raise ValueError('EDGE_PROFILE_FIELDS_INVALID')
    if p['role'] not in ROLES: raise ValueError('UNKNOWN_EDGE_ROLE')
    public = ipv4(p['public_ipv4'])
    if not public.is_global: raise ValueError('PUBLIC_INGRESS_IPV4_REQUIRED')
    listen = ipv4(p['listen_ipv4'])
    source = tunnel(p['edge_tunnel_ipv4'])
    upstream = tunnel(p['authority_tunnel_ipv4'])
    if len({listen, source, upstream}) != 3: raise ValueError('DISTINCT_INTERFACE_ADDRESSES_REQUIRED')
    if key(p['edge_public_key']) == key(p['workstation_public_key']):
        raise ValueError('DISTINCT_PEER_KEYS_REQUIRED')
    return EdgeConfig(str(listen), 53, str(upstream), 5353, str(source))

def wireguard_config(p, side, private):
    cfg = profile_config(p)
    _, port = ROLES[p['role']]
    private = key(private)
    if side == 'edge':
        return (f'[Interface]\nAddress = {cfg.source}/32\nListenPort = {port}\nPrivateKey = {private}\n'
                f'\n[Peer]\nPublicKey = {p["workstation_public_key"]}\nAllowedIPs = {cfg.upstream}/32\n')
    if side == 'workstation':
        return (f'[Interface]\nAddress = {cfg.upstream}/32\nPrivateKey = {private}\n'
                f'\n[Peer]\nPublicKey = {p["edge_public_key"]}\nAllowedIPs = {cfg.source}/32\n'
                f'Endpoint = {p["public_ipv4"]}:{port}\nPersistentKeepalive = 15\n')
    raise ValueError('UNKNOWN_TUNNEL_SIDE')

def valid_query(data):
    return 12 <= len(data) <= 65535 and not data[2] & 128

def valid_reply(query, response):
    return len(response) >= 12 and response[:2] == query[:2] and bool(response[2] & 128)

class Datagram(asyncio.DatagramProtocol):
    def __init__(self, owner):
        self.owner = owner
    def connection_made(self, transport):
        self.transport = transport
    def datagram_received(self, data, addr):
        owner = self.owner
        if not valid_query(data) or len(owner.pending) >= owner.config.max_pending: return
        task = asyncio.create_task(owner.udp(data, addr, self.transport))
        owner.pending.add(task)
        task.add_done_callback(owner.pending.discard)

class EdgeRelay:
    def __init__(self, config):
        self.config = config
        self.pending = set()
        self.connections = set()
        self.transport = None
        self.server = None
        self.port = None

    async def start(self):
        c = self.config
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: Datagram(self), local_addr=(c.listen, c.port), family=socket.AF_INET)
        self.port = self.transport.get_extra_info('sockname')[1]
        try:
            self.server = await asyncio.start_server(self.tcp, c.listen, self.port, family=socket.AF_INET)
        except BaseException:
            self.transport.close()
            self.transport = None
            raise
        return self

    async def udp(self, data, addr, transport):
        c = self.config
        loop = asyncio.get_running_loop()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as upstream:
            upstream.setblocking(False)
            try:
                upstream.bind((c.source, 0))
                await loop.sock_connect(upstream, (c.upstream, c.upstream_port))
                await asyncio.wait_for(loop.sock_sendall(upstream, data), c.timeout)
                response = await asyncio.wait_for(loop.sock_recv(upstream, 65535), c.timeout)
                if valid_reply(data, response) and not transport.is_closing(): transport.sendto(response, addr)
            except (OSError, asyncio.TimeoutError):
                return

    async def tcp(self, reader, writer):
        c = self.config
        task = asyncio.current_task()
        if len(self.connections) >= c.max_pending:
            writer.close()
            return
        self.connections.add(task)
        upstream_writer = None
        try:
            async def frame(r):
                hdr = await asyncio.wait_for(r.readexactly(2), c.timeout)
                length = struct.unpack('!H', hdr)[0]
                if length < 12: raise ValueError('SHORT_DNS_FRAME')
                return hdr, await asyncio.wait_for(r.readexactly(length), c.timeout)
            while True:
                hdr, data = await frame(reader)
                if not valid_query(data): break
                # The existing native authority accepts one DNS frame per TCP session.
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(c.upstream, c.upstream_port, local_addr=(c.source, 0)), c.timeout)
                try:
                    upstream_writer.write(hdr + data)
                    await asyncio.wait_for(upstream_writer.drain(), c.timeout)
                    hdr, response = await frame(upstream_reader)
                finally:
                    upstream_writer.close()
                    upstream_writer = None
                if not valid_reply(data, response): break
                writer.write(hdr + response)
                await asyncio.wait_for(writer.drain(), c.timeout)
        except (ValueError, OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            if upstream_writer: upstream_writer.close()
            writer.close()
            self.connections.discard(task)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        if self.transport:
            self.transport.close()
            self.transport = None
        tasks = tuple(self.pending | self.connections)
        for task in tasks: task.cancel()
        if tasks: await asyncio.gather(*tasks, return_exceptions=True)

async def serve(profile):
    config = profile_config(profile)
    # Binding the upstream source is deliberate: verify it exists before admitting ingress.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((config.source, 0))
        s.connect((config.upstream, config.upstream_port))
    edge = await EdgeRelay(config).start()
    print(json.dumps({'state':'EDGE_LISTENING', 'role':profile['role'], 'pid':os.getpid(),
                      'udp':edge.transport.get_extra_info('sockname'),
                      'tcp':edge.server.sockets[0].getsockname(),
                      'backend':[config.upstream,config.upstream_port],
                      'tunnel_source':config.source, 'public_ingress':'UNVERIFIED'}), flush=True)
    event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig,event.set)
    try: await event.wait()
    finally: await edge.close()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('profile',type=Path)
    subs = parser.add_subparsers(dest='command',required=True)
    subs.add_parser('serve')
    subs.add_parser('check')
    wg = subs.add_parser('wireguard')
    wg.add_argument('side', choices=('edge','workstation'))
    wg.add_argument('--private-key-file',type=Path,required=True)
    wg.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text())
    cfg = profile_config(profile)
    iface, port = ROLES[profile['role']]
    if args.command == 'serve': asyncio.run(serve(profile))
    elif args.command == 'check':
        print(json.dumps({'state':'PROFILE_VALIDATED','interface':iface,'wireguard_udp':port,
                          'dns_tcp_udp':cfg.port,'authority_tcp_udp':cfg.upstream_port,
                          'public_ingress':'UNVERIFIED'}))
    else:
        private = args.private_key_file.read_text().strip()
        config = wireguard_config(profile,args.side,private)
        # Bind the local private key to the exact owner-provided public identity.
        public = subprocess.run(['wg','pubkey'], input=private+'\n', text=True,
                                capture_output=True, check=True).stdout.strip()
        expected = profile['edge_public_key' if args.side == 'edge' else 'workstation_public_key']
        if public != expected: raise ValueError('LOCAL_WIREGUARD_KEY_IDENTITY_MISMATCH')
        # Never overwrite existing configuration or print private keys.
        fd = os.open(args.output, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd,'w') as f: f.write(config)
        print(json.dumps({'state':'TUNNEL_CONFIG_WRITTEN','interface':iface,'wireguard_udp':port}))
    return 0

if __name__ == '__main__': raise SystemExit(main())
