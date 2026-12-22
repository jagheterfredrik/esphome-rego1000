#!/usr/bin/env python3
"""Runs cansniff.py against a simulated ESP (web_server with digest auth). Standard library only, no hardware."""
import hashlib
import http.server
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import urllib.parse

TOOL = pathlib.Path(__file__).with_name("cansniff.py")
USER, PASSWORD = "admin", "s3cret"


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


class Esp(http.server.BaseHTTPRequestHandler):
    clients, variables, sent, fail_tx, basic, seen = [], {}, [], False, False, []

    def log_message(self, *args):
        pass

    def authorized(self):
        p = dict((k, a or b) for k, a, b in
                 re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', self.headers.get("Authorization", "")))
        if p.get("username") == USER and p.get("uri") == self.path:
            ha1, ha2 = md5(f"{USER}:{p['realm']}:{PASSWORD}"), md5(f"{self.command}:{self.path}")
            if p["response"] == md5(f"{ha1}:{p['nonce']}:{p['nc']}:{p['cnonce']}:{p['qop']}:{ha2}"):
                return True
        self.seen.append(self.headers.get("Authorization", ""))
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="x"' if self.basic else 'Digest realm="Login Required", qop="auth", nonce="abc", opaque="def"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        if not self.authorized():
            return
        self.send_response(200)
        self.end_headers()
        q = queue.Queue()
        self.clients.append(q)
        self.wfile.write(b"event: ping\ndata: x\n\n")
        while True:
            try:
                self.wfile.write(f"event: log\ndata: [I][cansniff:1]: {q.get()}\n\n".encode())
            except OSError:
                return

    def do_POST(self):
        if not self.authorized():
            return
        url = urllib.parse.urlparse(self.path)
        text = urllib.parse.parse_qs(url.query).get("value", [""])[0]
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
        if not text:
            return
        op, cid, *data = text.split()
        cid = int(cid, 16)
        idx = (cid >> 14) & 0xFFF
        if op == "send":
            self.sent.append(text)
            self.log(f"TX {text}" + (" FAILED" if self.fail_tx else ""))
            if not self.fail_tx:
                self.variables[idx] = data
        elif idx in self.variables:
            d = self.variables[idx]
            self.log(f"{0x0C003FE0 | idx << 14:08X} D {len(d)} {' '.join(d)}")

    def log(self, line):
        for q in self.clients:
            q.put(line)


def main():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Esp)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{server.server_port}"

    def run(cmd, *args, password=PASSWORD):
        r = subprocess.run([sys.executable, TOOL, cmd, host, *args, "--user", USER], capture_output=True, text=True,
                           timeout=60, env={**os.environ, "CANSNIFF_PASSWORD": password})
        return r.returncode, r.stdout + r.stderr

    def check(name, ok, out):
        print("ok  " if ok else "FAIL", name)
        if not ok:
            sys.exit(out)

    Esp.variables[0x00B] = ["F6"]
    rc, out = run("read", "0x000B")
    check("read with digest auth", rc == 0 and "-10" in out, out)
    rc, out = run("read", "0x000B", password="wrong")
    check("wrong password is reported", rc != 0 and "401" in out, out)
    rc, out = run("write", "0x000B", "50", "--yes")
    check("write", rc == 0 and Esp.sent == ["send 0402FFE0 32"], out)
    Esp.sent.clear()
    rc, out = run("write", "0x000B", "50", "--len", "2", "--yes")
    check("wrong --len writes nothing", rc != 0 and not Esp.sent, out)
    rc, out = run("write", "0x1000B", "50", "--yes")
    check("index over 12 bits writes nothing", rc != 0 and not Esp.sent, out)
    rc, out = run("write", "0x000B", "300", "--yes")
    check("value too large writes nothing", rc != 0 and not Esp.sent, out)
    Esp.fail_tx = True
    rc, out = run("write", "0x000B", "60", "--yes")
    check("failed send is reported", rc != 0 and "not written" in out, out)
    Esp.basic = True
    Esp.seen.clear()
    rc, out = run("read", "0x000B")
    check("password is never sent as basic auth", rc != 0 and not any(Esp.seen) and "digest" in out, out)


if __name__ == "__main__":
    main()
