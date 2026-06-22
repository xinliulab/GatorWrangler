#!/usr/bin/env python3
"""
Monitor a UF HyperGator Open OnDemand VS Code session and connect local VS Code.

This script intentionally uses a dedicated browser profile under
.hypergator_auto/ so UF/GitHub login state can persist without touching the
user's daily Chrome profile.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path
from typing import Optional


ROOT = Path(__file__).resolve().parent
DEFAULT_PROFILE_DIR = ROOT / ".hypergator_auto" / "chrome-profile"
DEFAULT_OCR_DEBUG_DIR = ROOT / ".hypergator_auto" / "ocr-debug"
DEFAULT_RUNS_DIR = ROOT / ".hypergator_auto" / "runs"
TUNNEL_ALREADY_RUNNING = "__TUNNEL_ALREADY_RUNNING__"
DEFAULT_CODE_PATH = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Programs"
    / "Microsoft VS Code"
    / "bin"
    / "code.cmd"
)


class DependencyError(RuntimeError):
    pass


RUN_RECORDER = None


def safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip())
    return slug.strip("-") or "run"


class RunRecorder:
    def __init__(self, root: Path):
        self.root = root
        self.screenshot_dir = root / "screenshots"
        self.root.mkdir(parents=True, exist_ok=True)
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = root / "hypergator_replay.log"
        self.events_path = root / "events.jsonl"
        self.counter = 0

    def _timestamp(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")

    def write_log(self, line: str) -> None:
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def event(self, kind: str, message: str, **fields) -> None:
        payload = {
            "time": self._timestamp(),
            "kind": kind,
            "message": message,
            **fields,
        }
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def save_text(self, relative_path: str, text: str) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        self.event("text", f"Saved {relative_path}", path=str(path))
        return path

    def screenshot(self, page, label: str) -> Optional[Path]:
        self.counter += 1
        filename = f"{self.counter:04d}-{safe_slug(label)[:80]}.png"
        path = self.screenshot_dir / filename
        try:
            if page is None or page.is_closed():
                self.event("screenshot_skipped", label, reason="page closed")
                return None
            page.screenshot(path=str(path), full_page=False)
            self.event("screenshot", label, path=str(path), url=getattr(page, "url", ""))
            return path
        except Exception as exc:
            self.event("screenshot_failed", label, error=str(exc))
            return None


def load_playwright():
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError as exc:
        raise DependencyError(
            "Missing Playwright. Run: python -m pip install -r requirements.txt"
        ) from exc
    return sync_playwright, PlaywrightTimeoutError


def load_desktop_deps():
    try:
        import pyperclip
        from pywinauto import Application, Desktop, keyboard
    except ModuleNotFoundError as exc:
        raise DependencyError(
            "Missing desktop automation dependency. Run: "
            "python -m pip install -r requirements.txt"
        ) from exc
    return Application, Desktop, keyboard, pyperclip


def load_ocr_deps():
    try:
        import pytesseract
        from PIL import Image, ImageOps
    except ModuleNotFoundError as exc:
        raise DependencyError(
            "Missing OCR Python packages. Run: "
            ".\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt"
        ) from exc

    tesseract = shutil.which("tesseract")
    for candidate in [
        tesseract,
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ]:
        if candidate and Path(candidate).exists():
            tesseract = candidate
            break

    if not tesseract or not Path(tesseract).exists():
        raise DependencyError(
            "Missing tesseract.exe for OCR. Install Tesseract OCR for Windows, "
            "then re-run the script. Common path: "
            r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        )

    pytesseract.pytesseract.tesseract_cmd = tesseract
    return pytesseract, Image, ImageOps


def log(message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    if RUN_RECORDER is not None:
        RUN_RECORDER.write_log(line)
        RUN_RECORDER.event("log", message)


def observe_pause(page, seconds: int, label: str) -> None:
    if RUN_RECORDER is not None:
        RUN_RECORDER.screenshot(page, label)
    if seconds <= 0:
        return
    log(f"Observation pause ({seconds}s): {label}")
    page.wait_for_timeout(seconds * 1000)


def page_keepalive(page, label: str) -> None:
    try:
        viewport = page.viewport_size or {"width": 1200, "height": 800}
        width = max(int(viewport.get("width", 1200)), 120)
        height = max(int(viewport.get("height", 800)), 120)
        wiggle = int(time.time()) % 2
        x = 40 if wiggle == 0 else min(width - 40, 90)
        y = 40 if wiggle == 0 else min(height - 40, 90)
        page.mouse.move(x, y, steps=3)
        if RUN_RECORDER is not None:
            RUN_RECORDER.event("keepalive", label, x=x, y=y)
    except Exception as exc:
        if RUN_RECORDER is not None:
            RUN_RECORDER.event("keepalive_failed", label, error=str(exc))


def keepalive_wait(page, seconds: int, interval_seconds: int, label: str) -> None:
    if seconds <= 0:
        return
    if interval_seconds <= 0:
        page.wait_for_timeout(seconds * 1000)
        return

    deadline = time.time() + seconds
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return
        chunk = min(float(interval_seconds), remaining)
        page.wait_for_timeout(int(chunk * 1000))
        page_keepalive(page, label)


def normalize_device_code(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", raw).upper()


def looks_like_device_code(value: str) -> bool:
    code = normalize_device_code(value)
    if len(code) != 8:
        return False
    if code.startswith(("CODE", "USER", "GITH", "HTTP", "NAME")):
        return False
    if code in {"MICROSOF", "M1CR0S0F", "PRIVACYS", "TERMINAL", "VISUALST"}:
        return False
    return True


def looks_like_explicit_device_code(value: str) -> bool:
    return looks_like_device_code(value)


def correct_device_code_ocr(value: str) -> str:
    code = normalize_device_code(value)
    # OCR commonly confuses these glyphs in terminal screenshots. GitHub device
    # codes are short-lived; prefer the terminal-looking interpretation.
    translation = str.maketrans(
        {
            "O": "0",
            "Q": "0",
            "I": "1",
            "L": "1",
        }
    )
    corrected = code.translate(translation)
    return corrected if looks_like_device_code(corrected) else code


def extract_device_code(text: str) -> Optional[str]:
    normalized_text = text.upper()
    device_lines = []
    for line in normalized_text.splitlines():
        if "LOGIN/DEVICE" in line or "USE CODE" in line or "USER CODE" in line:
            device_lines.append(line)
    scoped_text = "\n".join(device_lines)
    if not scoped_text:
        return None

    explicit_patterns = [
        r"\b(?:USE|ENTER)\s+CODE\s+([A-Z0-9]{4}\s*[- ]?\s*[A-Z0-9]{4})\b",
        r"\bCODE\s+([A-Z0-9]{4}\s*[- ]?\s*[A-Z0-9]{4})\b",
        r"\bUSER\s+CODE\s+([A-Z0-9]{4}\s*[- ]?\s*[A-Z0-9]{4})\b",
    ]
    for pattern in explicit_patterns:
        for match in re.finditer(pattern, scoped_text, re.S):
            code = correct_device_code_ocr(match.group(1))
            if looks_like_explicit_device_code(code):
                return code

    patterns = [
        r"\b[A-Z0-9]{8}\b",
        r"\b[A-Z0-9]{4}\s*[- ]\s*[A-Z0-9]{4}\b",
        r"\b(?:[A-Z0-9]\s*[- ]\s*){7}[A-Z0-9]\b",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, scoped_text):
            code = correct_device_code_ocr(match.group(0))
            if looks_like_device_code(code):
                return code
    return None


def text_indicates_tunnel_running(text: str) -> bool:
    normalized = re.sub(r"\s+", " ", text.upper())
    running_markers = [
        "OPEN THIS LINK IN YOUR BROWSER",
        "VSCODE.DEV/TUNNEL",
        "SESSION IS RUNNING",
        "OPENED NEW CLIENT",
        "RELAY_TUNNEL_HOST",
    ]
    return any(marker in normalized for marker in running_markers)


def first_visible(locator, timeout_ms: int = 1000):
    count = locator.count()
    for index in range(count):
        item = locator.nth(index)
        try:
            if item.is_visible(timeout=timeout_ms):
                return item
        except Exception:
            continue
    return None


def find_launch_control(page):
    candidates = [
        page.get_by_role("link", name=re.compile(r"Launch\s+VS\s*Code", re.I)),
        page.get_by_role("button", name=re.compile(r"Launch\s+VS\s*Code", re.I)),
        page.locator("a,button").filter(has_text=re.compile(r"Launch\s+VS\s*Code", re.I)),
    ]
    for candidate in candidates:
        visible = first_visible(candidate)
        if visible is not None:
            return visible
    return None


def page_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)
    except Exception:
        return ""


def is_login_or_approval_page(page) -> bool:
    text = page_text(page).lower()
    url = page.url.lower()
    if "github.com/login/device" in url and (
        "device activation" in text
        or "authorize your device" in text
        or "enter the code" in text
    ):
        return False
    if "github.com" in url and (
        "authorize visual studio code" in text
        or "authorize visual-studio-code" in text
        or "wants to access" in text
    ):
        return False
    login_markers = [
        "gatorlink",
        "sign in",
        "login",
        "two-factor",
        "duo",
        "github.com/login",
    ]
    return any(marker in url or marker in text for marker in login_markers)


def maybe_wait_for_login(page, max_wait_seconds: int = 1800) -> None:
    if not is_login_or_approval_page(page):
        return

    log(
        "A login or approval page is open in the automation browser. "
        "Finish it there; the script will continue automatically."
    )
    deadline = time.time() + max_wait_seconds
    while time.time() < deadline:
        page.wait_for_timeout(5000)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        if not is_login_or_approval_page(page):
            log("Login/approval page is complete.")
            return
    raise TimeoutError(
        f"Still on a login/approval page after {max_wait_seconds} seconds."
    )


def wait_for_session_ready(
    page,
    poll_seconds: int,
    queue_screenshot_interval: int,
    queue_refresh_seconds: int,
    keepalive_seconds: int,
):
    last_queue_screenshot = 0.0
    last_queue_refresh = time.time()
    last_keepalive = 0.0
    while True:
        maybe_wait_for_login(page)
        launch = find_launch_control(page)
        text = page_text(page)

        if launch is not None:
            log("Launch VSCode is available.")
            observe_pause(page, 0, "Launch VSCode available")
            return launch

        status = "Queued" if re.search(r"\bQueued\b", text, re.I) else "not ready"
        if re.search(r"\bRunning\b", text, re.I):
            status = "Running, waiting for Launch VSCode control"
        log(f"Session status: {status}. Checking again in {poll_seconds}s.")
        now = time.time()
        if (
            queue_screenshot_interval > 0
            and now - last_queue_screenshot >= queue_screenshot_interval
        ):
            observe_pause(page, 0, f"queue monitor status {status}")
            last_queue_screenshot = now
        if keepalive_seconds > 0 and now - last_keepalive >= keepalive_seconds:
            page_keepalive(page, f"queue monitor status {status}")
            last_keepalive = now
        time.sleep(poll_seconds)
        if (
            queue_refresh_seconds > 0
            and time.time() - last_queue_refresh >= queue_refresh_seconds
        ):
            log(f"Refreshing Open OnDemand session page after {queue_refresh_seconds}s.")
            page.reload(wait_until="domcontentloaded")
            last_queue_refresh = time.time()


def click_launch(context, page, launch, PlaywrightTimeoutError):
    log("Clicking Launch VSCode.")
    observe_pause(page, 0, "before clicking Launch VSCode")
    try:
        with context.expect_page(timeout=15000) as new_page_info:
            launch.click()
        remote_page = new_page_info.value
        remote_page.wait_for_load_state("domcontentloaded", timeout=30000)
        observe_pause(remote_page, 0, "after clicking Launch VSCode new page")
        return remote_page
    except PlaywrightTimeoutError:
        page.wait_for_load_state("domcontentloaded", timeout=30000)
        observe_pause(page, 0, "after clicking Launch VSCode same page")
        return page


def focus_remote_desktop(page) -> None:
    page.wait_for_timeout(5000)
    canvas = page.locator("canvas").first
    try:
        canvas.click(timeout=5000)
    except Exception:
        page.locator("body").click(timeout=5000)
    page.wait_for_timeout(1000)


def launch_tunnel_from_vscode_terminal(
    page,
    tunnel_name: str,
    auto_select_github: bool,
    step_wait: int,
    reset_terminals: bool,
    cleanup_bridge_port: int = 0,
) -> None:
    tunnel_command = f"code tunnel --name {tunnel_name} --accept-server-license-terms"
    if cleanup_bridge_port > 0:
        tunnel_command = (
            f"(fuser -k {cleanup_bridge_port}/tcp >/dev/null 2>&1 || true); "
            f"{tunnel_command}"
        )
    log("Opening VS Code integrated terminal and starting the tunnel.")
    log(f"Terminal command: {tunnel_command}")

    focus_remote_desktop(page)
    observe_pause(page, step_wait, "remote VS Code focused before opening terminal")
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    if reset_terminals:
        page.keyboard.press("Control+Shift+P")
        page.wait_for_timeout(1000)
        page.keyboard.type("Terminal: Kill All Terminals", delay=10)
        observe_pause(page, step_wait, "command palette contains Terminal: Kill All Terminals")
        page.keyboard.press("Enter")
        page.wait_for_timeout(2500)
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)

    page.keyboard.press("Control+Shift+P")
    page.wait_for_timeout(1000)
    page.keyboard.type("Terminal: Create New Terminal", delay=10)
    observe_pause(page, step_wait, "command palette contains Terminal: Create New Terminal")
    page.keyboard.press("Enter")
    page.wait_for_timeout(4000)
    observe_pause(page, step_wait, "VS Code integrated terminal should be visible")
    page.keyboard.type(tunnel_command, delay=10)
    observe_pause(page, step_wait, "tunnel command typed in VS Code terminal")
    page.keyboard.press("Enter")
    page.wait_for_timeout(9000)

    if auto_select_github:
        page.keyboard.press("ArrowDown")
        observe_pause(page, step_wait, "GitHub Account should be selected in tunnel login prompt")
        page.keyboard.press("Enter")
        page.wait_for_timeout(3000)
        observe_pause(page, step_wait, "terminal should show GitHub device URL and code")


def launch_tunnel_terminal(
    page,
    tunnel_name: str,
    auto_select_github: bool,
    step_wait: int,
    cleanup_bridge_port: int = 0,
) -> None:
    tunnel_command = f"code tunnel --name {tunnel_name} --accept-server-license-terms"
    if cleanup_bridge_port > 0:
        tunnel_command = (
            f"(fuser -k {cleanup_bridge_port}/tcp >/dev/null 2>&1 || true); "
            f"{tunnel_command}"
        )
    terminal_command = (
        'xfce4-terminal --hold --title VSCode-Tunnel '
        f'-x bash -lc "{tunnel_command}"'
    )
    log("Opening Xfce Terminal and starting the tunnel in one step.")
    log(f"Run dialog command: {terminal_command}")

    focus_remote_desktop(page)
    observe_pause(page, step_wait, "remote desktop focused before opening Application Finder")
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    page.keyboard.press("Alt+F2")
    page.wait_for_timeout(2000)
    viewport = page.viewport_size or {"width": 1400, "height": 950}

    # The XFCE Application Finder keeps previous text between attempts. Always
    # clear the already-focused entry before typing the command. Avoid clicking
    # the finder entry here: Open OnDemand scaling makes fixed entry coordinates
    # unreliable and can accidentally dismiss the finder.
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    page.keyboard.press("Control+U")
    page.keyboard.press("Home")
    page.keyboard.press("Shift+End")
    page.keyboard.press("Backspace")
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    page.wait_for_timeout(500)
    page.keyboard.type(terminal_command, delay=20)
    page.wait_for_timeout(2000)
    observe_pause(page, step_wait, "Application Finder contains tunnel terminal command")
    # XFCE Application Finder in Open OnDemand exposes a Launch button rather
    # than reliably launching directly from the entry. Use keyboard traversal
    # instead of screen coordinates.
    for _ in range(3):
        page.keyboard.press("Tab")
        page.wait_for_timeout(150)
    page.keyboard.press("Enter")
    page.wait_for_timeout(9000)

    if auto_select_github:
        # On first run the CLI usually asks Microsoft vs GitHub. If the tunnel
        # is already authenticated, these keypresses are harmless while the
        # tunnel process owns stdin.
        page.keyboard.press("ArrowDown")
        observe_pause(page, step_wait, "GitHub Account should be selected in tunnel login prompt")
        page.keyboard.press("Enter")
        page.wait_for_timeout(3000)
        observe_pause(page, step_wait, "terminal should show GitHub device URL and code")


def ocr_image_variants(image, ImageOps):
    width, height = image.size
    crops = [
        ("vscode_terminal_bottom", (0, int(height * 0.58), int(width * 0.78), int(height * 0.96))),
        ("vscode_terminal_line", (0, int(height * 0.76), int(width * 0.78), int(height * 0.96))),
        ("lower", (0, int(height * 0.45), int(width * 0.82), height)),
        ("full", (0, 0, width, height)),
    ]
    for name, box in crops:
        cropped = image.crop(box)
        gray = ImageOps.grayscale(cropped)
        gray = ImageOps.autocontrast(gray)
        inverted = ImageOps.invert(gray)
        scale = 3
        enlarged = inverted.resize((inverted.width * scale, inverted.height * scale))
        yield name, enlarged


def read_device_code_with_ocr(
    page,
    timeout_seconds: int,
    poll_seconds: int,
    debug_dir: Optional[Path],
    keepalive_seconds: int = 0,
) -> Optional[str]:
    try:
        pytesseract, Image, ImageOps = load_ocr_deps()
    except DependencyError as exc:
        log(str(exc))
        return None

    if debug_dir:
        debug_dir.mkdir(parents=True, exist_ok=True)

    deadline = time.time() + timeout_seconds
    attempt = 0
    last_keepalive = 0.0
    while time.time() < deadline:
        attempt += 1
        log(f"OCR scan for GitHub device code, attempt {attempt}.")
        now = time.time()
        if keepalive_seconds > 0 and now - last_keepalive >= keepalive_seconds:
            page_keepalive(page, "OCR waiting for GitHub device code")
            last_keepalive = now
        try:
            screenshot = page.screenshot(full_page=False)
        except Exception as exc:
            if is_target_closed_error(exc):
                log("Remote VS Code page closed while scanning for a device code.")
                return None
            raise
        if debug_dir:
            (debug_dir / f"ocr-attempt-{attempt:02d}-full-browser.png").write_bytes(
                screenshot
            )
        image = Image.open(BytesIO(screenshot)).convert("RGB")

        for variant_name, variant in ocr_image_variants(image, ImageOps):
            if debug_dir:
                variant.save(debug_dir / f"ocr-attempt-{attempt:02d}-{variant_name}.png")
            text = pytesseract.image_to_string(
                variant,
                config="--psm 6",
            )
            if debug_dir:
                (debug_dir / f"ocr-attempt-{attempt:02d}-{variant_name}.txt").write_text(
                    text,
                    encoding="utf-8",
                )
            code = extract_device_code(text)
            if code:
                log(f"OCR found GitHub device code: {code}")
                return code
            if text_indicates_tunnel_running(text):
                log("OCR detected that the VS Code tunnel is already running.")
                return TUNNEL_ALREADY_RUNNING

        try:
            page.wait_for_timeout(poll_seconds * 1000)
        except Exception as exc:
            if is_target_closed_error(exc):
                log("Remote VS Code page closed while waiting between OCR scans.")
                return None
            raise

    log("OCR did not find a GitHub device code before timeout.")
    return None


def find_github_authorize_button(page):
    candidates = [
        page.get_by_role(
            "button", name=re.compile(r"Authorize\s+Visual[\s-]+Studio[\s-]+Code", re.I)
        ),
        page.get_by_role("button", name=re.compile(r"Authorize", re.I)),
        page.locator("button").filter(has_text=re.compile(r"Authorize", re.I)),
        page.locator("input[type='submit'][value*='Authorize']"),
    ]
    for candidate in candidates:
        visible = first_visible(candidate, timeout_ms=1500)
        if visible is not None:
            return visible
    return None


def is_target_closed_error(exc: Exception) -> bool:
    return "target page" in str(exc).lower() and "closed" in str(exc).lower()


def wait_for_github_device_completion(page, timeout_seconds: int = 120) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if page.is_closed():
            log("GitHub authorization page closed; treating device activation as complete.")
            return

        text = page_text(page).lower()
        if re.search(
            r"all set|device is now connected|your device is now connected|congratulations",
            text,
            re.I,
        ):
            log("GitHub device activation completed.")
            return
        if any(marker in text for marker in ["incorrect", "invalid", "expired", "try again"]):
            raise RuntimeError("GitHub rejected the device code after authorization.")

        page.wait_for_timeout(2000)

    log("GitHub device activation was not visibly confirmed before timeout.")


def wait_for_authorize_button_enabled(page, authorize, timeout_seconds: int) -> bool:
    deadline = time.time() + timeout_seconds
    last_screenshot = 0.0

    try:
        authorize.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass

    try:
        page.keyboard.press("End")
    except Exception:
        pass

    while time.time() < deadline:
        if page.is_closed():
            log("GitHub authorization page closed while waiting for Authorize button.")
            return True

        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass

        try:
            if authorize.is_visible(timeout=1000) and authorize.is_enabled(timeout=1000):
                return True
        except Exception:
            pass

        remaining = int(deadline - time.time())
        log(f"GitHub Authorize button is still disabled; waiting up to {remaining}s.")
        now = time.time()
        if RUN_RECORDER is not None and now - last_screenshot >= 10:
            RUN_RECORDER.screenshot(page, "GitHub Authorize button still disabled")
            last_screenshot = now
        page.wait_for_timeout(3000)

    return False


def authorize_github_device(
    context,
    device_code: str,
    PlaywrightTimeoutError,
    auto_authorize_vscode: bool,
    github_authorize_wait: int,
) -> None:
    code = normalize_device_code(device_code)
    if not code:
        return

    log("Opening GitHub device activation page.")
    page = context.new_page()
    page.goto("https://github.com/login/device", wait_until="domcontentloaded")
    maybe_wait_for_login(page)
    observe_pause(page, 0, "GitHub device activation page opened")

    signed_in_continue = page.get_by_role("button", name=re.compile(r"Continue", re.I))
    try:
        if signed_in_continue.first.is_visible(timeout=5000):
            log("Continuing with the signed-in GitHub account.")
            observe_pause(page, 0, "GitHub signed-in Continue page")
            signed_in_continue.first.click(timeout=10000)
            page.wait_for_load_state("domcontentloaded", timeout=30000)
            observe_pause(page, 0, "GitHub device code entry page")
    except Exception:
        pass

    selectors = [
        "input[name='user_code']",
        "input[id='user_code']",
        "input[autocomplete='one-time-code']",
        "input[type='text']",
        "input:not([type])",
    ]
    filled = False
    all_inputs = page.locator("input")
    visible_inputs = []
    for index in range(all_inputs.count()):
        item = all_inputs.nth(index)
        try:
            if item.is_visible(timeout=500):
                visible_inputs.append(item)
        except Exception:
            continue

    if len(visible_inputs) >= 2:
        log("Typing GitHub device code into segmented input boxes.")
        visible_inputs[0].click(timeout=5000)
        page.keyboard.type(code)
        observe_pause(page, 0, "GitHub device code typed")
        filled = True

    for selector in selectors:
        if filled:
            break
        field = page.locator(selector).first
        try:
            if field.is_visible(timeout=3000):
                field.fill(code)
                observe_pause(page, 0, "GitHub device code filled")
                filled = True
                break
        except Exception:
            continue

    if not filled:
        log("Falling back to keyboard entry for the GitHub device code.")
        page.bring_to_front()
        page.keyboard.press("Tab")
        page.keyboard.type(code)
        observe_pause(page, 0, "GitHub device code typed by keyboard fallback")

    continue_button = page.get_by_role("button", name=re.compile(r"Continue", re.I))
    try:
        observe_pause(page, 0, "before GitHub device Continue")
        continue_button.first.click(timeout=10000)
    except Exception:
        page.keyboard.press("Enter")

    page.wait_for_load_state("domcontentloaded", timeout=30000)
    maybe_wait_for_login(page)
    observe_pause(page, 0, "after GitHub device Continue")
    activation_text = page_text(page).lower()
    if any(marker in activation_text for marker in ["incorrect", "invalid", "expired", "try again"]):
        raise RuntimeError(f"GitHub rejected device code {code}. Check OCR debug output.")

    authorize = find_github_authorize_button(page)
    if authorize is not None:
        if auto_authorize_vscode:
            log("Clicking GitHub Authorize Visual Studio Code button.")
            observe_pause(page, 0, "before GitHub Authorize Visual Studio Code")
            enabled = wait_for_authorize_button_enabled(
                page, authorize, timeout_seconds=github_authorize_wait
            )
            if page.is_closed():
                wait_for_github_device_completion(page)
                return
            if not enabled:
                log(
                    "GitHub Authorize button stayed disabled. "
                    "Leaving the page open for manual inspection."
                )
                observe_pause(page, 0, "GitHub Authorize button stayed disabled")
                raise RuntimeError(
                    "GitHub Authorize button stayed disabled; check the run archive screenshot."
                )
            try:
                authorize.click(timeout=10000)
            except Exception as exc:
                if is_target_closed_error(exc):
                    log("GitHub authorization page closed after clicking Authorize.")
                else:
                    raise
        else:
            log("GitHub is waiting on the final Authorize Visual Studio Code button.")
            answer = input(
                "\nGitHub is asking to Authorize Visual Studio Code. "
                "Type AUTHORIZE to let the script click that final button: "
            ).strip()
            if answer == "AUTHORIZE":
                observe_pause(page, 0, "before GitHub Authorize Visual Studio Code")
                enabled = wait_for_authorize_button_enabled(
                    page, authorize, timeout_seconds=github_authorize_wait
                )
                if page.is_closed():
                    wait_for_github_device_completion(page)
                    return
                if not enabled:
                    log(
                        "GitHub Authorize button stayed disabled. "
                        "Leaving the page open for manual inspection."
                    )
                    observe_pause(page, 0, "GitHub Authorize button stayed disabled")
                    raise RuntimeError(
                        "GitHub Authorize button stayed disabled; check the run archive screenshot."
                    )
                try:
                    authorize.click(timeout=10000)
                    log("Clicked GitHub authorization button.")
                except Exception as exc:
                    if is_target_closed_error(exc):
                        log("GitHub authorization page closed after clicking Authorize.")
                    else:
                        raise
            else:
                log("Skipped final GitHub authorization click.")
                log("Waiting for you to finish or cancel the GitHub authorization page.")
    elif re.search(r"authorize\s+visual[\s-]+studio[\s-]+code", page_text(page), re.I):
        log(
            "GitHub authorization page is open, but the button was not found. "
            "Click the green Authorize Visual Studio Code button manually."
        )

    wait_for_github_device_completion(page)


def resolve_code_path(code_path: Optional[str]) -> str:
    if code_path:
        path = Path(code_path)
        if path.exists():
            return str(path)
        raise FileNotFoundError(f"VS Code CLI was not found: {path}")

    if DEFAULT_CODE_PATH.exists():
        return str(DEFAULT_CODE_PATH)

    found = shutil.which("code.cmd") or shutil.which("code")
    if found:
        return found

    raise FileNotFoundError(
        "Could not find VS Code CLI. Pass --code-path pointing to code.cmd."
    )


def paste_and_enter(keyboard, pyperclip, text: str, wait: float = 0.5) -> None:
    pyperclip.copy(text)
    keyboard.send_keys("^v")
    time.sleep(wait)
    keyboard.send_keys("{ENTER}")
    time.sleep(wait)


def capture_window_image(window, label: str) -> Optional[Path]:
    if RUN_RECORDER is None:
        return None
    RUN_RECORDER.counter += 1
    path = RUN_RECORDER.screenshot_dir / f"{RUN_RECORDER.counter:04d}-{safe_slug(label)[:80]}.png"
    try:
        image = window.capture_as_image()
        image.save(path)
        RUN_RECORDER.event("window_screenshot", label, path=str(path))
        return path
    except Exception as exc:
        RUN_RECORDER.event("window_screenshot_failed", label, error=str(exc))
        return None


def connect_local_vscode(
    code_path: str,
    tunnel_name: str,
    remote_folder: str,
    wait_after_launch: int,
) :
    Application, Desktop, keyboard, pyperclip = load_desktop_deps()

    log("Launching local VS Code.")
    subprocess.Popen(
        [
            code_path,
            "--enable-proposed-api",
            "gatorwrangler.hypergator-bridge",
            "--new-window",
        ],
        close_fds=True,
    )
    time.sleep(wait_after_launch)

    desktop = Desktop(backend="uia")
    code_window = None
    for _ in range(30):
        windows = [
            win
            for win in desktop.windows()
            if "Visual Studio Code" in (win.window_text() or "")
        ]
        if windows:
            code_window = windows[0]
            break
        time.sleep(1)

    if code_window is None:
        raise RuntimeError("Could not find a local Visual Studio Code window.")

    try:
        code_window.set_focus()
    except Exception:
        app = Application(backend="uia").connect(handle=code_window.handle)
        app.window(handle=code_window.handle).set_focus()

    time.sleep(1)
    capture_window_image(code_window, "local VS Code focused before Remote Tunnels command")
    log("Running VS Code command: Remote Tunnels: Connect to Tunnel.")
    keyboard.send_keys("^+p")
    time.sleep(0.8)
    capture_window_image(code_window, "local VS Code command palette opened")
    paste_and_enter(keyboard, pyperclip, ">Remote Tunnels: Connect to Tunnel", wait=1.5)
    capture_window_image(code_window, "local VS Code Remote Tunnels command submitted")

    log("Selecting GitHub account/provider if prompted.")
    paste_and_enter(keyboard, pyperclip, "GitHub", wait=2.0)
    capture_window_image(code_window, "local VS Code GitHub provider selected")

    log(f"Selecting tunnel: {tunnel_name}")
    paste_and_enter(keyboard, pyperclip, tunnel_name, wait=6.0)
    capture_window_image(code_window, "local VS Code tunnel selected")

    if remote_folder:
        log(f"Opening remote folder: {remote_folder}")
        keyboard.send_keys("^+p")
        time.sleep(0.8)
        paste_and_enter(keyboard, pyperclip, ">File: Open Folder...", wait=2.0)
        paste_and_enter(keyboard, pyperclip, remote_folder, wait=4.0)
        capture_window_image(code_window, "local VS Code remote folder requested")

    log(f"Remote VS Code connected: {tunnel_name}")
    capture_window_image(code_window, "local VS Code final connection state")
    return code_window


def open_terminal_in_local_vscode(code_window=None, tunnel_name: str = "") -> None:
    Application, Desktop, keyboard, pyperclip = load_desktop_deps()

    if code_window is None:
        desktop = Desktop(backend="uia")
        for _ in range(15):
            windows = [
                win
                for win in desktop.windows()
                if "Visual Studio Code" in (win.window_text() or "")
            ]
            tunnel_pattern = re.escape(tunnel_name) if tunnel_name else r"Remote"
            remote_windows = [
                win
                for win in windows
                if re.search(rf"\b{tunnel_pattern}\b|Remote|Welcome", win.window_text() or "", re.I)
            ]
            candidates = remote_windows or windows
            if candidates:
                code_window = candidates[0]
                break
            time.sleep(1)

    if code_window is None:
        raise RuntimeError("Could not find a local Visual Studio Code window to open a terminal in.")

    try:
        code_window.set_focus()
    except Exception:
        app = Application(backend="uia").connect(handle=code_window.handle)
        app.window(handle=code_window.handle).set_focus()

    time.sleep(0.8)
    capture_window_image(code_window, "local VS Code before opening terminal")
    log("Opening integrated terminal in local VS Code (connected to remote).")
    keyboard.send_keys("^+p")
    time.sleep(0.8)
    paste_and_enter(keyboard, pyperclip, ">Terminal: Create New Terminal", wait=2.0)
    capture_window_image(code_window, "local VS Code terminal opened")
    log("Integrated terminal opened on remote VS Code.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watch an existing HyperGator Open OnDemand VS Code session, "
            "start a VS Code tunnel, and connect local VS Code."
        )
    )
    parser.add_argument(
        "--session-url",
        required=True,
        help="Open OnDemand My Interactive Sessions URL for an existing queued session.",
    )
    parser.add_argument("--tunnel-name", default="your-vscode-tunnel-name", help="VS Code tunnel name.")
    parser.add_argument(
        "--remote-folder",
        default="~",
        help="Remote folder to open after connecting. Use empty string to skip.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=int,
        default=60,
        help="Seconds between queue-status checks.",
    )
    parser.add_argument(
        "--queue-screenshot-interval",
        type=int,
        default=300,
        help="Seconds between archived screenshots while the session is queued. Use 0 to disable.",
    )
    parser.add_argument(
        "--queue-refresh-seconds",
        type=int,
        default=300,
        help="Refresh the Open OnDemand queue page this often while waiting. Use 0 to disable.",
    )
    parser.add_argument(
        "--remote-keepalive-seconds",
        type=int,
        default=120,
        help="Move the browser mouse this often during long waits to keep the page/noVNC awake. Use 0 to disable.",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help="Dedicated browser profile directory for persisted UF/GitHub login state.",
    )
    parser.add_argument(
        "--code-path",
        default=None,
        help="Path to local VS Code code.cmd/code executable.",
    )
    parser.add_argument(
        "--browser",
        choices=["chromium", "chrome", "msedge"],
        default="chromium",
        help="Browser engine/channel for Playwright.",
    )
    parser.add_argument(
        "--terminal-method",
        choices=["vscode", "finder"],
        default="vscode",
        help=(
            "How to start code tunnel on the remote desktop. "
            "'vscode' uses the VS Code integrated terminal without fixed screen "
            "coordinates; 'finder' uses XFCE Application Finder as a fallback."
        ),
    )
    parser.add_argument(
        "--step-wait",
        type=int,
        default=0,
        help="Observation pause in seconds after key remote UI steps; use 5 for debugging screenshots.",
    )
    parser.add_argument(
        "--keep-remote-terminals",
        action="store_true",
        help="Do not kill existing remote VS Code integrated terminals before starting the tunnel.",
    )
    parser.add_argument(
        "--cleanup-bridge-port",
        type=int,
        default=8765,
        help="Before starting code tunnel, kill any remote process listening on this TCP port. Use 0 to disable.",
    )
    parser.add_argument(
        "--skip-vscode",
        action="store_true",
        help="Stop after starting the remote tunnel; do not automate local VS Code.",
    )
    parser.add_argument(
        "--unattended",
        action="store_true",
        help=(
            "Deprecated alias for --assume-authorized. Use only after the remote "
            "VS Code tunnel has already been authorized once."
        ),
    )
    parser.add_argument(
        "--assume-authorized",
        action="store_true",
        help=(
            "Skip GitHub device-code authorization and only wait for tunnel startup. "
            "Use only after a previous successful GitHub tunnel login on HyperGator."
        ),
    )
    parser.add_argument(
        "--auto-authorize-vscode",
        action="store_true",
        help=(
            "After GitHub accepts the device code, automatically click the final "
            "Authorize Visual Studio Code button. This grants VS Code access to "
            "the signed-in GitHub account shown in the browser."
        ),
    )
    parser.add_argument(
        "--github-authorize-wait",
        type=int,
        default=90,
        help="Seconds to wait for GitHub's final Authorize button to become enabled.",
    )
    parser.add_argument(
        "--device-code-timeout",
        type=int,
        default=180,
        help="Seconds to OCR-scan the remote terminal for a GitHub device code.",
    )
    parser.add_argument(
        "--device-code-poll",
        type=int,
        default=5,
        help="Seconds between OCR scans for the GitHub device code.",
    )
    parser.add_argument(
        "--ocr-debug-dir",
        default=str(DEFAULT_OCR_DEBUG_DIR),
        help=(
            "Directory for OCR debug screenshots/text. By default, each run "
            "stores OCR files inside its run archive. Use empty string to disable."
        ),
    )
    parser.add_argument(
        "--run-dir",
        default=str(DEFAULT_RUNS_DIR),
        help="Directory where per-run archives are saved.",
    )
    parser.add_argument(
        "--no-run-archive",
        action="store_true",
        help="Disable per-run logs, event records, and screenshots.",
    )
    parser.add_argument(
        "--tunnel-start-wait",
        type=int,
        default=30,
        help="Seconds to wait for code tunnel startup before connecting local VS Code.",
    )
    parser.add_argument(
        "--skip-github-provider-keys",
        action="store_true",
        help="Do not send ArrowDown/Enter after code tunnel starts.",
    )
    parser.add_argument(
        "--vscode-launch-wait",
        type=int,
        default=8,
        help="Seconds to wait after launching local VS Code.",
    )
    parser.add_argument(
        "--open-terminal",
        action="store_true",
        help="After connecting local VS Code to the remote tunnel, open an integrated terminal.",
    )
    parser.add_argument(
        "--require-device-code",
        action="store_true",
        help="Fail if no GitHub device code appears. By default, absence of a code is treated as an already-authorized tunnel.",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    global RUN_RECORDER
    if args.no_run_archive:
        RUN_RECORDER = None
    else:
        timestamp = time.strftime("%Y%m%d-%H%M%S")
        run_root = Path(args.run_dir).resolve() / f"{timestamp}-{safe_slug(args.tunnel_name)}"
        RUN_RECORDER = RunRecorder(run_root)
        RUN_RECORDER.save_text("command.txt", " ".join(sys.argv) + "\n")
        RUN_RECORDER.save_text(
            "args.json",
            json.dumps(vars(args), indent=2, ensure_ascii=False) + "\n",
        )
        log(f"Run archive: {run_root}")

    sync_playwright, PlaywrightTimeoutError = load_playwright()
    code_path = None if args.skip_vscode else resolve_code_path(args.code_path)

    profile_dir = Path(args.profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        launch_kwargs = {
            "user_data_dir": str(profile_dir),
            "headless": False,
            "viewport": {"width": 1400, "height": 950},
        }
        if args.browser in {"chrome", "msedge"}:
            launch_kwargs["channel"] = args.browser

        try:
            context = playwright.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as exc:
            message = str(exc)
            if "Executable doesn't exist" in message or "browserType.launch" in message:
                raise DependencyError(
                    "Playwright browser is not installed. Run: "
                    "python -m playwright install chromium"
                ) from exc
            raise

        page = context.pages[0] if context.pages else context.new_page()
        log("Opening Open OnDemand session page.")
        page.goto(args.session_url, wait_until="domcontentloaded")
        observe_pause(page, 0, "opened Open OnDemand session page")

        launch = wait_for_session_ready(
            page,
            args.poll_seconds,
            queue_screenshot_interval=args.queue_screenshot_interval,
            queue_refresh_seconds=args.queue_refresh_seconds,
            keepalive_seconds=args.remote_keepalive_seconds,
        )
        remote_page = click_launch(context, page, launch, PlaywrightTimeoutError)
        remote_page.bring_to_front()
        observe_pause(remote_page, 0, "remote VS Code page after Launch VSCode")
        page_keepalive(remote_page, "remote page after Launch VSCode")

        if args.terminal_method == "vscode":
            launch_tunnel_from_vscode_terminal(
                remote_page,
                args.tunnel_name,
                auto_select_github=not args.skip_github_provider_keys,
                step_wait=args.step_wait,
                reset_terminals=not args.keep_remote_terminals,
                cleanup_bridge_port=args.cleanup_bridge_port,
            )
        else:
            launch_tunnel_terminal(
                remote_page,
                args.tunnel_name,
                auto_select_github=not args.skip_github_provider_keys,
                step_wait=args.step_wait,
                cleanup_bridge_port=args.cleanup_bridge_port,
            )

        assume_authorized = args.assume_authorized or args.unattended
        if args.unattended and not args.assume_authorized:
            log(
                "WARNING: --unattended is a deprecated alias for --assume-authorized. "
                "It skips first-time GitHub device authorization."
            )

        if assume_authorized:
            log(
                "Assuming the remote tunnel is already authorized. "
                f"Waiting {args.tunnel_start_wait}s for startup."
            )
            keepalive_wait(
                remote_page,
                args.tunnel_start_wait,
                args.remote_keepalive_seconds,
                "waiting for authorized tunnel startup",
            )
        else:
            if not args.ocr_debug_dir:
                debug_dir = None
            elif (
                RUN_RECORDER is not None
                and Path(args.ocr_debug_dir) == DEFAULT_OCR_DEBUG_DIR
            ):
                debug_dir = RUN_RECORDER.root / "ocr"
            else:
                debug_dir = Path(args.ocr_debug_dir)
            observe_pause(remote_page, args.step_wait, "about to OCR the VS Code terminal for device code")
            device_code = read_device_code_with_ocr(
                remote_page,
                timeout_seconds=args.device_code_timeout,
                poll_seconds=args.device_code_poll,
                debug_dir=debug_dir,
                keepalive_seconds=args.remote_keepalive_seconds,
            )
            if device_code == TUNNEL_ALREADY_RUNNING:
                log(
                    "Remote tunnel appears to be running without a GitHub device code. "
                    "Skipping device authorization."
                )
                device_code = None
            if not device_code:
                if args.require_device_code:
                    device_code = input(
                        "\nOCR could not read the GitHub device code. "
                        "Paste it here, or leave blank if the tunnel is already running: "
                    ).strip()
                else:
                    log(
                        "No GitHub device code appeared. Assuming the tunnel is already "
                        "authorized and continuing without manual input."
                    )
            if device_code:
                authorize_github_device(
                    context,
                    device_code,
                    PlaywrightTimeoutError,
                    auto_authorize_vscode=args.auto_authorize_vscode,
                    github_authorize_wait=args.github_authorize_wait,
                )

            log(
                "Waiting for remote tunnel startup. "
                f"Continuing in {args.tunnel_start_wait}s."
            )
            keepalive_wait(
                remote_page,
                args.tunnel_start_wait,
                args.remote_keepalive_seconds,
                "waiting for remote tunnel startup",
            )

        if not args.skip_vscode:
            code_window = connect_local_vscode(
                code_path=code_path,
                tunnel_name=args.tunnel_name,
                remote_folder=args.remote_folder,
                wait_after_launch=args.vscode_launch_wait,
            )
            if args.open_terminal:
                open_terminal_in_local_vscode(code_window, tunnel_name=args.tunnel_name)

        log("Run completed.")
        if RUN_RECORDER is not None:
            RUN_RECORDER.event("complete", "Run completed")
        context.close()
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        return run(args)
    except DependencyError as exc:
        if RUN_RECORDER is not None:
            RUN_RECORDER.event("error", str(exc), error_type=type(exc).__name__)
            log(f"ERROR: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if RUN_RECORDER is not None:
            RUN_RECORDER.event("stopped", "Stopped by user")
        print("\nStopped by user.", file=sys.stderr)
        return 130
    except Exception as exc:
        if RUN_RECORDER is not None:
            RUN_RECORDER.event("error", str(exc), error_type=type(exc).__name__)
            log(f"ERROR: {exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
