#!/usr/bin/env python3
"""Run a list of CLI commands on many network devices over SSH.

Reads device addresses from one file and commands from another, opens an interactive
shell on each device (network OSes rarely support SSH "exec"), runs the commands in
order, and saves per-device output plus a summary.

Devices file (one per line; '#' comments and blank lines ignored):
    10.0.0.1
    10.0.0.2:2222
    switch-a.example.net

Commands file (one per line; lines starting with '#' and blank lines ignored):
    terminal length 0
    show version
    show interfaces status

Examples:
    export SSH_PASSWORD='...'
    ./netdev_ssh_runner.py -d devices.txt -c commands.txt -u admin
    ./netdev_ssh_runner.py -d devices.txt -c commands.txt -u admin --key-file ~/.ssh/id_rsa -w 20
    ./netdev_ssh_runner.py -d devices.txt -c commands.txt -u admin --enable --stop-on-error

Dependency: pip install paramiko
Exit codes: 0 all devices OK, 1 at least one device/command failed, 2 bad usage/input.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import os
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

try:
    import paramiko
except ImportError:
    sys.exit("paramiko is required: pip install paramiko")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][A-Za-z0-9]|\r")
PAGER_RE = re.compile(r"(--\s*more\s*--|-{2,}\s*more\s*-{2,}|\(press any key[^)]*\)|<--- more --->)", re.I)
DEFAULT_PROMPT_RE = r"[\w.\-()/:@~\[\] ]{1,80}[#>$%]\s?$"
DEFAULT_ERROR_RE = r"(?i)(% ?invalid|invalid input|unknown command|unrecognized command|syntax error|ambiguous command|incomplete command)"
print_lock = threading.Lock()


@dataclass
class CommandResult:
    command: str
    output: str
    ok: bool
    reason: str = ""
    seconds: float = 0.0


@dataclass
class DeviceResult:
    host: str
    port: int
    ok: bool = False
    error: str = ""
    seconds: float = 0.0
    commands: list[CommandResult] = field(default_factory=list)


def log(msg: str) -> None:
    with print_lock:
        print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def read_lines(path: Path, label: str) -> list[str]:
    try:
        raw = path.read_text().splitlines()
    except OSError as exc:
        sys.exit(f"Cannot read {label} file {path}: {exc}")
    lines = [ln.strip() for ln in raw]
    return [ln for ln in lines if ln and not ln.startswith("#")]


def parse_devices(lines: list[str], default_port: int) -> list[tuple[str, int]]:
    devices: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for line in lines:
        host, port = line, default_port
        if line.count(":") == 1:
            host, p = line.split(":")
            if not p.isdigit():
                sys.exit(f"Invalid port in devices file entry: {line!r}")
            port = int(p)
        entry = (host.strip(), port)
        if entry not in seen:
            seen.add(entry)
            devices.append(entry)
    return devices


def clean(text: str) -> str:
    return ANSI_RE.sub("", text)


def last_line(buf: str) -> str:
    return buf.rsplit("\n", 1)[-1]


class Session:
    """Interactive shell wrapper that reads until the device prompt reappears."""

    def __init__(self, chan: paramiko.Channel, prompt_re: re.Pattern[str], cmd_timeout: float):
        self.chan = chan
        self.prompt_re = prompt_re
        self.cmd_timeout = cmd_timeout

    def read_until_prompt(self, timeout: float) -> tuple[str, bool]:
        buf = ""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.chan.recv_ready():
                buf += clean(self.chan.recv(65535).decode("utf-8", errors="replace"))
                tail = last_line(buf)
                if PAGER_RE.search(tail):
                    self.chan.send(" ")
                    buf = PAGER_RE.sub("", buf)
                    continue
                if self.prompt_re.search(tail):
                    time.sleep(0.15)
                    if not self.chan.recv_ready():
                        return buf, True
            elif self.chan.closed or self.chan.exit_status_ready():
                return buf, bool(self.prompt_re.search(last_line(buf)))
            else:
                time.sleep(0.05)
        return buf, False

    def send_line(self, text: str) -> None:
        self.chan.send(text + "\n")

    def run_command(self, command: str) -> tuple[str, bool]:
        self.send_line(command)
        raw, found = self.read_until_prompt(self.cmd_timeout)
        lines = raw.split("\n")
        if lines and command.strip() in lines[0]:
            lines = lines[1:]
        text = "\n".join(lines)
        if found:
            text = text.rsplit("\n", 1)[0] if "\n" in text else ""
        return text.strip("\n"), found


def run_device(host: str, port: int, args: argparse.Namespace, commands: list[str],
               password: str | None, enable_password: str | None) -> DeviceResult:
    result = DeviceResult(host=host, port=port)
    started = time.monotonic()
    prompt_re = re.compile(args.prompt_regex)
    error_re = re.compile(args.error_regex) if args.error_regex else None

    for attempt in range(1, args.retries + 2):
        client = paramiko.SSHClient()
        if args.known_hosts:
            client.load_host_keys(args.known_hosts)
            client.set_missing_host_key_policy(paramiko.RejectPolicy())
        else:
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                host, port=port, username=args.username, password=password,
                key_filename=args.key_file, passphrase=args.key_passphrase,
                timeout=args.connect_timeout, banner_timeout=args.connect_timeout,
                auth_timeout=args.connect_timeout, look_for_keys=not args.key_file and not password,
                allow_agent=not password,
            )
            chan = client.invoke_shell(width=511, height=1000)
            session = Session(chan, prompt_re, args.command_timeout)
            banner, ready = session.read_until_prompt(args.login_timeout)
            if not ready:
                raise TimeoutError(f"no device prompt after login (got: {banner[-120:]!r})")

            if args.enable and last_line(banner).rstrip().endswith(">"):
                session.send_line("enable")
                prompt_text, _ = session.read_until_prompt(5)
                if re.search(r"password", prompt_text, re.I):
                    session.send_line(enable_password or password or "")
                    _, ready = session.read_until_prompt(args.login_timeout)
                    if not ready:
                        raise PermissionError("enable mode not reached")

            for command in commands:
                t0 = time.monotonic()
                output, found = session.run_command(command)
                ok, reason = True, ""
                if not found:
                    ok, reason = False, f"timeout after {args.command_timeout}s waiting for prompt"
                elif error_re and error_re.search(output):
                    ok, reason = False, "device reported an error"
                result.commands.append(CommandResult(command, output, ok, reason, time.monotonic() - t0))
                if not ok and args.stop_on_error:
                    break
                if not found:
                    break

            result.ok = bool(result.commands) and all(c.ok for c in result.commands) \
                and len(result.commands) == len(commands)
            if not result.ok and not result.error:
                result.error = next((f"{c.command!r}: {c.reason}" for c in result.commands if not c.ok),
                                    "not all commands executed")
            break
        except paramiko.AuthenticationException as exc:
            result.error = f"authentication failed: {exc}"
            break
        except (paramiko.SSHException, socket.error, TimeoutError, PermissionError, EOFError) as exc:
            result.error = f"{type(exc).__name__}: {exc}"
            if attempt <= args.retries:
                log(f"{host}: {result.error}; retry {attempt}/{args.retries}")
                time.sleep(min(2 * attempt, 10))
                continue
        finally:
            client.close()

    result.seconds = time.monotonic() - started
    return result


def save_device_log(outdir: Path, result: DeviceResult) -> Path:
    safe = re.sub(r"[^\w.\-]", "_", f"{result.host}_{result.port}" if result.port != 22 else result.host)
    path = outdir / f"{safe}.log"
    parts = [f"### {result.host}:{result.port}  status={'OK' if result.ok else 'FAILED'}  "
             f"error={result.error or '-'}  duration={result.seconds:.1f}s\n"]
    for c in result.commands:
        flag = "" if c.ok else f"  [FAILED: {c.reason}]"
        parts.append(f"\n=== {c.command}{flag} ===\n{c.output}\n")
    path.write_text("".join(parts))
    return path


def write_summary(outdir: Path, results: list[DeviceResult]) -> None:
    with (outdir / "summary.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["host", "port", "status", "commands_run", "commands_failed", "seconds", "error"])
        for r in results:
            w.writerow([r.host, r.port, "OK" if r.ok else "FAILED", len(r.commands),
                        sum(1 for c in r.commands if not c.ok), f"{r.seconds:.1f}", r.error])
    (outdir / "summary.json").write_text(json.dumps([asdict(r) for r in results], indent=2))


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-d", "--devices-file", required=True, type=Path, help="File with device IPs/hostnames")
    p.add_argument("-c", "--commands-file", required=True, type=Path, help="File with commands to run")
    p.add_argument("-u", "--username", default=os.environ.get("SSH_USERNAME"), help="Default: $SSH_USERNAME")
    p.add_argument("-p", "--password", default=os.environ.get("SSH_PASSWORD"),
                   help="Default: $SSH_PASSWORD, else prompted (avoid passing on the command line)")
    p.add_argument("--key-file", help="Private key for key-based auth")
    p.add_argument("--key-passphrase", default=os.environ.get("SSH_KEY_PASSPHRASE"))
    p.add_argument("--port", type=int, default=22, help="Default SSH port")
    p.add_argument("--enable", action="store_true", help="Enter privileged mode ('enable') if prompt ends with '>'")
    p.add_argument("--enable-password", default=os.environ.get("ENABLE_PASSWORD"),
                   help="Default: $ENABLE_PASSWORD, else the login password")
    p.add_argument("-w", "--workers", type=int, default=10, help="Parallel devices")
    p.add_argument("--connect-timeout", type=float, default=15)
    p.add_argument("--login-timeout", type=float, default=20, help="Seconds to wait for first prompt")
    p.add_argument("--command-timeout", type=float, default=60, help="Seconds to wait per command")
    p.add_argument("--retries", type=int, default=1, help="Reconnect attempts on connection errors")
    p.add_argument("--prompt-regex", default=DEFAULT_PROMPT_RE, help="Regex matching the device prompt line")
    p.add_argument("--error-regex", default=DEFAULT_ERROR_RE, help="Output regex marking a command failed ('' to disable)")
    p.add_argument("--stop-on-error", action="store_true", help="Stop a device's commands after the first failure")
    p.add_argument("--known-hosts", help="known_hosts file; enables strict host key checking")
    p.add_argument("-o", "--output-dir", type=Path, help="Default: ./netdev-output/<timestamp>")
    p.add_argument("--dry-run", action="store_true", help="Show devices and commands, do not connect")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    devices = parse_devices(read_lines(args.devices_file, "devices"), args.port)
    commands = read_lines(args.commands_file, "commands")
    if not devices:
        print("No devices found in devices file.", file=sys.stderr)
        return 2
    if not commands:
        print("No commands found in commands file.", file=sys.stderr)
        return 2
    if args.workers < 1:
        print("--workers must be >= 1", file=sys.stderr)
        return 2

    log(f"{len(devices)} device(s), {len(commands)} command(s)")
    if args.dry_run:
        for host, port in devices:
            print(f"{host}:{port}")
        print("--- commands ---")
        print("\n".join(commands))
        return 0

    if not args.username:
        args.username = input("Username: ")
    password = args.password
    if password is None and not args.key_file:
        password = getpass.getpass(f"Password for {args.username}: ")

    outdir = args.output_dir or Path("netdev-output") / datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir.mkdir(parents=True, exist_ok=True)

    results: list[DeviceResult] = []
    with ThreadPoolExecutor(max_workers=min(args.workers, len(devices))) as pool:
        futures = {pool.submit(run_device, h, p, args, commands, password, args.enable_password): (h, p)
                   for h, p in devices}
        for fut in as_completed(futures):
            host, port = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:  # keep one bad device from aborting the batch
                res = DeviceResult(host=host, port=port, error=f"unexpected {type(exc).__name__}: {exc}")
            save_device_log(outdir, res)
            results.append(res)
            log(f"{host}:{port} {'OK' if res.ok else 'FAILED - ' + res.error} ({res.seconds:.1f}s)")

    order = {d: i for i, d in enumerate(devices)}
    results.sort(key=lambda r: order[(r.host, r.port)])
    write_summary(outdir, results)
    failed = [r for r in results if not r.ok]
    log(f"Done: {len(results) - len(failed)} OK, {len(failed)} failed. Output in {outdir}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
