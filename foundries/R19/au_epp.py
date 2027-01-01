"""KEDDEH R19 AU registry wire boundary, Architect A. Keddeh.

RFC 5730--5734, 5910; auDA RSD §7; Afilias RTK 0.6.15 auext-1.3.
The caller supplies authenticated registrar context. No local zone or fixture
can confer registry authority. No automatic retry after uncertain mutations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import ipaddress
import re
import socket
import ssl
import struct
import uuid
import xml.etree.ElementTree as ET
from typing import Callable, Mapping

EPP = "urn:ietf:params:xml:ns:epp-1.0"
DOMAIN = "urn:ietf:params:xml:ns:domain-1.0"
HOST = "urn:ietf:params:xml:ns:host-1.0"
CONTACT = "urn:ietf:params:xml:ns:contact-1.0"
AU = "urn:X-au:params:xml:ns:auext-1.3"
SECDNS = "urn:ietf:params:xml:ns:secDNS-1.1"
MAX_FRAME = 1024 * 1024
for prefix, namespace in (("", EPP), ("domain", DOMAIN), ("host", HOST),
                          ("contact", CONTACT), ("auext", AU), ("secDNS", SECDNS)):
    ET.register_namespace(prefix, namespace)


class ProtocolError(Exception):
    pass


def q(ns, tag):
    return f"{{{ns}}}{tag}"


def child(parent, ns, tag, value=None, **attrib):
    node = ET.SubElement(parent, q(ns, tag), attrib)
    if value is not None:
        node.text = str(value)
    return node


def fqdn(value):
    if not isinstance(value, str):
        raise ValueError("domain required")
    name = value.rstrip(".").lower().encode("idna").decode("ascii")
    labels = name.split(".")
    if len(name) > 253 or len(labels) < 2 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x) for x in labels
    ):
        raise ValueError("invalid DNS name")
    return name


def required(mapping, key):
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} required")
    return value


def frame(xml: bytes) -> bytes:
    if not 0 < len(xml) <= MAX_FRAME - 4:
        raise ProtocolError("invalid frame length")
    return struct.pack("!I", len(xml) + 4) + xml


def read_exact(stream, count):
    result = bytearray()
    while len(result) < count:
        part = stream.recv(count-len(result))
        if not part:
            raise ProtocolError("truncated EPP frame")
        result.extend(part)
    return bytes(result)


def receive(stream):
    size = struct.unpack("!I", read_exact(stream, 4))[0]
    if size <= 4 or size > MAX_FRAME:
        raise ProtocolError("EPP frame bound violated")
    raw = read_exact(stream, size - 4)
    # Disallow DTD/entity declarations even if a peer is authenticated.
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)", raw, re.I) or b"\x00" in raw:
        raise ProtocolError("disallowed XML declaration")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise ProtocolError("invalid peer XML") from None
    if root.tag != q(EPP, "epp"):
        raise ProtocolError("unexpected root namespace")
    return root


@dataclass(frozen=True)
class EPPConfig:
    endpoint: str
    source_ip: str
    client_certificate: str
    client_key: str
    username: str
    password: str = field(repr=False)
    ca_file: str | None = None
    port: int = 700
    timeout: float = 10.0

    def __post_init__(self):
        if not all((self.endpoint, self.source_ip, self.client_certificate,
                    self.client_key, self.username, self.password)):
            raise ValueError("complete registrar configuration required")
        ipaddress.ip_address(self.source_ip)
        if not 1 <= self.port <= 65535 or not 0 < self.timeout <= 30:
            raise ValueError("invalid port or timeout")


class EPPSession:
    def __init__(self, config: EPPConfig):
        self.config = config
        self.stream = None
        self.objects = set()
        self.extensions = set()

    def __enter__(self):
        c = self.config
        ctx = ssl.create_default_context(cafile=c.ca_file)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(c.client_certificate, c.client_key)
        sock = socket.create_connection((c.endpoint, c.port), c.timeout,
                                        source_address=(c.source_ip, 0))
        try:
            self.stream = ctx.wrap_socket(sock, server_hostname=c.endpoint)
            self.stream.settimeout(c.timeout)
            greeting = receive(self.stream).find(q(EPP, "greeting"))
            if greeting is None:
                raise ProtocolError("missing registry greeting")
            menu = greeting.find(q(EPP, "svcMenu"))
            if menu is None or "1.0" not in {x.text for x in menu.findall(q(EPP, "version"))}:
                raise ProtocolError("EPP 1.0 not advertised")
            if "en" not in {x.text for x in menu.findall(q(EPP, "lang"))}:
                raise ProtocolError("English EPP not advertised")
            self.objects = {x.text for x in menu.findall(q(EPP, "objURI"))}
            self.extensions = {x.text for x in menu.findall(f"{q(EPP,'svcExtension')}/{q(EPP,'extURI')}")}
            if DOMAIN not in self.objects:
                raise ProtocolError("domain mapping not advertised")
            login = ET.Element(q(EPP, "login"))
            child(login,EPP,"clID",c.username)
            child(login,EPP,"pw",c.password)
            opts=child(login,EPP,"options")
            child(opts,EPP,"version","1.0"); child(opts,EPP,"lang","en")
            svc=child(login,EPP,"svcs")
            for uri in (DOMAIN,HOST,CONTACT):
                if uri in self.objects: child(svc,EPP,"objURI",uri)
            admitted=self.extensions & {AU, SECDNS}
            if admitted:
                ext=child(svc,EPP,"svcExtension")
                for uri in sorted(admitted): child(ext,EPP,"extURI",uri)
            receipt,_ = self.command(login)
            if receipt["codes"] != [1000]:
                raise ProtocolError("EPP login not accepted")
            return self
        except BaseException:
            (self.stream or sock).close()
            self.stream=None
            raise

    def __exit__(self, *args):
        if self.stream:
            try:
                self.command(ET.Element(q(EPP,"logout")))
            except (OSError, ProtocolError):
                pass
            finally:
                self.stream.close()
                self.stream=None

    def command(self, action, extension=None):
        tid="KEX-"+uuid.uuid4().hex
        root=ET.Element(q(EPP,"epp")); cmd=child(root,EPP,"command")
        cmd.append(action)
        if extension is not None:
            ext=child(cmd,EPP,"extension"); ext.append(extension)
        child(cmd,EPP,"clTRID",tid)
        self.stream.sendall(frame(ET.tostring(root,encoding="utf-8",xml_declaration=True)))
        response=receive(self.stream).find(q(EPP,"response"))
        if response is None:
            raise ProtocolError("missing EPP response")
        tr=response.find(q(EPP,"trID"))
        if tr is None or tr.findtext(q(EPP,"clTRID")) != tid:
            raise ProtocolError("EPP transaction mismatch")
        sv=tr.findtext(q(EPP,"svTRID"))
        if not sv:
            raise ProtocolError("missing server transaction ID")
        try:
            codes=[int(r.attrib["code"]) for r in response.findall(q(EPP,"result"))]
        except (ValueError, KeyError):
            raise ProtocolError("invalid EPP result code") from None
        if not codes:
            raise ProtocolError("missing EPP result")
        return {"client_transaction_id":tid,"registry_transaction_id":sv,"codes":codes},response


def domain_action(action, domain):
    wrapper=ET.Element(q(EPP,action)); obj=child(wrapper,DOMAIN,action)
    child(obj,DOMAIN,"name",domain)
    return wrapper,obj


def host_objects(parent, names):
    if not isinstance(names,list) or len(names)<2 or len(set(map(fqdn,names))) != len(names):
        raise ValueError("at least two distinct nameservers required")
    ns=child(parent,DOMAIN,"ns")
    for name in names: child(ns,DOMAIN,"hostObj",fqdn(name))


def period(parent, value):
    if type(value) is not int or not 1 <= value <= 10:
        raise ValueError("explicit period of 1--10 years required; registry policy governs acceptance")
    child(parent,DOMAIN,"period",value,unit="y")


def auth(parent, p):
    node=child(parent,DOMAIN,"authInfo")
    child(node,DOMAIN,"pw",required(p,"auth_info"))


def build(capability, p):
    domain=fqdn(required(p,"domain"))
    if not domain.endswith(".au"):
        raise ValueError("AU adapter accepts only .au domains")
    extension=None
    required_obj=DOMAIN
    if capability in ("DISCOVER","READBACK"):
        action,obj=domain_action("check" if capability=="DISCOVER" else "info",domain)
    elif capability=="ACQUIRE":
        action,obj=domain_action("create",domain)
        period(obj,p.get("period_years"))
        # A domain may be created first with no subordinate hosts, then host
        # objects created and delegation applied after external readiness.
        if "nameservers" in p: host_objects(obj,p["nameservers"])
        child(obj,DOMAIN,"registrant",required(p,"registrant_contact"))
        for role in ("admin","tech","billing"):
            if p.get(role): child(obj,DOMAIN,"contact",required(p,role),type=role)
        auth(obj,p)
        props=p.get("au_properties")
        if not isinstance(props,Mapping): raise ValueError("au_properties required")
        extension=ET.Element(q(AU,"create")); au=child(extension,AU,"auProperties")
        child(au,AU,"registrantName",required(props,"registrantName"))
        for key in ("registrantID","eligibilityID"):
            if key in props and not isinstance(props[key],Mapping): raise ValueError(f"{key} must have type and value")
        if "registrantID" in props:
            v=props["registrantID"]; child(au,AU,"registrantID",required(v,"value"),type=required(v,"type"))
        child(au,AU,"eligibilityType",required(props,"eligibilityType"))
        if "eligibilityName" in props: child(au,AU,"eligibilityName",required(props,"eligibilityName"))
        if "eligibilityID" in props:
            v=props["eligibilityID"]; child(au,AU,"eligibilityID",required(v,"value"),type=required(v,"type"))
        if type(props.get("policyReason")) is not int: raise ValueError("explicit policyReason integer required")
        child(au,AU,"policyReason",props["policyReason"])
    elif capability=="RENEW":
        action,obj=domain_action("renew",domain)
        child(obj,DOMAIN,"curExpDate",date.fromisoformat(required(p,"current_expiry")).isoformat())
        period(obj,p.get("period_years"))
    elif capability=="TRANSFER":
        action,obj=domain_action("transfer",domain)
        action.set("op","request")
        if "period_years" in p: period(obj,p["period_years"])
        auth(obj,p)
    elif capability=="HOST_CREATE":
        required_obj=HOST
        name=fqdn(required(p,"host"))
        if not name.endswith("."+domain): raise ValueError("host outside intended domain")
        action=ET.Element(q(EPP,"create")); obj=child(action,HOST,"create")
        child(obj,HOST,"name",name)
        addresses=p.get("addresses")
        if not isinstance(addresses,list) or not addresses: raise ValueError("host addresses required")
        for value in addresses:
            address=ipaddress.ip_address(value)
            if not address.is_global or address.is_multicast: raise ValueError("glue must be a public unicast IP")
            child(obj,HOST,"addr",str(address),ip=f"v{address.version}")
    elif capability in ("DELEGATE","DNSSEC_UPDATE"):
        action,obj=domain_action("update",domain)
        if capability=="DELEGATE":
            # Delta is explicit; never replace unknown existing NS records.
            host_objects(child(obj,DOMAIN,"add"),p.get("add"))
            if p.get("remove"):
                rem=child(child(obj,DOMAIN,"rem"),DOMAIN,"ns")
                for name in p["remove"]: child(rem,DOMAIN,"hostObj",fqdn(name))
        else:
            extension=ET.Element(q(SECDNS,"update"))
            records=p.get("add")
            if not isinstance(records,list) or not records: raise ValueError("explicit DS additions required")
            add=child(extension,SECDNS,"add")
            for item in records:
                ds=child(add,SECDNS,"dsData")
                for k,limit in (("keyTag",65535),("alg",255),("digestType",255)):
                    v=item.get(k)
                    if type(v) is not int or not 0<=v<=limit: raise ValueError("invalid DS field")
                    child(ds,SECDNS,k,v)
                digest=required(item,"digest")
                lengths={1:40,2:64,4:96}
                if lengths.get(item["digestType"])!=len(digest) or not re.fullmatch("[0-9a-fA-F]+",digest):
                    raise ValueError("invalid or unsupported DS digest")
                child(ds,SECDNS,"digest",digest.upper())
    else:
        raise ValueError("unsupported capability")
    return domain,action,extension,required_obj


class AURegistrarHandler:
    """Callable for the original R19 DomainAdapterRegistry.

    authorize_mutation must be supplied by DOMAIN-AUTHORITY. It binds the
    specific capability and full payload to an owner-approved transaction.
    A false/missing result blocks before establishing any registry session.
    No private registry data, passwords, or raw XML are emitted in receipts.
    """
    def __init__(self,config:EPPConfig,authorized_domains:set[str],
                 authorize_mutation:Callable[[str, Mapping],bool]|None=None,
                 session_factory=EPPSession):
        self.config=config
        self.domains={fqdn(x) for x in authorized_domains}
        self.authorize_mutation=authorize_mutation
        self.session_factory=session_factory

    def __call__(self,capability,payload):
        mutating=capability not in ("DISCOVER","READBACK")
        try:
            domain,action,extension,obj=build(capability,payload)
        except (ValueError, TypeError, AttributeError, UnicodeError):
            return {"status":"INVALID_REQUEST"}
        if domain not in self.domains:
            return {"status":"DOMAIN_NOT_AUTHORIZED"}
        if mutating and (self.authorize_mutation is None or
                         self.authorize_mutation(capability,payload) is not True):
            return {"status":"MUTATION_NOT_AUTHORIZED","domain":domain}
        started=False
        try:
            with self.session_factory(self.config) as session:
                if obj not in session.objects:
                    return {"status":"REGISTRY_MAPPING_UNSUPPORTED","domain":domain}
                if extension is not None and extension.tag.split("}")[0][1:] not in session.extensions:
                    return {"status":"REGISTRY_EXTENSION_UNSUPPORTED","domain":domain}
                started=True
                receipt,response=session.command(action,extension)
                codes=receipt["codes"]
                status=("REGISTRY_PENDING" if 1001 in codes and all(1000<=c<2000 for c in codes)
                        else "REGISTRY_ACCEPTED" if all(1000<=c<2000 for c in codes)
                        else "REGISTRY_REJECTED")
                result={"status":status,"domain":domain,"capability":capability,**receipt}
                if status=="REGISTRY_ACCEPTED" and capability=="DISCOVER":
                    item=response.find(f".//{q(DOMAIN,'cd')}/{q(DOMAIN,'name')}")
                    if item is None or item.text!=domain or item.get("avail") not in ("0","1","true","false"):
                        raise ProtocolError("missing or mismatched domain check data")
                    result["available"]=item.get("avail") in ("1","true")
                if status=="REGISTRY_ACCEPTED" and capability=="READBACK":
                    info=response.find(f".//{q(DOMAIN,'infData')}")
                    if info is None or info.findtext(q(DOMAIN,"name"))!=domain:
                        raise ProtocolError("missing or mismatched domain info data")
                    result["nameservers"]=[n.text for n in info.findall(f"{q(DOMAIN,'ns')}/{q(DOMAIN,'hostObj')}")]
                    result["expiry"]=info.findtext(q(DOMAIN,"exDate"))
                return result
        except (OSError,ProtocolError):
            # Never auto-retry an uncertain mutating request. Reconcile INFO
            # or operator transaction records before issuing another mutation.
            return {"status":"MUTATION_OUTCOME_UNKNOWN" if mutating and started else "TRANSPORT_UNAVAILABLE","domain":domain}


def configured_readonly_handler(environ=None):
    """Construct an actual read-only registrar binding from owner-held inputs.

    No guessed endpoint, IP, or credential. Credentials never go in the
    repository. Mutation policy must be bound separately by DOMAIN-AUTHORITY.
    """
    import os
    import stat
    from pathlib import Path
    env=os.environ if environ is None else environ
    names=("KEX_AU_EPP_ENDPOINT","KEX_AU_EPP_SOURCE_IP","KEX_AU_EPP_CERT",
           "KEX_AU_EPP_KEY","KEX_AU_EPP_USERNAME","KEX_AU_EPP_PASSWORD_FILE",
           "KEX_AU_EPP_DOMAINS")
    if any(not env.get(k) for k in names):
        return None
    password_path=Path(env["KEX_AU_EPP_PASSWORD_FILE"])
    key_path=Path(env["KEX_AU_EPP_KEY"])
    for path in (password_path,key_path):
        metadata=path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode&0o077 or metadata.st_uid!=os.geteuid():
            raise ValueError("registrar credential files must be owner-only regular files")
    config=EPPConfig(env["KEX_AU_EPP_ENDPOINT"],env["KEX_AU_EPP_SOURCE_IP"],env["KEX_AU_EPP_CERT"],
                     str(key_path),env["KEX_AU_EPP_USERNAME"],password_path.read_text().rstrip("\r\n"),
                     env.get("KEX_AU_EPP_CA"),int(env.get("KEX_AU_EPP_PORT","700")))
    return AURegistrarHandler(config,{x.strip() for x in env["KEX_AU_EPP_DOMAINS"].split(",") if x.strip()})


def main():
    import argparse,json
    from .domain_adapters import default_domain_registry
    parser=argparse.ArgumentParser(description="KEX R19 AU registrar read-only entrypoint")
    parser.add_argument("capability",choices=("DISCOVER","READBACK"))
    parser.add_argument("domain")
    args=parser.parse_args()
    try:
        handler=configured_readonly_handler()
    except (OSError,ValueError):
        print(json.dumps({"status":"REGISTRAR_CONFIGURATION_INVALID"}))
        return 2
    result=default_domain_registry(handler).invoke("adapter://registrar/epp",args.capability,{"domain":args.domain})
    print(json.dumps(result,sort_keys=True))
    return 0 if result["status"]=="REGISTRY_ACCEPTED" else 2


if __name__=="__main__":
    raise SystemExit(main())
