#!/usr/bin/env python3
"""Monitor do servidor: CPU, temperatura, memória e disco em tempo real.

Um backend mínimo: uma thread lê os dados a cada INTERVAL segundos e
envia para o navegador via Server-Sent Events (/events).

Variáveis de ambiente:
  PORT       porta HTTP (padrão 8090)
  DISK_PATH  caminho cujo disco será medido (padrão "/"; no Docker use /host)
  INTERVAL   segundos entre leituras (padrão 1)
  DB_PATH    arquivo SQLite do histórico (padrão ./monitor.db; no Docker /data/monitor.db)
  SAVE_EVERY segundos por registro salvo no histórico (padrão 60; grava a média do período)
  RETENTION_DAYS dias de histórico mantidos (padrão 30)
"""
import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psutil

import ports

PORT = int(os.environ.get("PORT", "8090"))
DISK_PATH = os.environ.get("DISK_PATH", "/")
INTERVAL = float(os.environ.get("INTERVAL", "1"))
SAVE_EVERY = int(os.environ.get("SAVE_EVERY", "60"))
RETENTION_DAYS = float(os.environ.get("RETENTION_DAYS", "30"))
DB_PATH = os.environ.get("DB_PATH", str(Path(__file__).parent / "monitor.db"))
INDEX = (Path(__file__).parent / "index.html").read_bytes()


def host_name():
    """Nome do servidor. No Docker, lê o /etc/hostname do host montado no container."""
    host_file = Path("/etc/host_hostname")
    if host_file.is_file():
        name = host_file.read_text().strip()
        if name:
            return name
    return os.uname().nodename


HOST = host_name()

# Sensores conhecidos de CPU, em ordem de preferência, com o rótulo
# que representa o processador inteiro (vazio = qualquer leitura do chip).
SENSOR_PREFS = [
    ("coretemp", ("Package id 0",)),   # Intel
    ("k10temp", ("Tctl", "Tdie")),     # AMD Ryzen
    ("zenpower", ("Tdie", "Tctl")),    # AMD (driver alternativo)
    ("cpu_thermal", ()),               # Raspberry Pi / ARM
    ("soc_thermal", ()),
    ("acpitz", ()),                    # genérico da placa-mãe
]


def cpu_temp():
    """Temperatura do processador em °C, ou None se não houver sensor."""
    try:
        sensors = psutil.sensors_temperatures()
    except Exception:
        return None
    for chip, labels in SENSOR_PREFS:
        entries = sensors.get(chip)
        if not entries:
            continue
        for e in entries:
            if not labels or e.label in labels:
                return round(e.current, 1)
        return round(max(e.current for e in entries), 1)
    return None


def sample():
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage(DISK_PATH)
    return {
        "ts": time.time(),
        "host": HOST,
        "cpu": psutil.cpu_percent(interval=None),
        "cores": psutil.cpu_count(),
        "temp": cpu_temp(),
        "mem": {"percent": mem.percent, "used": mem.total - mem.available, "total": mem.total},
        "disk": {"percent": disk.percent, "used": disk.used, "total": disk.total},
    }


# ---------- histórico (SQLite) ----------

def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def db_init():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with db_connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS history (
                   ts INTEGER PRIMARY KEY,  -- fim do período, em segundos (epoch)
                   cpu REAL, cpu_max REAL,
                   temp REAL, temp_max REAL,
                   mem REAL, disk REAL
               )"""
        )


def avg(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def peak(values):
    values = [v for v in values if v is not None]
    return max(values) if values else None


def save_batch(conn, batch):
    """Grava uma linha com a média (e o pico de CPU/temperatura) das leituras do período."""
    row = (
        int(batch[-1]["ts"]),
        avg(d["cpu"] for d in batch), peak(d["cpu"] for d in batch),
        avg(d["temp"] for d in batch), peak(d["temp"] for d in batch),
        avg(d["mem"]["percent"] for d in batch), avg(d["disk"]["percent"] for d in batch),
    )
    conn.execute("INSERT OR REPLACE INTO history VALUES (?,?,?,?,?,?,?)", row)
    conn.commit()


def prune(conn):
    conn.execute("DELETE FROM history WHERE ts < ?", (int(time.time() - RETENTION_DAYS * 86400),))
    conn.commit()


RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
MAX_POINTS = 300


def query_history(range_key):
    span = RANGES[range_key]
    bucket = max(SAVE_EVERY, span // MAX_POINTS)
    since = int(time.time()) - span
    conn = db_connect()
    try:
        rows = conn.execute(
            """SELECT MAX(ts) AS t,
                      AVG(cpu), MAX(cpu_max), AVG(temp), MAX(temp_max), AVG(mem), AVG(disk)
               FROM history WHERE ts >= :since GROUP BY ts / :b ORDER BY t""",
            {"b": bucket, "since": since},
        ).fetchall()
    finally:
        conn.close()
    points = [[r[0]] + [None if v is None else round(v, 1) for v in r[1:]] for r in rows]
    return {
        "since": since, "until": int(time.time()), "bucket": bucket,
        "fields": ["ts", "cpu", "cpu_max", "temp", "temp_max", "mem", "disk"],
        "points": points,
    }


_latest = None
_cond = threading.Condition()


def sampler():
    global _latest
    psutil.cpu_percent(interval=None)  # a primeira leitura de CPU é sempre 0
    conn = db_connect()
    batch, last_save, last_prune = [], time.time(), 0
    while True:
        time.sleep(INTERVAL)
        try:
            data = sample()
        except Exception as exc:  # não derruba o monitor por uma leitura ruim
            print(f"erro na leitura: {exc}", flush=True)
            continue
        with _cond:
            _latest = data
            _cond.notify_all()

        batch.append(data)
        if time.time() - last_save >= SAVE_EVERY:
            try:
                save_batch(conn, batch)
                if time.time() - last_prune > 3600:
                    prune(conn)
                    last_prune = time.time()
            except Exception as exc:
                print(f"erro ao gravar histórico: {exc}", flush=True)
            batch, last_save = [], time.time()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", INDEX)
        elif path == "/api/stats":
            with _cond:
                _cond.wait_for(lambda: _latest is not None, timeout=5)
                data = _latest
            self._send(200, "application/json", json.dumps(data).encode())
        elif path == "/api/ports":
            self._send(200, "application/json", json.dumps(ports.snapshot(PORT)).encode())
        elif path == "/api/history":
            query = self.path.partition("?")[2]
            key = dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("range", "24h")
            if key not in RANGES:
                self._send(400, "text/plain; charset=utf-8", b"range invalido: " + ", ".join(RANGES).encode())
                return
            self._send(200, "application/json", json.dumps(query_history(key)).encode())
        elif path == "/events":
            self._stream()
        else:
            self._send(404, "text/plain; charset=utf-8", b"nao encontrado")

    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")  # caso fique atrás de um Nginx
        self.end_headers()
        last = None
        try:
            while True:
                with _cond:
                    _cond.wait_for(lambda: _latest is not None and _latest is not last, timeout=15)
                    data = _latest
                if data is None or data is last:
                    self.wfile.write(b": ping\n\n")  # mantém a conexão viva
                else:
                    self.wfile.write(b"data: " + json.dumps(data).encode() + b"\n\n")
                    last = data
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # navegador fechou a aba

    def log_message(self, *args):
        pass  # sem log por requisição


def main():
    db_init()
    threading.Thread(target=sampler, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    print(f"Monitor em http://0.0.0.0:{PORT} (disco: {DISK_PATH}, histórico: {DB_PATH})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
