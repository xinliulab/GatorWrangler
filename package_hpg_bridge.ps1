Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExtensionDir = Join-Path $Root "vscode-hpg-bridge"

Push-Location $ExtensionDir
try {
    npx --yes @vscode/vsce package --allow-missing-repository --no-dependencies
} finally {
    Pop-Location
}
