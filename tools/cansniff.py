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
  # (see README "Dumping the variable table")
  python3 tools/cansniff.py dump heatpump-logger.local --version 1.12.1

If web_server has "auth:", add --user NAME (or set CANSNIFF_USER). The password is read from
CANSNIFF_PASSWORD, or asked for.

Reads are paced (--delay) so the controller is not flooded with requests.
read/write/send/scan use the package's "CAN command" text entity and turn the sniffer
on while they run. Writes go straight to the heat pump's controller: a wrong value can
change how it runs, and some variables trigger actions (RESET_LARMINFO restarted ours).
"""
import argparse
import getpass
import json
import os
import pathlib
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

LOG_RE = re.compile(r"\[cansniff[^\]]*\]:\s*(.*)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # colours, and control characters from the network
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


AUTH = None  # (user, password) for web_server's auth, set in main()


def open_url(req, timeout):
    """urlopen that answers a Digest challenge. Not Basic: that would send the password in clear text to
    whatever answers on the address. No shared state: the reader thread uses it too."""
    if AUTH is None:
        return urllib.request.urlopen(req, timeout=timeout)
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, req if isinstance(req, str) else req.full_url, *AUTH)
    try:
        return urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr)).open(req, timeout=timeout)
    except (ValueError, urllib.error.HTTPError) as e:
        if isinstance(e, urllib.error.HTTPError) and "basic" not in str(e.headers.get("WWW-Authenticate")).lower():
            raise
        raise OSError("the device asks for basic auth; set 'type: digest' under web_server auth") from e


def post(host, path):
    req = urllib.request.Request(f"http://{host}{path}", data=b"", method="POST")
    try:
        with open_url(req, 5) as r:
            return r.status
    except Exception as e:  # noqa: BLE001 - only reported
        return str(e)


def sse_lines(host):
    with open_url(f"http://{host}/events", 60) as r:
        event = None
        for raw in r:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:") and event == "log":
                yield line[5:].lstrip()


def is_error(msg):
    return "Bad command" in msg or "FAILED" in msg or "ignored" in msg


class Bus:
    """Live connection to the ESP: frames from the log stream, frames out via "CAN command"."""

    def __init__(self, host, switch="CAN sniffer", command="CAN command", keep_on=False):
        self.host, self.switch, self.command_name, self.keep_on = host, switch, command, keep_on
        self.q = queue.Queue()
        self.ready = threading.Event()
        self.error = "timed out"
        threading.Thread(target=self._reader, daemon=True).start()
        if not self.ready.wait(10):
            raise SystemExit(f"no event stream from http://{host}/events: {self.error}")
        status = post(host, "/switch/" + urllib.parse.quote(switch) + "/turn_on")
        if status != 200:
            raise SystemExit(f"could not turn on the '{switch}' switch: {status}")
        time.sleep(0.2)

    def _reader(self):
        while True:
            try:
                with open_url(f"http://{self.host}/events", 60) as r:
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
            except urllib.error.HTTPError as e:
                self.error = f"{e} (login needed or wrong? see --user)" if e.code == 401 else str(e)
                time.sleep(1)
            except Exception as e:  # noqa: BLE001 - reconnect
                self.error = str(e)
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
            if item[0] == "msg" and is_error(item[1]):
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
        idx = int(text, 16)
    except ValueError:
        raise SystemExit(f"unknown variable '{text}' (give a hex index, or --vars for names)") from None
    if not 0 <= idx <= 0xFFF:
        # The index has 12 bits in the CAN ID; more would address something else
        raise SystemExit(f"variable index {text} is out of range (0-FFF hex)")
    return idx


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
        if old and args.len and args.len != len(old):
            raise SystemExit(f"{idx:#06x} is {len(old)} byte(s), not {args.len}; nothing written")
        size = len(old) if old else args.len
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
        for item in bus.events(args.settle):
            if item[0] == "msg" and is_error(item[1]):
                raise SystemExit(f"not written, ESP: {item[1]}")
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


# "status" line without lost frames (-1 = the driver does not count them) and not bus-off
STATUS_OK = re.compile(r"^status missed=(0|-1) overrun=(0|-1) bus_off=0 ")
MEM_LINE = re.compile(r"^MEM ([0-9A-F]{8}) ([0-9A-F]+)$")
MEM_DONE = re.compile(r"^MEM DONE ptr=([0-9A-F]+) len=(\d+) got=(\d+) end=(\d) missed=(-?\d+)$")
SUFFIX_LINE = re.compile(r'^\s*REGO_CAN_SUFFIX:\s*"?([0-9A-Fa-f]+)"?\s*$', re.M)
DUMP_INFO_IDX, DUMP_HDR_LEN = 0x7F5, 18


def read_mem_chunk(bus, ptr, n, tries=3, timeout=10.0):
    """One "mem" command: returns (bytes, end) where end means the controller sent the table's last frame."""
    problem = None
    for attempt in range(tries):
        if attempt:
            print(f"  retrying {ptr:#x}: {problem}", file=sys.stderr, flush=True)
            time.sleep(1)
        bus.drain()
        bus.command(f"mem {ptr:X} {n:X}")
        lines, done = {}, None
        for item in bus.events(timeout):
            if item[0] != "msg":
                continue
            if m := MEM_LINE.match(item[1]):
                lines[int(m.group(1), 16)] = bytes.fromhex(m.group(2))
            elif m := MEM_DONE.match(item[1]):
                done = m
                break
            elif is_error(item[1]) or "already running" in item[1]:
                raise SystemExit(f"ESP: {item[1]} (is can-sniffer.yaml up to date on the ESP?)")
        if done is None:
            problem = "no MEM DONE line"
            continue
        got, end, missed = int(done.group(3)), done.group(4) == "1", int(done.group(5))
        data, at = bytearray(), ptr
        while at in lines:
            data += lines[at]
            at += len(lines[at])
        if len(data) != got:
            problem = f"{len(data)} of {got} bytes reached this computer (log lines lost)"
        elif missed > 0:
            problem = f"the ESP's CAN driver dropped {missed} frames"
        elif got < n and not end:
            problem = f"only {got} of {n} bytes and no end-of-table frame"
        else:
            return bytes(data), end
    raise SystemExit(f"memory read at {ptr:#x} failed {tries} times: {problem}")


