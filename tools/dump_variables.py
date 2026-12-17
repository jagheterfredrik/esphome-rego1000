#!/usr/bin/env python3
"""Dump the Rego's variable table and write rego1000-v<version>-variables.txt and rego1000-v<version>.yaml.

The device needs the dump button (see README "Dumping the variable table") and web_server, and its logger level
must be INFO or more verbose. The script streams the device's logs with `esphome logs`, presses the button
through the web server, checks the result and writes the two files.

    python3 tools/dump_variables.py rego1000-v3.14.0.yaml --device 192.168.1.50 --version 3.14.0

Without web_server, pass --no-press and press the button yourself (for example in Home Assistant) once the logs
are streaming. --from-log parses a saved `esphome logs` output instead of a device.
Only the Python standard library and ESPHome's own command-line tool are used.
"""

import argparse
import pathlib
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

ANSI = re.compile(r"\x1b\[[0-9;]*m")
DUMP_LINE = re.compile(r"\[rego\.dump(?::\d+)?\]:\s?(.*)$")
VAR_LINE = re.compile(r"^0x([0-9A-Fa-f]{4}): (\S+)$")
RESULT_LINE = re.compile(r"^DUMP RESULT ok=(\d) records=(\d+) expected=(-?\d+)$")
DEVICE_LOG = re.compile(r"\[[EWICDV]\]\[")
SUFFIX_LINE = re.compile(r'^\s*REGO_CAN_SUFFIX:\s*"?([0-9A-Fa-f]+)"?\s*$', re.M)


class DumpParser:
    """Collects the button's output from log lines."""

    def __init__(self):
        self.in_list = False
        self.variables = []
        self.result = None
        self.summary = []

    def feed(self, line):
        """Returns True once the DUMP RESULT line has been seen."""
        m = DUMP_LINE.search(ANSI.sub("", line).rstrip())
        if not m:
            return False
        text = m.group(1).strip()
        if text == "DUMP LIST BEGIN":
            self.in_list, self.variables = True, []
        elif text == "DUMP LIST END":
            self.in_list = False
        elif self.in_list:
            v = VAR_LINE.match(text)
            if v:
                self.variables.append((int(v.group(1), 16), v.group(2)))
        elif RESULT_LINE.match(text):
            ok, records, expected = RESULT_LINE.match(text).groups()
            self.result = (ok == "1", int(records), int(expected))
            return True
        else:
            self.summary.append(text)
        return False

    def problems(self):
        if self.result is None:
            return ["no DUMP RESULT line: the dump did not finish, or the button firmware is older than this script"]
        ok, records, expected = self.result
        out = []
        if not ok:
            out.append("the device reported the dump as failed (see the summary above)")
        if len(self.variables) != records:
            out.append(f"received {len(self.variables)} list lines but the device parsed {records} records "
                       "(log lines lost between the device and this script?)")
        if expected >= 0 and records != expected:
            out.append(f"{records} records, but the controller reported {expected}")
        indexes = [i for i, _ in self.variables]
        if len(set(indexes)) != len(indexes):
            out.append("duplicate variable indexes in the list")
        return out


def find_esphome(explicit):
    if explicit:
        return [explicit]
    here = pathlib.Path(__file__).resolve().parent.parent
    for candidate in (here / ".venv" / "bin" / "esphome", shutil.which("esphome")):
        if candidate and pathlib.Path(candidate).exists():
            return [str(candidate)]
    return [sys.executable, "-m", "esphome"]


def press_button(device, port, name):
    url = f"http://{device}:{port}/button/{urllib.parse.quote(name)}/press"
    req = urllib.request.Request(url, data=b"", method="POST", headers={"Content-Length": "0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status


def stream_device(args, parser):
    cmd = find_esphome(args.esphome) + ["logs", str(args.config), "--device", args.device]
    print(f"Starting: {' '.join(cmd)}", file=sys.stderr)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                            cwd=args.config.parent, errors="replace")
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(l) for l in proc.stdout] + [lines.put(None)], daemon=True).start()
    raw = open(args.log, "w") if args.log else None
    pressed = False
    deadline = time.monotonic() + args.timeout
    try:
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=1)
            except queue.Empty:
                continue
            if line is None:
                raise SystemExit("esphome logs exited before the dump finished")
            if raw:
                raw.write(line)
            if not pressed and DEVICE_LOG.search(ANSI.sub("", line)):
                pressed = True
                time.sleep(1)
                if args.no_press:
                    print(f'Connected. Press "{args.button}" now.', file=sys.stderr)
                else:
                    try:
                        status = press_button(args.device, args.web_port, args.button)
                        print(f'Pressed "{args.button}" (HTTP {status}); the dump takes about 10 seconds',
                              file=sys.stderr)
                    except Exception as e:  # noqa: BLE001 - any failure: let the user press it
                        print(f'Could not press "{args.button}" through the web server ({e}). '
                              "Press it yourself now.", file=sys.stderr)
            if parser.feed(line):
                return
        raise SystemExit(f"timed out after {args.timeout} s waiting for the dump")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        if raw:
            raw.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config", type=pathlib.Path, help="ESPHome config of the device, as for `esphome logs`")
    ap.add_argument("--version", required=True, help="Rego firmware version for the file names, e.g. 3.14.0")
    ap.add_argument("--device", help="device address (IP or hostname); required unless --from-log")
    ap.add_argument("--suffix", help="REGO_CAN_SUFFIX for the YAML; defaults to the one in an existing "
                                     "rego1000-v<version>.yaml")
    ap.add_argument("--button", default="Dump variable table", help="name of the dump button")
    ap.add_argument("--web-port", type=int, default=80)
    ap.add_argument("--no-press", action="store_true", help="press the button yourself")
    ap.add_argument("--out-dir", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent,
                    help="where to write the files (default: the repository)")
    ap.add_argument("--esphome", help="esphome executable (default: .venv/bin/esphome, then PATH)")
    ap.add_argument("--timeout", type=int, default=180, help="seconds to wait for the dump")
    ap.add_argument("--log", type=pathlib.Path, help="also save the raw log here")
    ap.add_argument("--from-log", type=pathlib.Path, help="parse a saved `esphome logs` output instead")
    ap.add_argument("--force", action="store_true", help="write the files even if checks fail")
    args = ap.parse_args()
    args.config = args.config.resolve()

    txt_path = args.out_dir / f"rego1000-v{args.version}-variables.txt"
    yaml_path = args.out_dir / f"rego1000-v{args.version}.yaml"
    suffix = args.suffix
    if suffix is None and yaml_path.exists():
        m = SUFFIX_LINE.search(yaml_path.read_text())
        suffix = m.group(1) if m else None
    if suffix is None:
        ap.error(f"--suffix is required: {yaml_path.name} does not exist yet. It is the last three hex digits of "
                 "the CAN IDs the controller broadcasts its outputs on (\"270\" on v3.x, \"260\" on v1.12.1); "
                 "the sniffer in README \"Finding unknown variables\" shows them")
    if not re.fullmatch(r"[0-9A-Fa-f]{3}", suffix):
        ap.error(f"--suffix {suffix!r} should be three hex digits")

    parser = DumpParser()
    if args.from_log:
        for line in args.from_log.read_text(errors="replace").splitlines():
            if parser.feed(line):
                break
    else:
        if not args.device:
            ap.error("--device is required unless --from-log is given")
        stream_device(args, parser)

    for line in parser.summary:
        print(f"  {line}", file=sys.stderr)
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


if __name__ == "__main__":
    main()
