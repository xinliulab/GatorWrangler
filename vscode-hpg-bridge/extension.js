"use strict";

const crypto = require("crypto");
const http = require("http");
const os = require("os");
const path = require("path");
const childProcess = require("child_process");
const vscode = require("vscode");

let server = null;
let output = null;
let bridgeToken = null;
let currentHost = null;
let currentPort = null;
let openedTunnel = null;

function isRemoteWorkspace() {
  return Boolean(vscode.env.remoteName);
}

function config() {
  return vscode.workspace.getConfiguration("hypergatorBridge");
}

function workspaceCwd() {
  const configured = config().get("defaultCwd", "");
  if (configured && configured.trim()) {
    return configured.trim().replace(/^~(?=$|[\\/])/, os.homedir());
  }
  const first = vscode.workspace.workspaceFolders?.[0]?.uri?.fsPath;
  return first || os.homedir();
}

function ensureOutput() {
  if (!output) {
    output = vscode.window.createOutputChannel("HyperGator Bridge");
  }
  return output;
}

function log(message) {
  const line = `[${new Date().toISOString()}] ${message}`;
  ensureOutput().appendLine(line);
}

async function ensureToken(context) {
  const saved = context.globalState.get("bridgeToken");
  if (saved) {
    bridgeToken = saved;
    return bridgeToken;
  }
  bridgeToken = crypto.randomBytes(24).toString("hex");
  await context.globalState.update("bridgeToken", bridgeToken);
  return bridgeToken;
}

function readRequestJson(request) {
  return new Promise((resolve, reject) => {
    let body = "";
    request.setEncoding("utf8");
    request.on("data", (chunk) => {
      body += chunk;
      if (body.length > 1024 * 1024) {
        request.destroy();
        reject(new Error("Request body is too large."));
      }
    });
    request.on("end", () => {
      if (!body.trim()) {
        resolve({});
        return;
      }
      try {
        resolve(JSON.parse(body));
      } catch (error) {
        reject(new Error(`Invalid JSON: ${error.message}`));
      }
    });
    request.on("error", reject);
  });
}

function sendJson(response, statusCode, payload) {
  const text = JSON.stringify(payload, null, 2);
  response.writeHead(statusCode, {
    "content-type": "application/json; charset=utf-8",
    "cache-control": "no-store"
  });
  response.end(text);
}

function bearerToken(request) {
  const header = request.headers.authorization || "";
  const match = /^Bearer\s+(.+)$/i.exec(header);
  return match ? match[1].trim() : "";
}

function isAuthorized(request) {
  if (!bridgeToken) {
    return false;
  }
  const provided = Buffer.from(bearerToken(request));
  const expected = Buffer.from(bridgeToken);
  return provided.length === expected.length && crypto.timingSafeEqual(provided, expected);
}

