#!/usr/bin/env python3
"""
One-command HyperGator Web Replay + VS Code Bridge bootstrap.

This script is intentionally an orchestrator. It keeps the moving pieces
separate:

1. hypergator_replay.py handles Open OnDemand, VS Code tunnel login, and local
   VS Code connection.
2. hpg_bridge_client.py talks to the VS Code extension over the forwarded port.
3. devtunnel connect is used only when the local 127.0.0.1 bridge port is not
   already listening.
4. Optional Codex exec launch receives a prompt that tells Codex to use
   hpg_bridge_client.py for remote HyperGator commands.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from hpg_config import DEFAULT_CONFIG_PATH, config_value, load_config


ROOT = Path(__file__).resolve().parent
DEFAULT_SESSION_URL = "https://ondemand.rc.ufl.edu/pun/sys/dashboard/batch_connect/sessions"
DEFAULT_BRIDGE_PORT = 8765
DEFAULT_TUNNEL_LABEL = "your-vscode-tunnel-name"
AUTO_DIR = ROOT / ".hypergator_auto"
PROMPT_PATH = AUTO_DIR / "codex-hpg-prompt.md"
BRIDGE_CLIENT_CONFIG = AUTO_DIR / "bridge-client.json"


def log(message: str) -> None:
    print(f"[hpg-auto] {message}", flush=True)


def quote_cmd(parts: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(parts)
    return " ".join(shlex.quote(part) for part in parts)


def run_checked(parts: list[str], *, cwd: Path = ROOT, dry_run: bool = False) -> None:
    log(quote_cmd(parts))
    if dry_run:
        return
    completed = subprocess.run(parts, cwd=str(cwd))
    if completed.returncode != 0:
        raise SystemExit(completed.returncode)


def python_executable() -> str:
    venv_python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


def tcp_listening(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def listener_pids(port: int) -> set[int]:
    completed = subprocess.run(
        ["netstat", "-ano", "-p", "tcp"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pids: set[int] = set()
    marker = f":{port}"
    for line in completed.stdout.splitlines():
        if marker not in line or "LISTENING" not in line.upper():
            continue
        parts = line.split()
        if len(parts) >= 5:
            try:
                pids.add(int(parts[-1]))
            except ValueError:
                pass
    return pids


def process_name(pid: int) -> str:
    if os.name == "nt":
        completed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        line = completed.stdout.strip().splitlines()
        if not line or "INFO:" in line[0]:
            return ""
        try:
            return next(iter(__import__("csv").reader([line[0]])))[0]
        except Exception:
            return line[0].split(",", 1)[0].strip('"')

    completed = subprocess.run(
        ["ps", "-p", str(pid), "-o", "comm="],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return completed.stdout.strip()


def repair_stale_devtunnel(port: int, dry_run: bool) -> bool:
    repaired = False
    for pid in listener_pids(port):
        name = process_name(pid).lower()
        if "devtunnel" not in name:
            log(f"Port {port} is owned by PID {pid} ({name or 'unknown'}); leaving it alone.")
            continue
        log(f"Stopping stale devtunnel listener on port {port}: PID {pid} ({name}).")
        repaired = True
        if dry_run:
            continue
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                os.kill(pid, 15)
        except OSError as exc:
            log(f"Could not stop PID {pid}: {exc}")
    if repaired and not dry_run:
        time.sleep(2)
    return repaired


def bridge_base_url(args: argparse.Namespace) -> str:
    if getattr(args, "resolved_bridge_url", ""):
        return args.resolved_bridge_url.rstrip("/")
    if args.bridge_url:
        return args.bridge_url.rstrip("/")
    if BRIDGE_CLIENT_CONFIG.exists():
        try:
            saved = json.loads(BRIDGE_CLIENT_CONFIG.read_text(encoding="utf-8"))
            if saved.get("url"):
                return str(saved["url"]).rstrip("/")
        except Exception:
            pass
    return f"http://127.0.0.1:{args.bridge_port}"


def local_bridge_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def is_local_bridge_url(url: str) -> bool:
    normalized = url.lower().rstrip("/")
    return normalized.startswith("http://127.0.0.1:") or normalized.startswith("http://localhost:")


def bridge_health(python: str, base_url: str, timeout: int = 8) -> bool:
    health = subprocess.run(
        [
            python,
            "hpg_bridge_client.py",
            "--url",
            base_url,
            "--timeout",
            str(timeout),
            "health",
        ],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if health.returncode == 0:
        log("Bridge health OK.")
        print(health.stdout, end="")
        status = subprocess.run(
            [
                python,
                "hpg_bridge_client.py",
                "--url",
                base_url,
                "--timeout",
                str(timeout),
                "status",
            ],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        print(status.stdout, end="")
        if status.returncode != 0:
            log("Bridge health responded, but authenticated status failed. Check the saved bridge token.")
            return False
        try:
            payload = json.loads(status.stdout)
        except json.JSONDecodeError:
            log("Bridge status did not return JSON.")
            return False
        if not payload.get("remoteName"):
            log("Bridge responded from a local VS Code window, not a remote HyperGator workspace.")
            return False
        log(f"Bridge remote workspace OK: {payload.get('remoteName')}.")
        return True
    log("Bridge health is not ready yet.")
    print(health.stdout, end="")
    return False


def find_tunnel_id(label: str) -> Optional[str]:
    devtunnel = find_devtunnel()
    if not devtunnel:
        return None
    listing_result = subprocess.run(
        [devtunnel, "list"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    listing = listing_result.stdout
    if listing_result.returncode != 0 and (
        "Login required" in listing or "Login token expired" in listing
    ):
        log("devtunnel login is expired while listing tunnels. Trying a browser-based GitHub login refresh.")
        if not refresh_devtunnel_login(devtunnel, dry_run=False):
            log("devtunnel login refresh failed; cannot list tunnels.")
            print(listing, end="")
            return None
        listing_result = subprocess.run(
            [devtunnel, "list"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        listing = listing_result.stdout
    tunnel_id = parse_tunnel_id(listing, label)
    if not tunnel_id:
        log(listing)
    return tunnel_id


def make_devtunnel_port_public(label: str, port: int, dry_run: bool) -> bool:
    devtunnel = find_devtunnel()
    if not devtunnel:
        log("devtunnel was not found; cannot set port visibility automatically.")
        return False
    tunnel_id = find_tunnel_id(label)
    if not tunnel_id:
        log(f"Could not find dev tunnel labelled {label!r}; cannot set port visibility automatically.")
        return False
    command = [devtunnel, "access", "create", tunnel_id, "-p", str(port), "--anonymous"]
    log(f"Setting devtunnel port {port} visibility to Public.")
    log(quote_cmd(command))
    if dry_run:
        return True
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    print(completed.stdout, end="")
    if completed.returncode == 0:
        return True
    if "Login required" in completed.stdout or "Login token expired" in completed.stdout:
        log("devtunnel login is expired. Trying a browser-based GitHub login refresh.")
        if refresh_devtunnel_login(devtunnel, dry_run=dry_run):
            retry = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            print(retry.stdout, end="")
            return retry.returncode == 0
        log(
            "devtunnel login could not be refreshed automatically. "
            "Run: devtunnel user login --github"
        )
    return False


def refresh_devtunnel_login(devtunnel: str, dry_run: bool) -> bool:
    command = [devtunnel, "user", "login", "--github"]
    log(quote_cmd(command))
    if dry_run:
        return True
    try:
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        log("devtunnel login did not complete within 90 seconds.")
        return False
    print(completed.stdout, end="")
    return completed.returncode == 0


def find_devtunnel() -> Optional[str]:
    found = shutil.which("devtunnel")
    if found:
        return found
    candidates = []
    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            candidates.append(
                Path(local_appdata)
                / "Microsoft"
                / "WinGet"
                / "Packages"
                / "Microsoft.devtunnel_Microsoft.Winget.Source_8wekyb3d8bbwe"
                / "devtunnel.exe"
            )
    else:
        candidates.extend([Path("/usr/local/bin/devtunnel"), Path.home() / ".local/bin/devtunnel"])
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


def parse_tunnel_id(list_output: str, label: str) -> Optional[str]:
    for line in list_output.splitlines():
        if label in line and not line.strip().lower().startswith("tunnel id"):
            parts = line.split()
            if parts:
                return parts[0]
    return None


def start_devtunnel(label: str, port: int, wait_seconds: int, dry_run: bool) -> Optional[subprocess.Popen]:
    devtunnel = find_devtunnel()
    if not devtunnel:
        log("devtunnel was not found. Install Microsoft Dev Tunnels CLI first.")
        return None

    if dry_run:
        log(f"Would run: {devtunnel} list")
        log(f"Would connect the tunnel labelled {label}.")
        return None

    listing = subprocess.run(
        [devtunnel, "list"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout
    tunnel_id = parse_tunnel_id(listing, label)
    if not tunnel_id:
        log(listing)
        log(f"No dev tunnel labelled {label!r} was found.")
        return None

    AUTO_DIR.mkdir(parents=True, exist_ok=True)
    stdout_path = AUTO_DIR / "devtunnel-connect.out.log"
    stderr_path = AUTO_DIR / "devtunnel-connect.err.log"
    stdout = stdout_path.open("a", encoding="utf-8", errors="replace")
    stderr = stderr_path.open("a", encoding="utf-8", errors="replace")

    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    log(f"Starting devtunnel connect {tunnel_id}.")
    process = subprocess.Popen(
        [devtunnel, "connect", tunnel_id],
        cwd=str(ROOT),
        stdout=stdout,
        stderr=stderr,
        **kwargs,
    )

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if tcp_listening("127.0.0.1", port):
            log(f"Local bridge port {port} is listening.")
            return process
        time.sleep(1)

    log(f"Local bridge port {port} did not start listening within {wait_seconds}s.")
    return process


def run_replay(args: argparse.Namespace, python: str) -> None:
    replay_args = [
        python,
        "hypergator_replay.py",
        "--session-url",
        args.session_url,
        "--browser",
        args.browser,
        "--tunnel-name",
        args.tunnel_name,
        "--remote-folder",
        args.remote_folder,
        "--tunnel-start-wait",
        str(args.tunnel_start_wait),
        "--step-wait",
        str(args.step_wait),
        "--device-code-timeout",
        str(args.device_code_timeout),
        "--device-code-poll",
        str(args.device_code_poll),
        "--cleanup-bridge-port",
        str(args.cleanup_bridge_port),
        "--queue-refresh-seconds",
        str(args.queue_refresh_seconds),
        "--remote-keepalive-seconds",
        str(args.remote_keepalive_seconds),
        "--auto-authorize-vscode",
        "--open-terminal",
    ]
    if args.require_device_code:
        replay_args.append("--require-device-code")
    if args.no_open_terminal:
        replay_args.remove("--open-terminal")
    run_checked(replay_args, dry_run=args.dry_run)


def ensure_bridge(args: argparse.Namespace, python: str) -> None:
    base_url = bridge_base_url(args)
    if bridge_health(python, base_url, timeout=5):
        args.resolved_bridge_url = base_url
        return

    if not is_local_bridge_url(base_url):
        if make_devtunnel_port_public(args.tunnel_name, args.bridge_port, args.dry_run):
            if bridge_health(python, base_url, timeout=8):
                args.resolved_bridge_url = base_url
                return
        log("Saved bridge URL is still unhealthy; trying local devtunnel connection next.")

    if tcp_listening("127.0.0.1", args.bridge_port):
        log(
            f"Local port {args.bridge_port} is listening but the bridge health check failed. "
            "This can happen when an old port-forward/devtunnel is still attached to a closed remote session."
        )
        if args.repair_stale_bridge and repair_stale_devtunnel(args.bridge_port, args.dry_run):
            start_devtunnel(
                label=args.tunnel_name,
                port=args.bridge_port,
                wait_seconds=args.bridge_wait_seconds,
                dry_run=args.dry_run,
            )
    else:
        start_devtunnel(
            label=args.tunnel_name,
            port=args.bridge_port,
            wait_seconds=args.bridge_wait_seconds,
            dry_run=args.dry_run,
        )

    deadline = time.time() + args.bridge_wait_seconds
    local_url = local_bridge_url(args.bridge_port)
    while time.time() < deadline:
        if bridge_health(python, local_url, timeout=5):
            args.resolved_bridge_url = local_url
            return
        if not is_local_bridge_url(base_url) and bridge_health(python, base_url, timeout=5):
            args.resolved_bridge_url = base_url
            return
        time.sleep(3)

    raise SystemExit(
        "Bridge did not become healthy. In the remote VS Code window, run "
        "'HyperGator Bridge: Show Status' and ensure port 8765 is forwarded."
    )


def run_remote_verify(args: argparse.Namespace, python: str) -> None:
    if not args.verify_command:
        return
    run_checked(
        [
            python,
            "hpg_bridge_client.py",
            "--url",
            bridge_base_url(args),
            "run",
            "--",
            args.verify_command,
        ],
        dry_run=args.dry_run,
    )


def resolve_codex_path(args: argparse.Namespace) -> Optional[str]:
    if args.codex_path:
        return str(Path(os.path.expandvars(args.codex_path)).expanduser())

    candidates: list[Path] = []
    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            codex_bin = Path(local_appdata) / "OpenAI" / "Codex" / "bin"
            candidates.extend(sorted(codex_bin.glob("*/codex.exe"), key=lambda path: path.stat().st_mtime, reverse=True))
            candidates.append(codex_bin / "codex.exe")

    for candidate in candidates:
        if candidate.exists():
            return str(candidate)

    found = shutil.which("codex.cmd") or shutil.which("codex") or shutil.which("codex.exe")
    if found and os.name == "nt" and "\\windowsapps\\" in found.lower():
        log(f"Ignoring WindowsApps Codex alias because it is often not executable from automation: {found}")
        return None
    return found


def normalize_extra_args(configured: object, repeated: list[str]) -> list[str]:
    parts: list[str] = []
    if isinstance(configured, list):
        parts.extend(str(item) for item in configured)
    elif configured:
        parts.extend(shlex.split(str(configured), posix=os.name != "nt"))
    parts.extend(repeated)
    return parts


def tee_stream(stream, log_handle, console) -> None:
    try:
        for line in iter(stream.readline, ""):
            log_handle.write(line)
            log_handle.flush()
            console.write(line)
            console.flush()
    finally:
        stream.close()


def codex_prompt(goal_file: Path, bridge_url: str) -> str:
    if not goal_file.exists():
        raise SystemExit(f"Goal file does not exist: {goal_file}")
    goal_text = goal_file.read_text(encoding="utf-8").strip()
    if not goal_text:
        raise SystemExit(f"Goal file is empty: {goal_file}")
    return f"""You are working with a HyperGator remote shell through the local bridge client.

