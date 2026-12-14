"""Portas em uso no servidor e quem está usando cada uma.

Para cada porta em escuta (TCP) ou aberta (UDP) descobre o "serviço" dono:
  1. container Docker (pelo cgroup do processo, ou pela porta publicada quando o
     dono do socket é o docker-proxy);
  2. unidade systemd (ex.: ssh.service);
  3. nome do processo.

Dentro de um container isso só enxerga o servidor de verdade se ele rodar com
`network_mode: host` e `pid: host` (veja o docker-compose.yml). O socket do Docker
é opcional: sem ele, containers aparecem como "docker-proxy" ou pelo id.
"""
import http.client
import json
import os
import re
import socket
import threading
import time

import psutil

DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
CACHE_SECONDS = 5

_CONTAINER_RE = re.compile(r"docker[-/]([0-9a-f]{64})")
_UNIT_RE = re.compile(r"/([^/]+\.service)(?:/|$)")


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=3)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(self._path)


def docker_containers():
    """{id_completo: {name, image, ports}} dos containers em execução, ou None sem acesso ao Docker."""
    if not os.path.exists(DOCKER_SOCK):
        return None
    conn = _UnixConnection(DOCKER_SOCK)
    try:
        conn.request("GET", "/containers/json")  # somente leitura
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read())
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return {
        c["Id"]: {"name": (c.get("Names") or [c["Id"][:12]])[0].lstrip("/"), "image": c.get("Image", ""), "ports": c.get("Ports", [])}
        for c in data
    }


def published_ports(containers):
    """{(proto, porta_no_host): (container, porta_no_container)} das portas publicadas com -p."""
    out = {}
    for c in (containers or {}).values():
        for p in c["ports"]:
            if p.get("PublicPort"):
                out[(p.get("Type", "tcp"), p["PublicPort"])] = (c, p.get("PrivatePort"))
    return out


def cgroup_info(pid):
    """(id_do_container, unidade_systemd) do processo, lendo /proc/<pid>/cgroup."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            text = f.read()
    except OSError:
        return None, None
    cid = _CONTAINER_RE.search(text)
    unit = _UNIT_RE.search(text)
    return (cid.group(1) if cid else None), (unit.group(1) if unit else None)


# Sem acesso aos processos do host só sobra deduzir pelo número da porta; é sempre
# apresentado como "provável".
WELL_KNOWN = {
    ("tcp", 22): "ssh", ("tcp", 25): "smtp", ("tcp", 53): "dns", ("udp", 53): "dns",
    ("tcp", 80): "http", ("tcp", 443): "https", ("udp", 68): "dhcp-cliente",
    ("udp", 123): "ntp", ("udp", 323): "chrony (ntp)", ("udp", 5353): "mdns/avahi", ("tcp", 631): "cups",
}
NO_PROC = "processo não visível (veja 'Identificar processos do host' no README)"


def describe(proto, port, pid, containers, published, own_port=None):
    """Quem usa a porta: {service, kind, process, detail}."""
    proc = cmd = None
    cid = unit = None
    if pid:
        try:
            p = psutil.Process(pid)
            proc, cmd = p.name(), " ".join(p.cmdline())[:140]
        except (psutil.Error, OSError):
            pass
        cid, unit = cgroup_info(pid)

    if proto == "tcp" and port == own_port and (not pid or pid == os.getpid()):
        return {"service": "monitor", "kind": "self", "process": proc or "", "detail": ""}
    hit = published.get((proto, port))
    if hit and (proc == "docker-proxy" or not pid):
        c, private = hit      # porta publicada com -p: o Docker sabe o dono, mesmo sem ver o processo
        return {"service": c["name"], "kind": "container", "process": proc or "",
                "detail": f'{c["image"]} · porta {private} dentro do container'}

    if cid:
        c = (containers or {}).get(cid)
        if c:
            return {"service": c["name"], "kind": "container", "process": proc or "", "detail": c["image"]}
        return {"service": "container " + cid[:12], "kind": "container", "process": proc or "", "detail": cmd or ""}
    if proc:
        return {"service": unit or proc, "kind": "service" if unit else "process", "process": proc, "detail": cmd or ""}
    guess = WELL_KNOWN.get((proto, port))
    if guess:
        return {"service": guess + " (provável)", "kind": "guess", "process": "", "detail": "deduzido pela porta; " + NO_PROC}
    return {"service": "desconhecido", "kind": "unknown", "process": "", "detail": NO_PROC}


def _is_local(ip):
    return ip.startswith("127.") or ip == "::1"


def collect(own_port=None):
    """Lê o estado atual das portas. Devolve {"ts", "docker", "ports", "error"}."""
    containers = docker_containers()
    published = published_ports(containers)
    try:
        conns = psutil.net_connections(kind="inet")
    except (psutil.AccessDenied, PermissionError, OSError) as exc:
        return {"ts": time.time(), "docker": containers is not None, "ports": [],
                "error": f"sem permissão para listar as conexões ({exc})"}

    rows = {}
    for c in conns:
        proto = "tcp" if c.type == socket.SOCK_STREAM else "udp"
        if proto == "tcp" and c.status != psutil.CONN_LISTEN:
            continue
        if proto == "udp" and c.raddr:
            continue  # UDP "conectado" é tráfego, não porta aberta
        if not c.laddr:
            continue
        ip, port = c.laddr
        key = (proto, port, c.pid)
        row = rows.get(key)
        if row is None:
            row = rows[key] = {"port": port, "proto": proto, "addrs": [], **describe(proto, port, c.pid, containers, published, own_port), "pid": c.pid}
        if ip not in row["addrs"]:
            row["addrs"].append(ip)

    ports = list(rows.values())
    for r in ports:
        r["exposed"] = any(not _is_local(a) for a in r["addrs"])
        r["addrs"].sort()
    ports.sort(key=lambda r: (r["proto"] != "tcp", r["port"], r["service"]))
    return {"ts": time.time(), "docker": containers is not None, "ports": ports, "error": None}


_lock = threading.Lock()
_cache = {"at": 0.0, "data": None}


def snapshot(own_port=None):
    """collect() com cache curto, para vários navegadores abertos não multiplicarem a leitura."""
    with _lock:
        if _cache["data"] is None or time.time() - _cache["at"] > CACHE_SECONDS:
            _cache["data"], _cache["at"] = collect(own_port), time.time()
        return _cache["data"]
