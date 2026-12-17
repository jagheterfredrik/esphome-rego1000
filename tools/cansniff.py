#!/usr/bin/env python3
"""Record and filter the frames logged by can-sniffer.yaml.

The ESP must run the can-sniffer.yaml package and have web_server enabled.
Standard library only.

  # Record. The first --baseline seconds learn the bus's normal traffic; after that only
  # frames with CAN IDs not seen in the baseline are printed. Everything goes to the file.
  python3 tools/cansniff.py record heatpump-logger.local --baseline 120 \
      --vars rego1000-v1.12.1.yaml -o recordings/alarm.jsonl

  # Put a note in a running recording (e.g. "opened alarm log")
  python3 tools/cansniff.py mark recordings/alarm.jsonl "opened alarm log"

  # Summarize a recording: IDs outside the baseline, with markers and payloads
  python3 tools/cansniff.py report recordings/alarm.jsonl --vars rego1000-v1.12.1.yaml

  # Read variables (by name with --vars, or by hex index); values are raw, signed
  python3 tools/cansniff.py read heatpump-logger.local HW_SUMMARY_ALARM 0x03F7 --vars rego1000-v1.12.1.yaml

  # Write a variable: reads it first for its size and old value, asks before writing
  python3 tools/cansniff.py write heatpump-logger.local ROOM_DIAL_RANGE 3 --vars rego1000-v1.12.1.yaml

  # Send any frame and show the traffic for a few seconds after it
  python3 tools/cansniff.py send heatpump-logger.local 01FD7FE0 --rtr --listen 5

  # Read every variable to a file, and compare two such files (e.g. before/during an alarm)
  python3 tools/cansniff.py scan heatpump-logger.local --vars rego1000-v1.12.1.yaml -o before.json
  python3 tools/cansniff.py diff before.json during.json

  # Dump the controller's variable table to rego1000-v<version>-variables.txt and rego1000-v<version>.yaml
  # (needs the rego1000 dump button; see README "Dumping the variable table")
  python3 tools/cansniff.py dump heatpump-logger.local --version 1.12.1

Reads are paced (--delay) so the controller is not flooded with requests.
read/write/send/scan use the package's "CAN command" text entity and turn the sniffer
on while they run. Writes go straight to the heat pump's controller: a wrong value can
change how it runs, and some variables trigger actions (RESET_LARMINFO restarted ours).
"""
import argparse
import json
import os
import pathlib
import queue
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict

