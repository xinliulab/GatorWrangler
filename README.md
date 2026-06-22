# GatorWrangler

**GatorWrangler** is a one-command helper for UF HyperGator Open OnDemand + VS Code Remote Tunnels + Codex workflows.

It watches an existing Open OnDemand interactive session, waits through the queue, launches remote VS Code, starts a VS Code tunnel, brings up a token-protected command bridge, verifies the remote shell with text output, and can hand a goal file to `codex exec`.

Jump to: [English](#english) | [中文](#中文)

## English

### What It Does

GatorWrangler automates the repetitive path from a queued HyperGator session to a Codex-controllable remote shell:

1. Open the Open OnDemand session page.
2. Wait until the queued session becomes runnable.
3. Click `Launch VSCode`.
4. Start `code tunnel` inside the remote VS Code desktop.
5. Complete VS Code/GitHub device authorization when needed.
6. Connect local VS Code to the remote tunnel.
7. Start the HyperGator Bridge extension on the remote side.
8. Verify command execution through a text API instead of screenshots.
9. Optionally launch `codex exec` with a goal file.

### Repository Layout

- `hpg_auto.py`, `hpg_auto.ps1`, `hpg_auto.bat`, `hpg_auto.sh`: one-command entry points.
- `hypergator_replay.py`: Open OnDemand and VS Code tunnel automation.
- `hpg_bridge_client.py`: local client for the remote command bridge.
- `hpg_config.py`: shared config loading.
- `hypergator_config.example.json`: safe config template.
- `vscode-hpg-bridge/`: VS Code extension that runs in the remote workspace.
- `goal.example.md`: sample goal file for Codex.
- `requirements.txt`: Python dependencies.

### First-Time Setup

Install:

- Python 3
- VS Code
- VS Code Remote Tunnels extension
- Microsoft Dev Tunnels CLI

Create your private local config:

```powershell
Copy-Item hypergator_config.example.json hypergator_config.json
notepad hypergator_config.json
```

Set at least:

```json
{
  "session_url": "https://ondemand.rc.ufl.edu/pun/sys/dashboard/batch_connect/sessions",
  "browser": "msedge",
  "tunnel_name": "your-vscode-tunnel-name",
  "remote_folder": "~",
  "bridge_url": "",
  "bridge_port": 8765,
  "cleanup_bridge_port": 8765
}
```

Do not commit `hypergator_config.json`. It is ignored by `.gitignore`.

### Install The Bridge Extension

Package the VS Code extension:

```powershell
.\package_hpg_bridge.ps1
```

Install the generated VSIX from `vscode-hpg-bridge/` in the **remote VS Code tunnel window**, not only in the local VS Code window.

In the remote VS Code window, open Command Palette:

```text
Ctrl+Shift+P
HyperGator Bridge: Show Status
```

Copy the token and save it locally:

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py configure --token "<bridge-token>"
```

If VS Code shows a forwarded URL such as `https://example-8765.region.devtunnels.ms`, you may save it too:

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py configure --url "https://example-8765.region.devtunnels.ms"
```

The orchestrator can also fall back to local `devtunnel connect` on `127.0.0.1:8765`.

### One Command

Create a local config from the sample first:

```powershell
Copy-Item hypergator_config.example.json hypergator_config.json
```

Put task-specific paths in `hypergator_config.json`, not in the wrapper scripts:

```json
{
  "goal": "goal.example.md",
  "run_codex": true,
  "codex_path": "",
  "codex_model": "gpt-5.5",
  "codex_approval": "never",
  "codex_sandbox": "workspace-write"
}
```

`codex_path` may be left empty to use auto-detection. If Windows resolves
Codex to a `WindowsApps` alias that fails with `Access is denied`, set
`codex_path` to the real executable under `%LOCALAPPDATA%\OpenAI\Codex\bin\...`.

Windows:

```powershell
.\hpg_auto.ps1
.\hpg_auto.bat
```

For an unattended overnight run, prefer config values. You can still override
them on the command line:

```powershell
.\hpg_auto.ps1 --codex-model gpt-5.5 --codex-approval never --codex-sandbox workspace-write
```

Use a different goal file by editing `hypergator_config.json` or passing
`--goal`:

```powershell
.\hpg_auto.ps1 --goal goals\my_hpg_task.md --codex-model gpt-5.5
```

### Goal Markdown And Codex Prompt

You normally write only a private goal Markdown file, such as `goal.example.md`
or `goals/my_hpg_task.md`. That file should describe the research task,
paths, success criteria, runtime limits, and evidence you want preserved.

When `hpg_auto.py` runs with `--run-codex`, it reads that goal file and wraps it
with a built-in HyperGator instruction template. The template tells Codex how
to use `hpg_bridge_client.py`, how to read remote stdout/stderr, and how to
avoid screenshot-based terminal control. The combined prompt is written to:

```text
.hypergator_auto/codex-hpg-prompt.md
```

Then `hpg_auto.py` passes that generated prompt to `codex exec`.

In short:

```text
your private goal Markdown
  + hpg_auto.py HyperGator bridge template
  = .hypergator_auto/codex-hpg-prompt.md
  -> codex exec
```

Do not edit or publish `.hypergator_auto/codex-hpg-prompt.md`; it is generated
for the current run and may contain private experiment details. Commit only
safe examples such as `goal.example.md`.

`--run-codex` writes the generated prompt plus Codex logs under
`.hypergator_auto/`:

- `codex-hpg-prompt.md`: the exact prompt handed to `codex exec`
- `codex-exec-*.out.log`: Codex stdout, or JSONL events when `--codex-json` is set
- `codex-exec-*.err.log`: Codex progress and errors
- `codex-exec-*.last.md`: Codex final message

macOS/Linux:

```bash
./hpg_auto.sh --goal goal.example.md --run-codex
```

### Manual Bridge Test

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py status
.\.venv\Scripts\python.exe hpg_bridge_client.py run -- "hostname; whoami; pwd"
```

The `status` result must show a non-null `remoteName`, such as:

```json
{
  "ok": true,
  "remoteName": "tunnel"
}
```

If `remoteName` is `null`, the bridge is running locally and should not be used for HyperGator commands.

### Automatic Recovery

GatorWrangler tries to repair common unattended failures:

- Kills stale remote bridge listeners with `fuser -k 8765/tcp` before starting `code tunnel`.
- Detects when the bridge accidentally runs in a local VS Code window.
- Detects stale local `devtunnel.exe` listeners and restarts them.
- Detects private VS Code devtunnel URLs returning `401`, `403`, or `406`.
- Tries `devtunnel access create <tunnel-id> -p <bridge-port> --anonymous`.
- Falls back to local `devtunnel connect` and `http://127.0.0.1:<bridge-port>`.
- Uses the working bridge URL for verification and Codex handoff.

### Troubleshooting

Remote port is busy:

```bash
lsof -nP -iTCP:8765 -sTCP:LISTEN
kill <PID>
```

VS Code forwarded URL is private:

```text
Ports panel -> right-click bridge port -> Port Visibility -> Public
```

Then save the URL:

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py configure --url "https://example-8765.region.devtunnels.ms"
```

The forwarded URL can be Public because the bridge still requires its own bearer token for `/status` and `/run`.

`HyperGator Bridge: Show Status` is not a shell command. Run it from the VS Code Command Palette.

### Privacy

Do not publish:

- `.hypergator_auto/`
- `.venv/`
- `hypergator_config.json`
- bridge tokens
- real devtunnels URLs
- local screenshots or run archives
- personal usernames or cluster node names

Only publish `hypergator_config.example.json`.

## 中文

### 这个项目做什么

**GatorWrangler（驯鳄助手）** 用来自动完成 HyperGator Open OnDemand、VS Code Remote Tunnel 和 Codex 之间的重复连接流程。

它会从已有的 Open OnDemand interactive session 页面开始，等待队列，点击 `Launch VSCode`，在远程 VS Code 里启动 `code tunnel`，处理 GitHub/VS Code 授权，连接本地 VS Code，再启动一个远程命令 bridge。这样 Codex 可以通过文字 stdout/stderr 控制 HyperGator，而不是靠截图读 terminal。

### 文件结构

- `hpg_auto.py`, `hpg_auto.ps1`, `hpg_auto.bat`, `hpg_auto.sh`：一条命令总入口。
- `hypergator_replay.py`：等待 Open OnDemand 队列、launch、启动 VS Code tunnel。
- `hpg_bridge_client.py`：本地访问远程 bridge 的命令行客户端。
- `hpg_config.py`：读取配置。
- `hypergator_config.example.json`：可以公开的配置模板。
- `vscode-hpg-bridge/`：安装到远程 VS Code 的 extension。
- `goal.example.md`：Codex goal 示例。
- `requirements.txt`：Python 依赖。

### 第一次设置

安装：

- Python 3
- VS Code
- VS Code Remote Tunnels extension
- Microsoft Dev Tunnels CLI

创建自己的本地配置：

```powershell
Copy-Item hypergator_config.example.json hypergator_config.json
notepad hypergator_config.json
```

至少修改：

```json
{
  "session_url": "https://ondemand.rc.ufl.edu/pun/sys/dashboard/batch_connect/sessions",
  "browser": "msedge",
  "tunnel_name": "your-vscode-tunnel-name",
  "remote_folder": "~",
  "bridge_url": "",
  "bridge_port": 8765,
  "cleanup_bridge_port": 8765
}
```

不要提交 `hypergator_config.json`。它已经在 `.gitignore` 里。

### 安装 Bridge Extension

打包 VS Code extension：

```powershell
.\package_hpg_bridge.ps1
```

把 `vscode-hpg-bridge/` 里生成的 VSIX 安装到**远程 tunnel 的 VS Code 窗口**，不是只安装到本地 VS Code。

在远程 VS Code 里打开 Command Palette：

```text
Ctrl+Shift+P
HyperGator Bridge: Show Status
```

复制 token，在本地保存：

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py configure --token "<bridge-token>"
```

如果 VS Code 给了类似 `https://example-8765.region.devtunnels.ms` 的 forwarded URL，也可以保存：

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py configure --url "https://example-8765.region.devtunnels.ms"
```

如果 URL 不可用，总脚本会尝试回退到本地 `devtunnel connect` 和 `127.0.0.1:8765`。

### 一条命令运行

Windows：

```powershell
.\hpg_auto.ps1
```

带 Codex goal：

```powershell
.\hpg_auto.ps1 --goal goal.example.md --run-codex
```

### Goal Markdown 和 Codex Prompt 的关系

通常你只需要写一个自己的私有 goal Markdown 文件，例如 `goal.example.md`
或 `goals/my_hpg_task.md`。这个文件描述研究任务、路径、成功标准、运行时间限制、
以及需要保存哪些证据。

当 `hpg_auto.py` 使用 `--run-codex` 运行时，它会读取这个 goal 文件，并把它放进
一个内置的 HyperGator 模板里。这个模板会告诉 Codex 如何使用
`hpg_bridge_client.py`，如何读取远程 stdout/stderr，以及不要依赖截图来读
terminal。合成后的完整提示词会写到：

```text
.hypergator_auto/codex-hpg-prompt.md
```

然后 `hpg_auto.py` 会把这个生成的 Markdown 交给 `codex exec`。

也就是：

```text
你的私有 goal Markdown
  + hpg_auto.py 的 HyperGator bridge 模板
  = .hypergator_auto/codex-hpg-prompt.md
  -> codex exec
```

不要编辑或上传 `.hypergator_auto/codex-hpg-prompt.md`；它是每次运行自动生成的，
里面可能包含你的真实实验目标。GitHub 上只应该保留 `goal.example.md` 这样的安全示例。

macOS/Linux：

```bash
./hpg_auto.sh --goal goal.example.md --run-codex
```

### 手动测试 Bridge

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py status
.\.venv\Scripts\python.exe hpg_bridge_client.py run -- "hostname; whoami; pwd"
```

`status` 里必须看到非空的 `remoteName`，例如：

```json
{
  "ok": true,
  "remoteName": "tunnel"
}
```

如果 `remoteName` 是 `null`，说明 bridge 跑在本地，不是 HyperGator，不能用于远程命令。

### 自动恢复能力

GatorWrangler 会尽量自动修复无人值守时常见的问题：

- 启动 `code tunnel` 前自动运行 `fuser -k 8765/tcp`，清理远程旧 bridge。
- 检测 bridge 是否误跑在本地 VS Code。
- 检测旧的本地 `devtunnel.exe`，必要时停止并重连。
- 检测 Private devtunnels URL 导致的 `401`、`403`、`406`。
- 自动尝试 `devtunnel access create <tunnel-id> -p <bridge-port> --anonymous`。
- 自动回退到本地 `devtunnel connect` 和 `http://127.0.0.1:<bridge-port>`。
- 后续 verify 和 Codex handoff 会使用本轮实际可用的 bridge URL。

### 常见问题

远程端口被占用：

```bash
lsof -nP -iTCP:8765 -sTCP:LISTEN
kill <PID>
```

VS Code forwarded URL 是 Private：

```text
Ports 面板 -> 右键 bridge port -> Port Visibility -> Public
```

然后保存 URL：

```powershell
.\.venv\Scripts\python.exe hpg_bridge_client.py configure --url "https://example-8765.region.devtunnels.ms"
```

这个 forwarded URL 可以设成 Public，因为 bridge 自己还要求 bearer token 才能访问 `/status` 和 `/run`。

`HyperGator Bridge: Show Status` 不是 bash 命令，要在 VS Code Command Palette 里运行。

### 隐私

不要发布：

- `.hypergator_auto/`
- `.venv/`
- `hypergator_config.json`
- bridge token
- 真实 devtunnels URL
- 截图、run archive
- 个人用户名、节点名

只发布 `hypergator_config.example.json`。
