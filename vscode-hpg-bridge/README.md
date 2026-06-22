# HyperGator Bridge VS Code Extension

This extension runs in the VS Code workspace extension host. When VS Code is
connected to HyperGator through Remote Tunnels, the bridge server runs on the
HyperGator side.

The bridge intentionally does not start in a local VS Code window. It only
starts when `vscode.env.remoteName` is set, such as in a Remote Tunnel window.

It starts a token-protected HTTP server on `127.0.0.1:8765`, asks VS Code to
forward that port, and exposes:

- `GET /health`
- `GET /status` with `Authorization: Bearer <token>`
- `POST /run` with `Authorization: Bearer <token>`

Use VS Code port forwarding or `devtunnel connect <tunnel-id>` to access the
remote port from Windows.

Commands:

- `HyperGator Bridge: Show Status`
- `HyperGator Bridge: Restart Server`
- `HyperGator Bridge: Rotate Token`

The status command copies the token to the clipboard.
