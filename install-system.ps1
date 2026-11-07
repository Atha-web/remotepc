# Installs server + tunnel + lock-screen helper as boot-time SYSTEM tasks under C:\ProgramData\RemoteAccess.
# Safe to re-run: it also acts as the "update" command after you change code in this folder.
param([string]$UserHome = $env:USERPROFILE, [string]$PythonHome = "C:\Python314")
$ErrorActionPreference = "Stop"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
  Start-Process powershell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -UserHome `"$UserHome`" -PythonHome `"$PythonHome`""
  exit
}
$src  = Split-Path -Parent $PSCommandPath
$dir  = "C:\ProgramData\RemoteAccess"
$cfExe = "C:\Program Files (x86)\cloudflared\cloudflared.exe"
New-Item -ItemType Directory -Force "$dir\logs" | Out-Null
Start-Transcript -Path "$dir\logs\install.log" -Force | Out-Null
try {
  # 1. Lock the install folder: only SYSTEM + Administrators may read/write (code here runs as SYSTEM!)
  icacls $dir /inheritance:r /grant:r "SYSTEM:(OI)(CI)F" "Administrators:(OI)(CI)F" | Out-Null

  # 2. Stop the old per-user server/tunnel (the data is copied below)
  foreach ($n in "RemoteAccess-server","RemoteAccess-tunnel","RemoteAccess-helper") {
    if (Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue) { Stop-ScheduledTask $n -ErrorAction SilentlyContinue; Unregister-ScheduledTask $n -Confirm:$false }
  }
  Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "uvicorn main:app|helper\.py|cloudflared.* tunnel" } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep 2

  # 3. Private Python runtime (the shared C:\Python314 is writable by every user => must not run as SYSTEM)
  Write-Host "Copying Python runtime..."
  robocopy $PythonHome "$dir\py" /MIR /XD __pycache__ Doc Tools test /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "robocopy python failed ($LASTEXITCODE)" }
  $py = "$dir\py\python.exe"
  Write-Host "Installing packages..."
  & $py -s -m pip install --quiet --no-warn-script-location --upgrade fastapi "uvicorn[standard]" websockets pillow
  if ($LASTEXITCODE) { throw "pip failed" }

  # 4. Code + data
  robocopy "$src\server" "$dir\server" /MIR /XD data __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
  robocopy "$src\helper" "$dir\helper" /MIR /XD __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
  New-Item -ItemType Directory -Force "$dir\data","$dir\cloudflared" | Out-Null
  if (-not (Test-Path "$dir\data\app.db") -and (Test-Path "$src\server\data\app.db")) { Copy-Item "$src\server\data\*" "$dir\data" -Recurse }

  # 5. Helper + tunnel config (device token and tunnel credentials end up readable by SYSTEM/Admins only)
  $agent = Get-Content "$UserHome\.remote_agent.json" -Raw | ConvertFrom-Json
  # keep any settings you changed in an existing helper.json; only refresh the pairing details
  $hj = @{ lock_screen = $true; autolock_seconds = 60 }
  if (Test-Path "$dir\helper.json") { (Get-Content "$dir\helper.json" -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $hj[$_.Name] = $_.Value } }
  $hj.server = $agent.server; $hj.device_id = $agent.device_id; $hj.device_token = $agent.device_token
  $hj.allow = @{ screen = [bool]$agent.allow.screen; input = [bool]$agent.allow.input }
  $hj | ConvertTo-Json -Depth 4 | Set-Content "$dir\helper.json" -Encoding UTF8
  $cfg = Get-Content "$UserHome\.cloudflared\config.yml" -Raw
  $credSrc = ([regex]::Match($cfg, 'credentials-file:\s*(.+)')).Groups[1].Value.Trim()
  Copy-Item $credSrc "$dir\cloudflared\cred.json" -Force
  $cfg = $cfg -replace 'credentials-file:.*', "credentials-file: $dir\cloudflared\cred.json"
  Set-Content "$dir\cloudflared\config.yml" $cfg -Encoding ASCII

  # 6. Launch scripts
  Set-Content "$dir\run-server.cmd" "@echo off`r`nset DATA_DIR=$dir\data`r`ncd /d $dir\server`r`n`"$py`" -s -m uvicorn main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-access-log >> $dir\logs\server.log 2>&1" -Encoding ASCII
  Set-Content "$dir\run-tunnel.cmd" "@echo off`r`n`"$cfExe`" tunnel --config $dir\cloudflared\config.yml --no-autoupdate run remotepc >> $dir\logs\tunnel.log 2>&1" -Encoding ASCII
  Set-Content "$dir\run-helper.cmd" "@echo off`r`n`"$py`" -s $dir\helper\helper.py supervisor >> $dir\logs\helper.log 2>&1" -Encoding ASCII

  # 7. Boot-time tasks running as SYSTEM
  $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
  $pr  = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
  foreach ($n in "server","tunnel","helper") {
    $a = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$dir\run-$n.cmd`""
    Register-ScheduledTask -TaskName "RemoteAccess-$n" -Action $a -Trigger (New-ScheduledTaskTrigger -AtStartup) -Principal $pr -Settings $set -Force | Out-Null
    Start-ScheduledTask "RemoteAccess-$n"
  }

  # 8. Keep the PC awake on AC power (a sleeping PC cannot be reached); screen may still turn off / lock
  powercfg /change standby-timeout-ac 0
  powercfg /change hibernate-timeout-ac 0

  # 9. Let normal users read the logs only (so problems can be diagnosed)
  icacls "$dir\logs" /grant "Users:(OI)(CI)R" | Out-Null

  Start-Sleep 8
  Get-ScheduledTask RemoteAccess-* | Select-Object TaskName, State | Format-Table -AutoSize | Out-String | Write-Host
  try { Write-Host "Local server:" (Invoke-WebRequest http://127.0.0.1:8000/ -UseBasicParsing).StatusCode } catch { Write-Host "Local server not ready yet: $_" }
  Write-Host "`nINSTALL DONE"
} catch {
  Write-Host "INSTALL FAILED: $_" -ForegroundColor Red
} finally {
  Stop-Transcript | Out-Null
}
Read-Host "Press Enter to close"
