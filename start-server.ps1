# Starts the relay server (localhost only) or the Cloudflare tunnel. Used by the scheduled tasks.
param([ValidateSet("server","tunnel")][string]$What)
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
if ($What -eq "server") {
  Set-Location "$root\server"
  python -m uvicorn main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1
} else {
  & "C:\Program Files (x86)\cloudflared\cloudflared.exe" tunnel run remotepc
}
