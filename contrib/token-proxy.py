#!/usr/bin/env python3
"""Token-authenticating reverse proxy (stdlib only).

Lets Docker containers / LAN devices reach a localhost-only HTTP service.
Auth (any of): `Authorization: Bearer <token>`, cookie `tp_<name>=<token>`,
or `?token=<token>` (answered with a 302 that drops the token from the URL
and sets the cookie, so browsers keep working afterwards).

  token-proxy.py --name coderag --listen 0.0.0.0:8183 --upstream http://127.0.0.1:8184 \
      --token-file ~/.config/coderag/proxy-token [--ensure-cmd "cmd args"]

The token file must be owner-only (chmod 600; on Windows keep it in your profile).
--ensure-cmd must return quickly (e.g. start a service and exit); it runs
synchronously with a 90 s timeout.

Streams responses (SSE, chunked) unbuffered. --ensure-cmd runs (throttled to
once per 30 s) before forwarding, and again at once when the upstream refuses
the connection, so a stopped on-demand daemon is brought back.
"""

import argparse
import contextlib
import hmac
import http.client
import os
import shlex
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
}
ENSURE_EVERY = 30.0
ENSURE_TIMEOUT = 90


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class Ensurer:
    def __init__(self, argv):
        self.argv = argv
        self.lock = threading.Lock()
        self.last = 0.0

    def run(self, force=False):
        if not self.argv:
            return
        with self.lock:
            if not force and time.monotonic() - self.last < ENSURE_EVERY:
                return
            try:
                subprocess.run(
                    self.argv,
                    timeout=ENSURE_TIMEOUT,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception as e:  # noqa: BLE001
                log(f"ensure-cmd failed: {type(e).__name__}")
            self.last = time.monotonic()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    cfg = None  # set in main()

    def log_message(self, *a):  # replaced by our own one-line log
        pass

    # -- auth -----------------------------------------------------------
    def _ok(self, cand):
        return bool(cand) and hmac.compare_digest(cand.encode(), self.cfg.token)

    def _cookie_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.cfg.cookie:
                return v
        return ""

    def _reply(self, code, body, ctype="text/plain; charset=utf-8", extra=()):
        data = body.encode()
        self.status = code
        self.send_response_only(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self.close_connection = True

    # -- request handling -----------------------------------------------
    def _handle(self):
        self.status = 0
        path = self.path
        try:
            self._dispatch()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            log(f"{self.cfg.name} error {type(e).__name__}: {e}")
            self.close_connection = True
            if not self.status:
                with contextlib.suppress(OSError):
                    self._reply(502, "Bad gateway\n")
        finally:
            log(
                f"{self.cfg.name} {self.client_address[0]} {self.command} "
                f"{urlsplit(path).path} {self.status}"
            )

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _handle

    def _dispatch(self):
        cfg = self.cfg
        sp = urlsplit(self.path)
        auth = self.headers.get("Authorization", "")
        bearer = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        if self._ok(bearer) or self._ok(self._cookie_token()):
            return self._forward(sp)
        q = parse_qsl(sp.query, keep_blank_values=True)
        qtok = next((v for k, v in q if k == "token"), "")
        if self._ok(qtok):
            rest = urlencode([(k, v) for k, v in q if k != "token"])
            loc = sp.path + ("?" + rest if rest else "")
            cookie = (
                f"{cfg.cookie}={cfg.token.decode()}; HttpOnly; SameSite=Strict; "
                f"Path=/; Max-Age=31536000"
            )
            return self._reply(302, "", extra=[("Location", loc), ("Set-Cookie", cookie)])
        time.sleep(0.3)
        return self._reply(
            401,
            "<h1>401 Unauthorized</h1><p>Add <code>?token=...</code> to the URL "
            "or send an <code>Authorization: Bearer ...</code> header.</p>\n",
            ctype="text/html; charset=utf-8",
            extra=[("WWW-Authenticate", "Bearer")],
        )

    def _read_body(self):
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            out = []
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    break
                out.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(out)
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _upstream_headers(self, body):
        cfg = self.cfg
        hdrs = []
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP or lk in ("authorization", "host", "content-length", "cookie"):
                continue
            hdrs.append((k, v))
        cookies = [
            c.strip()
            for c in self.headers.get("Cookie", "").split(";")
            if c.strip() and c.strip().partition("=")[0] != cfg.cookie
        ]
        if cookies:
            hdrs.append(("Cookie", "; ".join(cookies)))
        hdrs.append(("Host", cfg.netloc))
        hdrs.append(("Connection", "close"))
        if body or self.command in ("POST", "PUT", "PATCH"):
            hdrs.append(("Content-Length", str(len(body))))
        prior = self.headers.get("X-Forwarded-For")
        ip = self.client_address[0]
        hdrs.append(("X-Forwarded-For", f"{prior}, {ip}" if prior else ip))
        return hdrs

    def _connect(self, hdrs, body, sp):
        cfg = self.cfg
        target = sp.path or "/"
        if sp.query:
            target += "?" + sp.query
        conn = http.client.HTTPConnection(cfg.host, cfg.port, timeout=30)
        try:
            conn.putrequest(self.command, target, skip_host=True, skip_accept_encoding=True)
            for k, v in hdrs:
                conn.putheader(k, v)
            conn.endheaders(body if body else None)
            sock = conn.sock  # conn.close() drops it once a Connection: close reply starts
            return conn, sock, conn.getresponse()
        except BaseException:
            conn.close()
            raise

    def _forward(self, sp):
        cfg = self.cfg
        body = self._read_body()
        hdrs = self._upstream_headers(body)
        cfg.ensurer.run()
        try:
            conn, sock, resp = self._connect(hdrs, body, sp)
        except ConnectionRefusedError:
            cfg.ensurer.run(force=True)
            conn, sock, resp = self._connect(hdrs, body, sp)
        try:
            self._relay(sock, resp)
        finally:
            conn.close()

    def _relay(self, sock, resp):
        status = resp.status
        ctype = (resp.getheader("Content-Type") or "").lower()
        clen = resp.getheader("Content-Length")
        nobody = self.command == "HEAD" or status in (204, 304) or status < 200
        stream = "text/event-stream" in ctype
        chunked = not nobody and (stream or clen is None)
        if stream or clen is None:
            sock.settimeout(None)  # long-lived streams must stay open
        else:
            sock.settimeout(300)
        self.status = status
        self.send_response_only(status, resp.reason)
        for k, v in resp.getheaders():
            lk = k.lower()
            if lk in HOP or (chunked and lk == "content-length"):
                continue
            self.send_header(k, v)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.flush()
        if nobody:
            return
        while True:
            piece = resp.read1(65536)
            if not piece:
                break
            if chunked:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            else:
                self.wfile.write(piece)
            self.wfile.flush()
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        pass  # disconnects are routine; real errors are logged in _handle


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--listen", required=True, help="HOST:PORT")
    ap.add_argument("--upstream", required=True, help="e.g. http://localhost:8181")
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--ensure-cmd", default="")
    a = ap.parse_args()

    tf = os.path.expanduser(a.token_file)
    try:
        st = os.stat(tf)
        with open(tf, encoding="utf-8") as f:
            token = f.read().strip()
    except OSError as e:
        sys.exit(f"token file unreadable: {e.strerror}")
    # Windows reports every file as group/other readable (ACLs decide there); check POSIX only
    if os.name == "posix" and st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        sys.exit(f"token file {tf} must not be group/other accessible (chmod 600)")
    if not token:
        sys.exit("token file is empty")

    up = urlsplit(a.upstream)
    if up.scheme != "http" or not up.hostname:
        sys.exit("--upstream must be http://host[:port]")
    host, _, port = a.listen.rpartition(":")

    Handler.cfg = argparse.Namespace(
        name=a.name,
        token=token.encode(),
        cookie=f"tp_{a.name}",
        host=up.hostname,
        port=up.port or 80,
        netloc=up.netloc,
        ensurer=Ensurer(shlex.split(a.ensure_cmd)),
    )
    srv = Server((host or "0.0.0.0", int(port)), Handler)
    log(f"{a.name}: listening on {a.listen} -> {a.upstream}")
    with contextlib.suppress(KeyboardInterrupt):
        srv.serve_forever()


if __name__ == "__main__":
    main()
