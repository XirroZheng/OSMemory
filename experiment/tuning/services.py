"""Start one foreground service in the measurement driver's private directory."""

import os
import socket
import subprocess as sp
import time
from http.client import HTTPResponse

_VERSION_FLAGS = {"redis": "--version", "memcached": "-h", "nginx": "-v"}
SERVICES = tuple(_VERSION_FLAGS)
_VALUE = b"x" * 256
_KEYS = 100_000

# The driver sets cwd and nginx's prefix to the same private directory.
_NGINX = """\
daemon off;
master_process off;
worker_processes 1;
pid logs/nginx.pid;
lock_file logs/nginx.lock;
error_log logs/error.log warn;
events { worker_connections 128; }
http {
    access_log off;
    gzip off;
    keepalive_requests 100000000;
    client_body_temp_path client_body;
    proxy_temp_path proxy;
    fastcgi_temp_path fastcgi;
    scgi_temp_path scgi;
    uwsgi_temp_path uwsgi;
    server {
        listen unix:nginx.sock;
        root html;
    }
}
"""


def version(service, binary):
    flag = _VERSION_FLAGS[service]
    output = sp.check_output((binary, flag), text=True, stderr=sp.STDOUT, timeout=5)
    return output.strip().splitlines()[0]


def _preload(service, conn):
    if service == "redis":
        command, reply = b"SET %05d ", b"+OK\r\n"
    else:
        command, reply = b"set %05d 0 0 256\r\n", b"STORED\r\n"
    with conn.makefile("rb") as responses:
        for i in range(0, _KEYS, 256):
            keys = range(i, min(i + 256, _KEYS))
            conn.sendall(b"".join(command % j + _VALUE + b"\r\n" for j in keys))
            if any(responses.readline() != reply for _ in keys):
                raise RuntimeError(f"{service} preload failed in batch starting at {i}")


def _check_object(conn):
    conn.sendall(b"GET /object HTTP/1.1\r\nHost: localhost\r\n\r\n")
    with HTTPResponse(conn) as response:
        response.begin()
        if (
            response.status != 200
            or response.will_close
            or response.length != len(_VALUE)
            or response.read() != _VALUE
        ):
            raise RuntimeError("nginx did not serve the expected object over keep-alive")


def start(service, binary, root, spawn):
    """Return (process, socket path) after initialization. The caller owns cleanup."""
    sock = root / f"{service}.sock"
    if service == "redis":
        proc = spawn(
            binary, "--port", "0", "--unixsocket", sock, "--save", "",
            "--appendonly", "no", "--loglevel", "warning", "--maxmemory", "512mb",
        )
    elif service == "memcached":
        user = ("-u", "root") if os.geteuid() == 0 else ()
        proc = spawn(binary, "-t", "1", "-m", "512", "-s", sock, "-a", "0600", *user)
    elif service == "nginx":
        (root / "logs").mkdir()
        (root / "html").mkdir()
        (root / "html/object").write_bytes(_VALUE)
        config = root / "nginx.conf"
        config.write_text(_NGINX)
        proc = spawn(binary, "-p", root, "-c", config)
    else:
        raise ValueError(f"unknown service {service}")

    for _ in range(200):
        if (code := proc.poll()) is not None:
            raise RuntimeError(f"{service} exited during startup with code {code}")
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            try:
                conn.connect(str(sock))
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.02)
                continue
            if service == "nginx":
                _check_object(conn)
            else:
                _preload(service, conn)
        if proc.poll() is not None:
            raise RuntimeError(f"{service} exited during initialization")
        return proc, sock
    raise TimeoutError(f"{service} did not listen on {sock}")