function shellForPlatform() {
  if (process.platform === "win32") {
    return { shell: "powershell.exe", args: ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command"] };
  }
  const shell = process.env.SHELL || "/bin/bash";
  return { shell, args: ["-lc"] };
}

function trimToMax(text, maxBytes) {
  const bytes = Buffer.from(text, "utf8");
  if (bytes.length <= maxBytes) {
    return { text, truncated: false };
  }
  const sliced = bytes.subarray(bytes.length - maxBytes).toString("utf8");
  return {
    text: `[output truncated to last ${maxBytes} bytes]\n${sliced}`,
    truncated: true
  };
}

function runShellCommand(payload) {
  const command = String(payload.command || "").trim();
  if (!command) {
    throw new Error("Missing command.");
  }

  const cwd = String(payload.cwd || workspaceCwd()).replace(/^~(?=$|[\\/])/, os.homedir());
  const timeoutSeconds = Number(payload.timeoutSeconds || config().get("commandTimeoutSeconds", 300));
  const timeoutMs = Math.max(1, timeoutSeconds) * 1000;
  const maxOutputBytes = Number(payload.maxOutputBytes || config().get("maxOutputBytes", 1048576));
  const shell = shellForPlatform();

  return new Promise((resolve) => {
    const startedAt = new Date();
    const child = childProcess.spawn(shell.shell, [...shell.args, command], {
      cwd,
      env: process.env,
      windowsHide: true
    });

    let stdout = "";
    let stderr = "";
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill("SIGTERM");
    }, timeoutMs);

    child.stdout.on("data", (chunk) => {
      stdout += chunk.toString("utf8");
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk.toString("utf8");
    });
    child.on("error", (error) => {
      clearTimeout(timer);
      resolve({
        ok: false,
        command,
        cwd,
        stdout: "",
        stderr: error.message,
        exitCode: null,
        timedOut: false,
        startedAt: startedAt.toISOString(),
        endedAt: new Date().toISOString()
      });
    });
    child.on("close", (code, signal) => {
      clearTimeout(timer);
      const out = trimToMax(stdout, maxOutputBytes);
      const err = trimToMax(stderr, maxOutputBytes);
      resolve({
        ok: code === 0 && !timedOut,
        command,
        cwd,
        stdout: out.text,
        stderr: err.text,
        stdoutTruncated: out.truncated,
        stderrTruncated: err.truncated,
        exitCode: code,
        signal,
        timedOut,
        startedAt: startedAt.toISOString(),
        endedAt: new Date().toISOString()
      });
    });
  });
}

async function handleRequest(request, response) {
  try {
    const url = new URL(request.url || "/", `http://${request.headers.host || "127.0.0.1"}`);
    if (url.pathname === "/health") {
      sendJson(response, 200, {
        ok: true,
        service: "hypergator-bridge",
        host: currentHost,
        port: currentPort,
        remoteName: vscode.env.remoteName || null,
        cwd: workspaceCwd()
      });
      return;
    }

    if (!isAuthorized(request)) {
      sendJson(response, 401, { ok: false, error: "Unauthorized. Pass Authorization: Bearer <token>." });
      return;
    }

    if (request.method === "POST" && url.pathname === "/run") {
      const payload = await readRequestJson(request);
      log(`run: ${payload.command || ""}`);
      const result = await runShellCommand(payload);
      sendJson(response, 200, result);
      return;
    }

    if (request.method === "GET" && url.pathname === "/status") {
      sendJson(response, 200, {
        ok: true,
        service: "hypergator-bridge",
        host: currentHost,
        port: currentPort,
        remoteName: vscode.env.remoteName || null,
        cwd: workspaceCwd()
      });
      return;
    }

    sendJson(response, 404, { ok: false, error: "Not found." });
  } catch (error) {
    sendJson(response, 500, { ok: false, error: error.message || String(error) });
  }
}

async function stopServer() {
  if (openedTunnel) {
    try {
      openedTunnel.dispose();
    } catch (error) {
      log(`Failed to dispose VS Code forwarded tunnel: ${error.message || String(error)}`);
    }
    openedTunnel = null;
  }
  if (!server) {
    return;
  }
  const old = server;
  server = null;
  await new Promise((resolve) => old.close(resolve));
}

async function startServer(context) {
  await ensureToken(context);
  await stopServer();

  currentHost = config().get("host", "127.0.0.1");
  const requestedPort = Number(config().get("port", 8765));
  const portSearchRange = Math.max(0, Number(config().get("portSearchRange", 20)));
  await listenOnAvailablePort(requestedPort, portSearchRange);

  log(`Bridge requested port: ${requestedPort}`);
  log(`Bridge listening on http://${currentHost}:${currentPort}`);
  log(`Remote name: ${vscode.env.remoteName || "local"}`);
  log(`Default cwd: ${workspaceCwd()}`);
  log(`Token: ${bridgeToken}`);

  if (config().get("autoForwardPort", true)) {
    await openForwardedTunnel();
  }
}