Use this command form whenever you need to run a remote HyperGator command:

```powershell
.\\.venv\\Scripts\\python.exe hpg_bridge_client.py --url {bridge_url} run -- "<remote command>"
```

On macOS/Linux, use:

```bash
python hpg_bridge_client.py --url {bridge_url} run -- "<remote command>"
```

Do not use screenshots or GUI control for terminal output unless the bridge fails.
Read stdout/stderr from the bridge client and continue until the goal is complete.
Treat the goal below as the active task. Keep going autonomously until it is done,
blocked by a real external condition, or the Codex process exits.

Goal:

{goal_text}
"""


def launch_codex(args: argparse.Namespace) -> None:
    if not args.goal:
        return
    goal_file = Path(args.goal).resolve()
    AUTO_DIR.mkdir(parents=True, exist_ok=True)
    PROMPT_PATH.write_text(codex_prompt(goal_file, bridge_base_url(args)), encoding="utf-8")
    log(f"Wrote Codex prompt: {PROMPT_PATH}")

    if not args.run_codex:
        log("Codex launch skipped. Re-run with --run-codex to start codex exec.")
        return

    codex = resolve_codex_path(args)
    if not codex:
        log("codex CLI was not found on PATH. Prompt file is ready for manual use.")
        return

    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    stdout_path = AUTO_DIR / f"codex-exec-{timestamp}.out.log"
    stderr_path = AUTO_DIR / f"codex-exec-{timestamp}.err.log"
    last_message_path = AUTO_DIR / f"codex-exec-{timestamp}.last.md"

    command = [
        codex,
        "exec",
    ]
    if args.codex_model:
        command.extend(["--model", args.codex_model])
    if args.codex_profile:
        command.extend(["--profile", args.codex_profile])
    if args.codex_approval and args.codex_approval.lower() not in {"never", "none"}:
        command.extend(["--config", f"approval_policy={json.dumps(args.codex_approval)}"])
    command.extend([
        "--cd",
        str(ROOT),
        "--sandbox",
        args.codex_sandbox,
        "--skip-git-repo-check",
        "--output-last-message",
        str(last_message_path),
    ])
    if args.codex_json:
        command.append("--json")
    command.extend(normalize_extra_args(args.codex_extra_args, args.codex_extra_arg))
    command.append("-")
    log(quote_cmd(command))
    log(f"Codex stdout log: {stdout_path}")
    log(f"Codex stderr log: {stderr_path}")
    log(f"Codex final message: {last_message_path}")
    if args.dry_run:
        return
    with (
        PROMPT_PATH.open("r", encoding="utf-8") as stdin,
        stdout_path.open("w", encoding="utf-8", errors="replace") as stdout,
        stderr_path.open("w", encoding="utf-8", errors="replace") as stderr,
    ):
        process = subprocess.Popen(
            command,
            cwd=str(ROOT),
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stdout_thread = threading.Thread(target=tee_stream, args=(process.stdout, stdout, sys.stdout), daemon=True)
        stderr_thread = threading.Thread(target=tee_stream, args=(process.stderr, stderr, sys.stderr), daemon=True)
        stdout_thread.start()
        stderr_thread.start()
        returncode = process.wait()
        stdout_thread.join()
        stderr_thread.join()
    if returncode != 0:
        raise SystemExit(f"Codex exited with code {returncode}. See {stderr_path}")
    log("Codex goal run completed.")


def preparse_config_path() -> Path:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config", default=str(DEFAULT_CONFIG_PATH))
    known, _ = pre.parse_known_args()
    return Path(known.config)


def build_parser() -> argparse.ArgumentParser:
    config_path = preparse_config_path()
    config = load_config(config_path)
    parser = argparse.ArgumentParser(description="One-command HyperGator Web Replay + Codex bridge bootstrap.")
    parser.add_argument("--config", default=str(config_path), help="Path to hypergator automation config JSON.")
    parser.add_argument("--session-url", default=config_value(config, "session_url", DEFAULT_SESSION_URL))
    parser.add_argument("--browser", default=config_value(config, "browser", "msedge" if os.name == "nt" else "chromium"))
    parser.add_argument("--tunnel-name", default=config_value(config, "tunnel_name", DEFAULT_TUNNEL_LABEL))
    parser.add_argument("--remote-folder", default=config_value(config, "remote_folder", "~"))
    parser.add_argument("--tunnel-start-wait", type=int, default=config_value(config, "tunnel_start_wait", 30))
    parser.add_argument("--step-wait", type=int, default=config_value(config, "step_wait", 5))
    parser.add_argument("--device-code-timeout", type=int, default=config_value(config, "device_code_timeout", 45))
    parser.add_argument("--device-code-poll", type=int, default=config_value(config, "device_code_poll", 5))
    parser.add_argument("--queue-refresh-seconds", type=int, default=config_value(config, "queue_refresh_seconds", 300))
    parser.add_argument("--remote-keepalive-seconds", type=int, default=config_value(config, "remote_keepalive_seconds", 120))
    parser.add_argument("--bridge-url", default=config_value(config, "bridge_url", ""))
    parser.add_argument("--bridge-port", type=int, default=config_value(config, "bridge_port", DEFAULT_BRIDGE_PORT))
    parser.add_argument("--cleanup-bridge-port", type=int, default=config_value(config, "cleanup_bridge_port", DEFAULT_BRIDGE_PORT))
    parser.add_argument("--bridge-wait-seconds", type=int, default=config_value(config, "bridge_wait_seconds", 45))
    parser.add_argument("--verify-command", default=config_value(config, "verify_command", "hostname; whoami; pwd"))
    parser.add_argument("--goal", default=config_value(config, "goal", None), help="Goal file to hand to Codex after the bridge is ready.")
    parser.add_argument(
        "--run-codex",
        action="store_true",
        default=bool(config_value(config, "run_codex", False)),
        help="Run codex exec with the generated goal prompt.",
    )
    parser.add_argument(
        "--no-run-codex",
        dest="run_codex",
        action="store_false",
        help="Do not run codex exec, even if run_codex is true in config.",
    )
    parser.add_argument("--codex-path", default=config_value(config, "codex_path", ""), help="Path to the codex CLI.")
    parser.add_argument("--codex-model", default=config_value(config, "codex_model", ""), help="Model for codex exec, e.g. gpt-5.5.")
    parser.add_argument("--codex-profile", default=config_value(config, "codex_profile", ""), help="Codex profile to use.")
    parser.add_argument(
        "--codex-approval",
        default=config_value(config, "codex_approval", "never"),
        choices=["untrusted", "on-request", "never"],
        help="Approval policy for unattended codex exec.",
    )
    parser.add_argument(
        "--codex-sandbox",
        default=config_value(config, "codex_sandbox", "workspace-write"),
        choices=["read-only", "workspace-write", "danger-full-access"],
        help="Sandbox mode for codex exec.",
    )
    parser.add_argument(
        "--codex-json",
        action="store_true",
        default=bool(config_value(config, "codex_json", False)),
        help="Capture codex exec JSONL events in the stdout log.",
    )
    parser.add_argument(
        "--codex-extra-args",
        default=config_value(config, "codex_extra_args", []),
        help="Extra codex exec arguments from config or a quoted string.",
    )
    parser.add_argument(
        "--codex-extra-arg",
        action="append",
        default=[],
        help="Append one raw argument to codex exec. Use --codex-extra-arg=--search for dash-prefixed values.",
    )
    parser.add_argument("--skip-replay", action="store_true", help="Assume VS Code is already connected.")
    parser.add_argument("--skip-bridge", action="store_true", help="Skip bridge health/devtunnel setup.")
    parser.add_argument("--no-open-terminal", action="store_true")
    parser.add_argument(
        "--no-repair-stale-bridge",
        dest="repair_stale_bridge",
        action="store_false",
        help="Do not stop stale devtunnel listeners when port 8765 is unhealthy.",
    )
    parser.set_defaults(repair_stale_bridge=True)
    parser.add_argument("--require-device-code", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    python = python_executable()
    log(f"Platform: {platform.system()} {platform.release()}")
    log(f"Python: {python}")

    if not args.skip_replay:
        run_replay(args, python)
    if not args.skip_bridge:
        ensure_bridge(args, python)
        run_remote_verify(args, python)
    launch_codex(args)
    log("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
