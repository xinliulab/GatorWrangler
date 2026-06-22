param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Args
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    $SystemPython = Get-Command py -ErrorAction SilentlyContinue
    if ($SystemPython) {
        & py -3 -m venv .venv
    } else {
        & python -m venv .venv
    }
}

& $Python -m pip install -r requirements.txt

& $Python hpg_auto.py @Args
exit $LASTEXITCODE