async function listenOnAvailablePort(requestedPort, portSearchRange) {
  let lastError = null;
  for (let offset = 0; offset <= portSearchRange; offset += 1) {
    const port = requestedPort + offset;
    const candidate = http.createServer((request, response) => {
      handleRequest(request, response);
    });
    const listening = await new Promise((resolve, reject) => {
      candidate.once("error", (error) => {
        if (error && error.code === "EADDRINUSE") {
          lastError = error;
          resolve(false);
          return;
        }
        reject(error);
      });
      candidate.listen(port, currentHost, () => resolve(true));
    });
    if (listening) {
      server = candidate;
      currentPort = port;
      if (port !== requestedPort) {
        log(`Requested port ${requestedPort} was busy; using ${port}.`);
      }
      return;
    }
  }
  throw lastError || new Error(`No bridge port was available from ${requestedPort} to ${requestedPort + portSearchRange}.`);
}

async function openForwardedTunnel() {
  if (typeof vscode.workspace.openTunnel !== "function") {
    log("VS Code openTunnel API is not available in this client; forward port 8765 manually.");
    return;
  }

  try {
    openedTunnel = await vscode.workspace.openTunnel({
      remoteAddress: { host: currentHost, port: currentPort },
      localAddressPort: currentPort,
      name: "HyperGator Bridge"
    });
    const localAddress = openedTunnel?.localAddress || `127.0.0.1:${currentPort}`;
    log(`VS Code forwarded bridge port: ${localAddress}`);
  } catch (error) {
    log(`VS Code automatic port forwarding failed: ${error.message || String(error)}`);
    log("If needed, open the Ports panel and forward remote port 8765 manually.");
  }
}

async function showStatus() {
  if (!isRemoteWorkspace()) {
    ensureOutput().show(true);
    log("Status requested from a local VS Code window. The bridge only runs in a remote VS Code workspace.");
    vscode.window.showWarningMessage("HyperGator Bridge only starts in a remote VS Code window.");
    return;
  }
  const message = [
    `HyperGator Bridge: http://${currentHost}:${currentPort}`,
    `Remote: ${vscode.env.remoteName || "local"}`,
    `Default cwd: ${workspaceCwd()}`,
    `Token: ${bridgeToken}`
  ].join("\n");
  ensureOutput().show(true);
  log("Status requested.");
  await vscode.env.clipboard.writeText(bridgeToken || "");
  vscode.window.showInformationMessage("HyperGator Bridge token copied to clipboard.");
  ensureOutput().appendLine(message);
}

async function activate(context) {
  ensureOutput();
  context.subscriptions.push(output);
  context.subscriptions.push(vscode.commands.registerCommand("hypergatorBridge.showStatus", showStatus));
  context.subscriptions.push(vscode.commands.registerCommand("hypergatorBridge.restart", async () => {
    if (!isRemoteWorkspace()) {
      log("Restart requested from a local VS Code window. Ignoring.");
      vscode.window.showWarningMessage("HyperGator Bridge only starts in a remote VS Code window.");
      return;
    }
    await startServer(context);
    vscode.window.showInformationMessage(`HyperGator Bridge restarted on ${currentHost}:${currentPort}.`);
  }));
  context.subscriptions.push(vscode.commands.registerCommand("hypergatorBridge.rotateToken", async () => {
    bridgeToken = crypto.randomBytes(24).toString("hex");
    await context.globalState.update("bridgeToken", bridgeToken);
    await vscode.env.clipboard.writeText(bridgeToken);
    log(`Token rotated: ${bridgeToken}`);
    vscode.window.showInformationMessage("HyperGator Bridge token rotated and copied to clipboard.");
  }));

  if (!isRemoteWorkspace()) {
    log("Local VS Code window detected. HyperGator Bridge server will not start here.");
    return;
  }

  try {
    await startServer(context);
  } catch (error) {
    log(`Failed to start bridge: ${error.message || String(error)}`);
    vscode.window.showErrorMessage(`HyperGator Bridge failed to start: ${error.message || String(error)}`);
  }
}

async function deactivate() {
  await stopServer();
}

module.exports = {
  activate,
  deactivate
};
