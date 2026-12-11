# Starts the TVS Follow-up portal on this PC and publishes it through a Cloudflare Tunnel.
# Run from this folder:  powershell -ExecutionPolicy Bypass -File .\start_online.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    python -m venv ..\.venv
    & $py -m pip install -r requirements.txt
}

$env:PORT = "8000"
$env:TRUST_PROXY = "1"            # behind the tunnel
$env:SESSION_COOKIE_SECURE = "1"  # tunnel serves https

Start-Process -FilePath $py -ArgumentList "serve.py" -WorkingDirectory $PSScriptRoot -WindowStyle Minimized
Start-Sleep -Seconds 5

$cf = (Get-Command cloudflared -ErrorAction SilentlyContinue).Source
if (-not $cf) { $cf = "C:\Program Files (x86)\cloudflared\cloudflared.exe" }
Write-Host "Starting tunnel - look for the https://....trycloudflare.com address below."
& $cf tunnel --url http://127.0.0.1:8000
