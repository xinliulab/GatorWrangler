#!/usr/bin/env python3
"""
Local client for the HyperGator VS Code Bridge extension.

The VS Code extension runs on the remote side and exposes a token-protected
HTTP API. This client talks to the forwarded local port and prints text output
for Codex or a human terminal.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / ".hypergator_auto" / "bridge-client.json"


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(path: Path, values: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load_config(path)
    current.update({key: value for key, value in values.items() if value is not None})
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")


def request_json(base_url: str, path: str, token: str | None, payload: dict[str, Any] | None, timeout: int) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", errors="replace")
            return json.loads(text)
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except Exception:
            payload = {"ok": False, "error": text}
        if exc.code in {401, 403, 406} and not payload.get("error"):
            payload["error"] = (
                f"HTTP {exc.code}. If this is a VS Code devtunnels URL, the forwarded "
                "port is probably Private. Set Port Visibility to Public, or use a "
                "local authenticated forward."
            )
        payload["httpStatus"] = exc.code
        return payload
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": (
                f"Could not connect to {url}: {exc.reason}. "
                "Make sure VS Code has forwarded port 8765 and devtunnel connect is running."
            ),
        }
    except (TimeoutError, socket.timeout):
        return {
            "ok": False,
            "error": f"Timed out connecting to {url}.",
        }
    except http.client.RemoteDisconnected:
        return {
            "ok": False,
            "error": (
                f"{url} accepted the TCP connection but closed it without an HTTP response. "
                "This usually means the local forwarded port is stale. Restart VS Code port "
                "forwarding/devtunnel or reconnect the HyperGator VS Code tunnel."
            ),
        }
    except http.client.BadStatusLine:
        return {
            "ok": False,
            "error": (
                f"{url} responded, but it is not the HyperGator Bridge HTTP service. "
                "This is often a VS Code/devtunnel internal port. Use the local port "
                "forwarded for remote bridge port 8765."
            ),
        }
    except OSError as exc:
        return {
            "ok": False,
            "error": f"Could not call {url}: {exc}",
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Call the HyperGator VS Code Bridge.")
    parser.add_argument(
        "--url",
        default=None,
        help="Bridge base URL. Default: client config value, HPG_BRIDGE_URL, then http://127.0.0.1:8765.",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Bridge token. Default: config value or HPG_BRIDGE_TOKEN.",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="Client config path.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="HTTP/client timeout in seconds.",
    )

    sub = parser.add_subparsers(dest="command_name", required=True)

    sub.add_parser("health", help="Check unauthenticated bridge health.")
    sub.add_parser("status", help="Check authenticated bridge status.")

    configure = sub.add_parser("configure", help="Save URL/token to the local client config.")
    configure.add_argument("--url", dest="config_url", default=None)
    configure.add_argument("--token", dest="config_token", default=None)

    run = sub.add_parser("run", help="Run a remote shell command.")
    run.add_argument("remote_command", nargs=argparse.REMAINDER, help='Remote command, e.g. -- "pwd; ls -la".')
    run.add_argument("--cwd", default=None, help="Remote working directory.")
    run.add_argument("--command-timeout", type=int, default=None, help="Remote command timeout in seconds.")
    run.add_argument("--json", action="store_true", help="Print raw JSON response.")

    return parser


def normalize_remote_command(parts: list[str]) -> str:
    if parts and parts[0] == "--":
        parts = parts[1:]
    return " ".join(parts).strip()


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    config_path = Path(args.config)
    cfg = load_config(config_path)

    base_url = args.url or cfg.get("url") or os.environ.get("HPG_BRIDGE_URL") or "http://127.0.0.1:8765"
    token = args.token or cfg.get("token") or os.environ.get("HPG_BRIDGE_TOKEN")

    if args.command_name == "configure":
        save_config(config_path, {"url": args.config_url, "token": args.config_token})
        print(f"Saved bridge client config: {config_path}")
        return 0

    if args.command_name == "health":
        result = request_json(base_url, "/health", None, None, timeout=args.timeout)
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1

    if not token:
        print(
            "ERROR: Missing bridge token. In VS Code, run 'HyperGator Bridge: Show Status', "
            "then save it with: python hpg_bridge_client.py configure --token <token>",
            file=sys.stderr,
        )
        return 2

    if args.command_name == "status":
        result = request_json(base_url, "/status", token, None, timeout=args.timeout)
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1

    if args.command_name == "run":
        command = normalize_remote_command(args.remote_command)
        if not command:
            print('ERROR: Missing remote command. Example: run -- "pwd; ls -la"', file=sys.stderr)
            return 2
        payload: dict[str, Any] = {"command": command}
        if args.cwd:
            payload["cwd"] = args.cwd
        if args.command_timeout:
            payload["timeoutSeconds"] = args.command_timeout
        result = request_json(base_url, "/run", token, payload, timeout=args.timeout)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            if result.get("stdout"):
                print(result["stdout"], end="" if str(result["stdout"]).endswith("\n") else "\n")
            if result.get("stderr"):
                print(result["stderr"], end="" if str(result["stderr"]).endswith("\n") else "\n", file=sys.stderr)
            if not result.get("ok"):
                if result.get("error"):
                    print(f"ERROR: {result['error']}", file=sys.stderr)
                elif result.get("timedOut"):
                    print("ERROR: remote command timed out", file=sys.stderr)
                else:
                    print(f"ERROR: remote command failed with exit code {result.get('exitCode')}", file=sys.stderr)
        return 0 if result.get("ok") else 1

    parser.error("Unknown command.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