LOG_RE = re.compile(r"\[cansniff[^\]]*\]:\s*(.*)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
FRAME_RE = re.compile(r"^([0-9A-F]{3,8}) ([DR]) (\d)((?: [0-9A-F]{2})*)$")


def load_vars(path):
    """Variable index -> name from a rego1000-vX.yaml substitutions file or a -variables.txt."""
    names = {}
    if not path:
        return names
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = re.match(r'\s*([A-Za-z0-9_]+):\s*"?(?:0x)?([0-9A-Fa-f]{4})"?\s*$', line)
            if m and m.group(1) != "REGO_CAN_SUFFIX":
                names[int(m.group(2), 16)] = m.group(1)
                continue
            m = re.match(r"\s*(?:0x)?([0-9A-Fa-f]{4}):\s*(\S+)", line)
            if m:
                names[int(m.group(1), 16)] = m.group(2)
    return names


def decode(can_id, names):
    """Best-effort reading of a Rego CAN ID: (P<<26) | (index<<14) | (addr<<4) | sub."""
    p = (can_id >> 26) & 0x7
    idx = (can_id >> 14) & 0xFFF
    low = can_id & 0x3FFF
    kind = {0: "bcast/cmd", 1: "read", 3: "reply"}.get(p, f"P{p}")
    if low == 0x3FE0 and 0x7F0 <= idx <= 0x7FF:
        return f"{kind} idx {idx:#05x} (dump/memory protocol)"
    if low == 0x3FE0 and p in (1, 3):
        return f"{kind} var {idx:#05x} {names.get(idx, '?')}"
    return f"{kind} idx {idx:#05x} addr {low >> 4:#05x} sub {low & 0xF:x}"


def ascii_of(data):
    """Printable view of a payload, Latin-1 so Swedish letters show; '.' for the rest."""
    b = bytes(int(x, 16) for x in data)
    return "".join(chr(c) if 32 <= c < 127 or 0xC0 <= c <= 0xFF else "." for c in b)


def post(host, path):
    req = urllib.request.Request(f"http://{host}{path}", data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except Exception as e:  # noqa: BLE001 - only reported
        return str(e)


def sse_lines(host):
    with urllib.request.urlopen(f"http://{host}/events", timeout=60) as r:
        event = None
        for raw in r:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:") and event == "log":
                yield line[5:].lstrip()


class Bus:
    """Live connection to the ESP: frames from the log stream, frames out via "CAN command"."""

    def __init__(self, host, switch="CAN sniffer", command="CAN command", keep_on=False):
        self.host, self.switch, self.command_name, self.keep_on = host, switch, command, keep_on
        self.q = queue.Queue()
        self.ready = threading.Event()
        threading.Thread(target=self._reader, daemon=True).start()
        if not self.ready.wait(10):
            raise SystemExit(f"no event stream from http://{host}/events")
        status = post(host, "/switch/" + urllib.parse.quote(switch) + "/turn_on")
        if status != 200:
            raise SystemExit(f"could not turn on the '{switch}' switch: {status}")
        time.sleep(0.2)

    def _reader(self):
        while True:
            try:
                with urllib.request.urlopen(f"http://{self.host}/events", timeout=60) as r:
                    event = None
                    for raw in r:
                        self.ready.set()
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                            continue
                        if not (line.startswith("data:") and event == "log"):
                            continue
                        m = LOG_RE.search(ANSI_RE.sub("", line[5:]))
                        if not m:
                            continue
                        msg = m.group(1).strip()
                        f = FRAME_RE.match(msg)
                        if f:
                            self.q.put(("frame", int(f.group(1), 16), f.group(2) == "R", f.group(4).split()))
                        else:
                            self.q.put(("msg", msg))
            except Exception:  # noqa: BLE001 - reconnect
                time.sleep(1)

    def close(self):
        if not self.keep_on:
            post(self.host, "/switch/" + urllib.parse.quote(self.switch) + "/turn_off")

    def drain(self):
        while not self.q.empty():
            self.q.get_nowait()

    def command(self, text):
        status = post(self.host, "/text/" + urllib.parse.quote(self.command_name) + "/set?value="
                      + urllib.parse.quote(text))
        if status != 200:
            raise SystemExit(f"'{self.command_name}' did not accept '{text}': {status} "
                             "(is can-sniffer.yaml up to date on the ESP?)")

    def events(self, seconds):
        end = time.time() + seconds
        while (left := end - time.time()) > 0:
            try:
                yield self.q.get(timeout=left)
            except queue.Empty:
                return

    def wait_data(self, can_id, seconds):
        for item in self.events(seconds):
            if item[0] == "frame" and item[1] == can_id and not item[2]:
                return item[3]
            if item[0] == "msg" and ("Bad command" in item[1] or "FAILED" in item[1]):
                raise SystemExit(f"ESP: {item[1]}")
        return None


def var_ids(idx, card):
    """CAN IDs for reading and for the reply of a Rego variable on a card (0x3FE = controller)."""
    return 0x04000000 | idx << 14 | card << 4, 0x0C000000 | idx << 14 | card << 4


def parse_var(text, names):
    by_name = {v: k for k, v in names.items()}
    if text in by_name:
        return by_name[text]
    try:
        return int(text, 16)
    except ValueError:
        raise SystemExit(f"unknown variable '{text}' (give a hex index, or --vars for names)") from None


def to_int(data):
    v = int("".join(data), 16) if data else 0
    bits = 8 * len(data)
    return v - (1 << bits) if data and v >> (bits - 1) else v


def read_var(bus, idx, card, tries=3, timeout=1.0):
    rd, reply = var_ids(idx, card)
    for _ in range(tries):
        bus.drain()
        bus.command(f"rtr {rd:08X}")
        data = bus.wait_data(reply, timeout)
        if data is not None:
            return data
    return None


def fmt_var(idx, names, data):
    name = names.get(idx, "?")
    if data is None:
        return f"{idx:#06x} {name:<40} no reply"
    return f"{idx:#06x} {name:<40} {to_int(data):>11}   [{len(data)}: {' '.join(data)}]"


def confirm(question, yes):
    if yes:
        return True
    try:
        return input(question + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_read(args):
    names = load_vars(args.vars)
    bus = Bus(args.host, keep_on=args.keep_on)
    try:
        for v in args.var:
            idx = parse_var(v, names)
            print(fmt_var(idx, names, read_var(bus, idx, args.card)), flush=True)
    finally:
        bus.close()


def cmd_write(args):
    names = load_vars(args.vars)
    idx = parse_var(args.var, names)
    value = int(args.value, 0)
    bus = Bus(args.host, keep_on=args.keep_on)
    try:
        old = read_var(bus, idx, args.card)
        size = args.len or (len(old) if old else None)
        if not size:
            raise SystemExit(f"{idx:#06x} did not answer a read; give --len to write anyway")
        if not -(1 << (8 * size - 1)) <= value < (1 << 8 * size):
            raise SystemExit(f"{value} does not fit in {size} byte(s)")
        payload = (value & ((1 << 8 * size) - 1)).to_bytes(size, "big")
        print("now: " + fmt_var(idx, names, old))
        if not confirm(f"Write {names.get(idx, hex(idx))} = {value} ({payload.hex(' ').upper()})?", args.yes):
            print("not written")
            return
        rd, _ = var_ids(idx, args.card)
        bus.command(f"send {rd:08X} {payload.hex(' ').upper()}")
        time.sleep(args.settle)
        print("now: " + fmt_var(idx, names, read_var(bus, idx, args.card)))
    finally:
        bus.close()


def cmd_send(args):
    names = load_vars(args.vars)
    can_id = int(args.id, 16)
    data = [int(b, 16) for b in args.bytes]
    if any(not 0 <= b <= 0xFF for b in data) or len(data) > 8:
        raise SystemExit("give 0-8 bytes in hex")
    text = (f"rtr {can_id:08X}" + (f" {data[0]:X}" if data else "")) if args.rtr else \
        f"send {can_id:08X}" + "".join(f" {b:02X}" for b in data)
    if not args.rtr and not confirm(f"Send data frame '{text}' to the heat pump?", args.yes):
        print("not sent")
        return
    bus = Bus(args.host, keep_on=args.keep_on)
    try:
        bus.drain()
        bus.command(text)
        start = time.time()
        for item in bus.events(args.listen):
            rel = time.time() - start
            if item[0] == "msg":
                print(f"{rel:6.2f}s  {item[1]}")
            else:
                _, cid, rtr, d = item
                print(f"{rel:6.2f}s  {cid:08X} {'R' if rtr else 'D'} {' '.join(d):<23} |{ascii_of(d):<8}|  "
                      f"{decode(cid, names)}", flush=True)
    finally:
        bus.close()


def cmd_scan(args):
    names = load_vars(args.vars)
    idxs = sorted(names) if names and args.first is None else \
        range(int(args.first or "0", 16), int(args.last or "FFF", 16) + 1)
    bus = Bus(args.host, keep_on=args.keep_on)
    out = {}
    try:
        for n, idx in enumerate(idxs, 1):
            data = read_var(bus, idx, args.card, tries=2, timeout=args.timeout)
            time.sleep(args.delay)
            out[f"{idx:#06x}"] = {"name": names.get(idx), "data": data,
                                  "value": None if data is None else to_int(data)}
            if n % 50 == 0:
                print(f"{n}/{len(idxs)}", file=sys.stderr, flush=True)
    finally:
        bus.close()
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump({"t": time.time(), "vars": out}, f, indent=1)
        missing = sum(v["data"] is None for v in out.values())
        print(f"{len(out)} variables to {args.output}, {missing} without a reply")


DUMP_LINE = re.compile(r"\[rego\.dump(?::\d+)?\]:\s?(.*)$")
DUMP_VAR = re.compile(r"^0x([0-9A-Fa-f]{4}): (\S+)$")
DUMP_RESULT = re.compile(r"^DUMP RESULT ok=(\d) records=(\d+) expected=(-?\d+)$")
SUFFIX_LINE = re.compile(r'^\s*REGO_CAN_SUFFIX:\s*"?([0-9A-Fa-f]+)"?\s*$', re.M)


class DumpParser:
    """Collects the dump button's log output (rego.dump tag)."""

    def __init__(self):
        self.in_list = False
        self.variables = []
        self.result = None
        self.summary = []

    def feed(self, line):
        """Returns True once the DUMP RESULT line has been seen."""
        m = DUMP_LINE.search(ANSI_RE.sub("", line).rstrip())
        if not m:
            return False
        text = m.group(1).strip()
        if text == "DUMP LIST BEGIN":
            self.in_list, self.variables = True, []
        elif text == "DUMP LIST END":
            self.in_list = False
        elif self.in_list:
            v = DUMP_VAR.match(text)
            if v:
                self.variables.append((int(v.group(1), 16), v.group(2)))
        elif DUMP_RESULT.match(text):
            ok, records, expected = DUMP_RESULT.match(text).groups()
            self.result = (ok == "1", int(records), int(expected))
            return True
        else:
            print(f"  {text}", file=sys.stderr, flush=True)
        return False

    def problems(self):
        if self.result is None:
            return ["no DUMP RESULT line: the dump did not finish, or the button firmware is older than this tool"]
        ok, records, expected = self.result
        out = []
        if not ok:
            out.append("the device reported the dump as failed (see the summary above)")
        if len(self.variables) != records:
            out.append(f"received {len(self.variables)} list lines but the device parsed {records} records "
                       "(log lines lost on the way?)")
        if expected >= 0 and records != expected:
            out.append(f"{records} records, but the controller reported {expected}")
        indexes = [i for i, _ in self.variables]
        if len(set(indexes)) != len(indexes):
            out.append("duplicate variable indexes in the list")
        return out


def cmd_dump(args):
    out_dir = pathlib.Path(args.out_dir)
    txt_path = out_dir / f"rego1000-v{args.version}-variables.txt"
    yaml_path = out_dir / f"rego1000-v{args.version}.yaml"
    suffix = args.suffix
    if suffix is None and yaml_path.exists():
        m = SUFFIX_LINE.search(yaml_path.read_text())
        suffix = m.group(1) if m else None
    if suffix is None or not re.fullmatch(r"[0-9A-Fa-f]{3}", suffix):
        raise SystemExit(f"--suffix is needed ({yaml_path.name} has none): three hex digits, the end of the CAN IDs "
                         "the controller broadcasts its outputs on (\"270\" on v3.x, \"260\" on v1.12.1); "
                         "`record` shows them")

    parser = DumpParser()
    if args.from_log:
        for line in open(args.from_log, encoding="utf-8", errors="replace"):
            if parser.feed(line):
                break
    else:
        lines = queue.Queue()

        def reader():
            try:
                for line in sse_lines(args.host):
                    lines.put(line)
            except Exception as e:  # noqa: BLE001 - reported below
                lines.put(e)

        threading.Thread(target=reader, daemon=True).start()
        time.sleep(1)  # let the stream connect before pressing
        status = post(args.host, "/button/" + urllib.parse.quote(args.button) + "/press")
        if status != 200:
            raise SystemExit(f"could not press '{args.button}': {status}")
        print(f"Pressed '{args.button}'; waiting for the result", file=sys.stderr, flush=True)
        raw = open(args.log, "w", encoding="utf-8") if args.log else None
        deadline = time.time() + args.timeout
        try:
            while True:
                try:
                    line = lines.get(timeout=max(0.1, deadline - time.time()))
                except queue.Empty:
                    raise SystemExit(f"timed out after {args.timeout} s waiting for the dump") from None
                if isinstance(line, Exception):
                    raise SystemExit(f"event stream failed: {line}")
                if raw:
                    raw.write(line + "\n")
                if parser.feed(line):
                    break
        finally:
            if raw:
                raw.close()

    problems = parser.problems()
    for p in problems:
        print(f"ERROR: {p}", file=sys.stderr)
    if problems and not args.force:
        raise SystemExit("No files written (use --force to write them anyway)")
    variables = parser.variables  # the controller's order, as in the existing files
    txt_path.write_text("".join(f"0x{i:04X}: {n}\n" for i, n in variables))
    yaml_path.write_text("substitutions:\n"
                         f'  REGO_CAN_SUFFIX: "{suffix}"\n'
                         + "".join(f'  {n}: "0x{i:04X}"\n' for i, n in variables)
                         + "\n<<: !include rego1000.yaml\n")
    print(f"Wrote {len(variables)} variables to {txt_path} and {yaml_path}", file=sys.stderr)


def cmd_diff(args):
    a = json.load(open(args.a, encoding="utf-8"))["vars"]
    b = json.load(open(args.b, encoding="utf-8"))["vars"]
    skip = re.compile(args.ignore) if args.ignore else None
    for k in sorted(set(a) | set(b)):
        va, vb = a.get(k, {}), b.get(k, {})
        name = va.get("name") or vb.get("name") or "?"
        if va.get("value") != vb.get("value") and not (skip and skip.search(name)):
            print(f"{k} {name:<40} {va.get('value')!s:>11} -> {vb.get('value')!s:<11}")


def record(args):
    names = load_vars(args.vars)
    out_path = args.output or time.strftime("recordings/cansniff-%Y%m%d-%H%M%S.jsonl")
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    out = open(out_path, "a", buffering=1, encoding="utf-8")
    switch = "/switch/" + urllib.parse.quote(args.switch) + "/turn_on"
    print(f"recording to {out_path}; turning on sniffer: {post(args.host, switch)}", flush=True)

    start = time.time()
    baseline = {}  # id -> count during baseline
    new_ids = OrderedDict()
    announced = False
    out.write(json.dumps({"t": start, "type": "start", "baseline": args.baseline}) + "\n")
    try:
        while True:
            try:
                for line in sse_lines(args.host):
                    m = LOG_RE.search(ANSI_RE.sub("", line))
                    if not m:
                        continue
                    msg = m.group(1).strip()
                    now = time.time()
                    rel = now - start
                    f = FRAME_RE.match(msg)
                    if not f:
                        out.write(json.dumps({"t": now, "type": "status", "msg": msg}) + "\n")
                        if "missed=0 " not in msg and "missed=-1" not in msg:
                            print(f"{rel:8.1f}s  {msg}", flush=True)
                        continue
                    can_id = int(f.group(1), 16)
                    rtr = f.group(2) == "R"
                    data = f.group(4).split()
                    out.write(json.dumps({"t": now, "type": "frame", "id": can_id, "rtr": rtr,
                                          "len": int(f.group(3)), "data": data}) + "\n")
                    if rel < args.baseline:
                        baseline[can_id] = baseline.get(can_id, 0) + 1
                        continue
                    if not announced:
                        announced = True
                        print(f"{rel:8.1f}s  baseline done: {len(baseline)} IDs hidden from now on", flush=True)
                    if can_id in baseline and not args.all:
                        continue
                    first = can_id not in new_ids
                    new_ids[can_id] = new_ids.get(can_id, 0) + 1
                    print(f"{rel:8.1f}s  {'NEW ' if first else '    '}{can_id:08X} {'R' if rtr else 'D'} "
                          f"{' '.join(data):<23} |{ascii_of(data):<8}|  {decode(can_id, names)}", flush=True)
            except (OSError, TimeoutError) as e:
                print(f"connection lost ({e}), reconnecting", flush=True)
                time.sleep(2)
    except KeyboardInterrupt:
        pass
    finally:
        if not args.keep_on:
            print("turning off sniffer:", post(args.host, switch.replace("turn_on", "turn_off")), flush=True)


def mark(args):
    with open(args.file, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "type": "mark", "text": args.text}) + "\n")


def report(args):
    names = load_vars(args.vars)
    rows = [json.loads(l) for l in open(args.file, encoding="utf-8") if l.strip()]
    rows.sort(key=lambda r: r["t"])
    start = next((r["t"] for r in rows if r["type"] == "start"), rows[0]["t"])
    base_s = args.baseline if args.baseline is not None else \
        next((r.get("baseline", 0) for r in rows if r["type"] == "start"), 0)
    frames = [r for r in rows if r["type"] == "frame"]
    base_ids = {r["id"] for r in frames if r["t"] - start < base_s}
    later = [r for r in frames if r["t"] - start >= base_s]

    print(f"{len(frames)} logged frames, {len({r['id'] for r in frames})} IDs; "
          f"baseline {base_s}s had {len(base_ids)} IDs")
    statuses = [r["msg"] for r in rows if r["type"] == "status"]
    if statuses:
        print("last driver status:", statuses[-1])

    print("\nTimeline after the baseline (IDs not in the baseline, and markers):")
    for r in rows:
        if r["t"] - start < base_s:
            continue
        rel = r["t"] - start
        if r["type"] == "mark":
            print(f"{rel:8.1f}s  ---- {r['text']}")
        elif r["type"] == "frame" and (r["id"] not in base_ids or args.all):
            print(f"{rel:8.1f}s  {r['id']:08X} {'R' if r['rtr'] else 'D'} {' '.join(r['data']):<23} "
                  f"|{ascii_of(r['data']):<8}|  {decode(r['id'], names)}")

    print("\nPer new ID:")
    per = OrderedDict()
    for r in later:
        if r["id"] in base_ids:
            continue
        e = per.setdefault(r["id"], {"n": 0, "payloads": OrderedDict(), "first": r["t"] - start})
        e["n"] += 1
        key = ("R " if r["rtr"] else "") + " ".join(r["data"])
        e["payloads"][key] = e["payloads"].get(key, 0) + 1
    for cid, e in per.items():
        pays = ", ".join(f"[{k}]x{v}" for k, v in list(e["payloads"].items())[:6])
        more = f" (+{len(e['payloads']) - 6} more)" if len(e["payloads"]) > 6 else ""
        print(f"  {cid:08X}  n={e['n']:<4} first {e['first']:7.1f}s  {decode(cid, names)}\n      {pays}{more}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("host")
    r.add_argument("-o", "--output")
    r.add_argument("--baseline", type=float, default=120, help="seconds of normal traffic to learn first")
    r.add_argument("--vars", help="rego1000-vX.yaml or -variables.txt for variable names")
    r.add_argument("--all", action="store_true", help="also print IDs seen in the baseline")
    r.add_argument("--switch", default="CAN sniffer", help="name of the sniffer switch")
    r.add_argument("--keep-on", action="store_true", help="leave the sniffer on when exiting")
    r.set_defaults(fn=record)
    m = sub.add_parser("mark")
    m.add_argument("file")
    m.add_argument("text")
    m.set_defaults(fn=mark)
    p = sub.add_parser("report")
    p.add_argument("file")
    p.add_argument("--vars")
    p.add_argument("--baseline", type=float, help="override the recording's baseline seconds")
    p.add_argument("--all", action="store_true")
    p.set_defaults(fn=report)

    def live(name, fn, help_):
        s = sub.add_parser(name, help=help_)
        s.add_argument("host")
        s.add_argument("--vars", help="rego1000-vX.yaml or -variables.txt for variable names")
        s.add_argument("--card", type=lambda x: int(x, 16), default=0x3FE, help="card address (hex)")
        s.add_argument("--keep-on", action="store_true", help="leave the sniffer on when exiting")
        s.set_defaults(fn=fn)
        return s

    s = live("read", cmd_read, "read variables")
    s.add_argument("var", nargs="+", help="variable name (needs --vars) or hex index")
    s = live("write", cmd_write, "write a variable")
    s.add_argument("var")
    s.add_argument("value", help="raw value, e.g. 3, -1 or 0x10")
    s.add_argument("--len", type=int, choices=(1, 2, 4), help="size in bytes if it can't be read first")
    s.add_argument("--settle", type=float, default=0.5, help="seconds before reading back")
    s.add_argument("--yes", action="store_true", help="don't ask")
    s = live("send", cmd_send, "send a raw frame and show the traffic after it")
    s.add_argument("id", help="29-bit CAN ID in hex")
    s.add_argument("bytes", nargs="*", help="data bytes in hex (with --rtr: optional DLC)")
    s.add_argument("--rtr", action="store_true", help="remote request instead of a data frame")
    s.add_argument("--listen", type=float, default=3, help="seconds of traffic to show")
    s.add_argument("--yes", action="store_true", help="don't ask before a data frame")
    s = live("scan", cmd_scan, "read every variable to a JSON file")
    s.add_argument("-o", "--output", required=True)
    s.add_argument("--first", help="hex index to start at (default: every variable in --vars)")
    s.add_argument("--last", help="hex index to stop at")
    s.add_argument("--timeout", type=float, default=0.5)
    s.add_argument("--delay", type=float, default=0.1,
                   help="seconds between reads (default 0.1); fast back-to-back reads seemed to upset the controller")
    s = sub.add_parser("dump", help="dump the controller's variable table with the dump button")
    s.add_argument("host", nargs="?", help="device address (not needed with --from-log)")
    s.add_argument("--version", required=True, help="Rego firmware version for the file names, e.g. 3.14.0")
    s.add_argument("--suffix", help="REGO_CAN_SUFFIX for the YAML (default: the one in an existing file)")
    s.add_argument("--button", default="Dump variable table", help="name of the dump button")
    s.add_argument("--out-dir", default=str(pathlib.Path(__file__).resolve().parent.parent),
                   help="where to write the files (default: the repository)")
    s.add_argument("--timeout", type=float, default=180, help="seconds to wait for the dump")
    s.add_argument("--log", help="also save the device's log lines here")
    s.add_argument("--from-log", help="parse a saved log (`esphome logs` output or --log file) instead")
    s.add_argument("--force", action="store_true", help="write the files even if checks fail")
    s.set_defaults(fn=cmd_dump)
    d = sub.add_parser("diff", help="compare two scan files")
    d.add_argument("a")
    d.add_argument("b")
    d.add_argument("--ignore", help="regex of names to skip, e.g. 'TEMP|TIMER'")
    d.set_defaults(fn=cmd_diff)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