def read_mem(bus, ptr, total, chunk, delay, stop_at_end=True):
    out = bytearray()
    while len(out) < total:
        n = min(chunk, total - len(out))
        data, end = read_mem_chunk(bus, ptr + len(out), n)
        out += data
        print(f"  {len(out)}/{total} bytes", file=sys.stderr, flush=True)
        if (end and stop_at_end) or not data:
            break
        time.sleep(delay)
    return bytes(out)


def cmd_mem(args):
    bus = Bus(args.host, keep_on=args.keep_on)
    try:
        data = read_mem(bus, int(args.ptr, 16), int(args.len, 16), args.chunk, args.delay, stop_at_end=False)
    finally:
        bus.close()
    with open(args.output, "wb") as f:
        f.write(data)
    print(f"{len(data)} bytes to {args.output}")


def table_info(bus):
    """Size and record count of the variable table: RTR on index 0x7F5."""
    bus.drain()
    bus.command(f"rtr {DUMP_INFO_IDX << 14 | 0x3FE0:08X}")
    for item in bus.events(2):
        if item[0] != "frame" or item[2]:
            continue
        cid, data = item[1], item[3]
        if (cid & 0x3FFF) == 0x3FE0 and (cid >> 14) & 0xFFF == DUMP_INFO_IDX and (cid >> 26) & 7 not in (1, 3) \
                and len(data) >= 6:
            b = bytes(int(x, 16) for x in data)
            return int.from_bytes(b[0:4], "big"), int.from_bytes(b[4:6], "big")
    return None


