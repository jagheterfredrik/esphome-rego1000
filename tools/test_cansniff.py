#!/usr/bin/env python3
"""Runs cansniff.py against a simulated ESP. Standard library only, no hardware."""
import http.server
import pathlib
import queue
import subprocess
import sys
import threading
import urllib.parse

TOOL = pathlib.Path(__file__).with_name("cansniff.py")


class Esp(http.server.BaseHTTPRequestHandler):
    clients, variables, sent, fail_tx = [], {}, [], False

    def log_message(self, *args):
        pass

    def do_GET(self):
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

    def run(cmd, *args):
        r = subprocess.run([sys.executable, TOOL, cmd, host, *args], capture_output=True, text=True,
                           timeout=60)
        return r.returncode, r.stdout + r.stderr

    def check(name, ok, out):
        print("ok  " if ok else "FAIL", name)
        if not ok:
            sys.exit(out)

    Esp.variables[0x00B] = ["F6"]
    rc, out = run("read", "0x000B")
    check("read", rc == 0 and "-10" in out, out)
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


if __name__ == "__main__":
    main()