def parse_table(data):
    """Records: idx[2] unknown[7] max[4] min[4] name_length[1], then the zero-terminated name."""
    out, pos = [], 0
    while len(data) - pos >= DUMP_HDR_LEN:
        r = data[pos:]
        n = r[DUMP_HDR_LEN - 1]
        if len(r) < DUMP_HDR_LEN + n:
            break
        name = r[DUMP_HDR_LEN:DUMP_HDR_LEN + n].rstrip(b"\0")
        if not re.fullmatch(rb"[A-Za-z0-9_ .+/-]+", name):  # it goes into a YAML file
            raise SystemExit(f"record at byte {pos} does not parse (lost data or a different format)")
        out.append((int.from_bytes(r[0:2], "big"), name.decode("ascii")))
        pos += DUMP_HDR_LEN + n
    return out, len(data) - pos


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

    info = None
    if args.from_raw:
        data = pathlib.Path(args.from_raw).read_bytes()
    else:
        if not args.host:
            raise SystemExit("give the device address, or --from-raw")
        bus = Bus(args.host, keep_on=args.keep_on)
        try:
            info = table_info(bus)
            if info:
                print(f"Table: {info[0]} bytes, {info[1]} records (reported by the controller)", file=sys.stderr)
            else:
                print("No size/count reply; reading until the end-of-table frame", file=sys.stderr)
            data = read_mem(bus, 0, info[0] if info else 0x40000, args.chunk, args.delay)
        finally:
            bus.close()
        if args.raw:
            pathlib.Path(args.raw).write_bytes(data)

    variables, leftover = parse_table(data)
    problems = []
    if leftover:
        problems.append(f"{leftover} bytes after the last whole record")
    if info and len(data) != info[0]:
        problems.append(f"read {len(data)} bytes, but the controller reported {info[0]}")
    if info and len(variables) != info[1]:
        problems.append(f"{len(variables)} records, but the controller reported {info[1]}")
    indexes = [i for i, _ in variables]
    if len(set(indexes)) != len(indexes):
        problems.append("duplicate variable indexes")
    if not variables:
        problems.append("no records")
    for p in problems:
        print(f"ERROR: {p}", file=sys.stderr)
    if problems and not args.force:
        raise SystemExit("No files written (use --force to write them anyway)")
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
                        if not STATUS_OK.match(msg):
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
    s = live("mem", cmd_mem, "read the controller's memory to a file (the 'mem' command)")
    s.add_argument("ptr", help="start, hex (0 is the start of the variable table)")
    s.add_argument("len", help="bytes to read, hex")
    s.add_argument("-o", "--output", required=True)
    s = sub.add_parser("dump", help="dump the variable table to rego1000-v<version>-variables.txt and .yaml")
    s.add_argument("host", nargs="?", help="device address (not needed with --from-raw)")
    s.add_argument("--keep-on", action="store_true", help="leave the sniffer on when exiting")
    s.set_defaults(fn=cmd_dump)
    s.add_argument("--version", required=True, help="Rego firmware version for the file names, e.g. 3.14.0")
    s.add_argument("--suffix", help="REGO_CAN_SUFFIX for the YAML (default: the one in an existing file)")
    s.add_argument("--out-dir", default=str(pathlib.Path(__file__).resolve().parent.parent),
                   help="where to write the files (default: the repository)")
    s.add_argument("--raw", help="also save the table's raw bytes here")
    s.add_argument("--from-raw", help="parse bytes saved with --raw instead of reading the device")
    s.add_argument("--force", action="store_true", help="write the files even if checks fail")
    for c in ("mem", "dump"):
        sub.choices[c].add_argument("--chunk", type=lambda x: int(x, 0), default=0x800,
                                    help="bytes per read (default 0x800; the most the controller accepts is 0x4E20)")
        sub.choices[c].add_argument("--delay", type=float, default=0.2, help="seconds between reads (default 0.2)")
    d = sub.add_parser("diff", help="compare two scan files")
    d.add_argument("a")
    d.add_argument("b")
    d.add_argument("--ignore", help="regex of names to skip, e.g. 'TEMP|TIMER'")
    d.set_defaults(fn=cmd_diff)
    for name, s in sub.choices.items():
        if name not in ("mark", "report", "diff"):
            s.add_argument("--user", default=os.environ.get("CANSNIFF_USER"), help="web_server auth user name")
    args = ap.parse_args()
    if getattr(args, "user", None):
        global AUTH
        password = os.environ.get("CANSNIFF_PASSWORD")
        AUTH = (args.user, getpass.getpass("web_server password: ") if password is None else password)
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
