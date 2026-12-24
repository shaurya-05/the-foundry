<#
.SYNOPSIS
  One command to bring the FOUND3RY demo up on THIS machine and tell you, before you walk in, whether it
  will hold: local SQLite backend, a fictional seeded operator, a production frontend build, the planner
  model already loaded in the GPU, and a go / no-go check.

.DESCRIPTION
  Everything is local. Nothing is sent anywhere. Safe to re-run: it clears its own previous demo state.
    backend   http://localhost:8010   (SQLite in %LOCALAPPDATA%\found3ry-demo, local models via Ollama)
    frontend  http://localhost:3015   (production build, no first-load compile lag)
  Ports 8000/3000 are left alone on purpose (production's Docker uses them on this machine).

.PARAMETER Repo
  Optional path to a real local git repo to point the brief at, so one signal is genuinely from git.
  Default: none. Use your own ventures' repo for the "real" demo.

.PARAMETER Rebuild
  Force a fresh frontend build (otherwise reused when the code and API URL are unchanged).

.PARAMETER Stop
  Stop the demo servers and exit.

.EXAMPLE
  .\scripts\demo\start-demo.ps1
  .\scripts\demo\start-demo.ps1 -Repo C:\code\my-venture
  .\scripts\demo\start-demo.ps1 -Stop
#>
[CmdletBinding()]
param(
  [string]$Repo = "",
  [switch]$Rebuild,
  [switch]$Stop
)
$ErrorActionPreference = "Stop"

$Root     = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Backend  = Join-Path $Root "backend"
$Frontend = Join-Path $Root "frontend"
$Py       = Join-Path $Backend ".venv312\Scripts\python.exe"
$Dir      = Join-Path $env:LOCALAPPDATA "found3ry-demo"
$Db       = Join-Path $Dir "foundry_demo.db"
$ApiPort  = 8010
$WebPort  = 3015
$Api      = "http://localhost:$ApiPort"
$Web      = "http://localhost:$WebPort"
# Windows PowerShell 5.1 tries IPv6 (::1) first for "localhost" and waits 2 s per call; probes use the IP.
$ApiIp    = "http://127.0.0.1:$ApiPort"
$WebIp    = "http://127.0.0.1:$WebPort"
$Model    = if ($env:OLLAMA_FACTUAL_MODEL) { $env:OLLAMA_FACTUAL_MODEL } else { "qwen2.5:7b-instruct" }

function Stop-Port([int]$Port) {
  Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
    try { Stop-Process -Id $_.OwningProcess -Force -ErrorAction Stop; Write-Host "  stopped pid $($_.OwningProcess) on :$Port" } catch {}
  }
}
function Step($t)   { Write-Host "`n== $t" -ForegroundColor Cyan }
function Ok($t)     { Write-Host "  [GO]    $t" -ForegroundColor Green }
function Bad($t)    { Write-Host "  [NO-GO] $t" -ForegroundColor Red; $script:Fail += $t }
function Note($t)   { Write-Host "  [note]  $t" -ForegroundColor Yellow }
$script:Fail = @()

if ($Stop) { Stop-Port $ApiPort; Stop-Port $WebPort; Write-Host "demo stopped."; exit 0 }

# ---------------------------------------------------------------- prerequisites
Step "Prerequisites"
if (-not (Test-Path $Py)) { throw "Python venv not found at $Py (create backend\.venv312 first)." }
try { $tags = (Invoke-RestMethod "http://127.0.0.1:11434/api/tags" -TimeoutSec 5).models.name }
catch { throw "Ollama is not running on :11434. Start Ollama, then re-run." }
if ($tags -notcontains $Model) { throw "Model $Model is not pulled. Run: ollama pull $Model" }
Ok "Ollama up, $Model present"
# Same weights, 8K context window and low temperature: see backend\models\h3ro-planner.Modelfile.
$Planner = "found3ry-planner"
$modelfile = Join-Path $env:TEMP "h3ro-planner.Modelfile"
(Get-Content (Join-Path $Backend "models\h3ro-planner.Modelfile")) -replace '^FROM .*', "FROM $Model" | Set-Content $modelfile -Encoding ascii
cmd /c "ollama create $Planner -f ""$modelfile"" >NUL 2>&1"
if ($LASTEXITCODE -ne 0) { throw "could not create the $Planner model from $Model." }
Ok "$Planner ready (8K context, temperature 0)"
if ($Repo -and -not (Test-Path (Join-Path $Repo ".git"))) { throw "-Repo '$Repo' is not a git repository." }

# ---------------------------------------------------------------- clean state
Step "Clean state"
Stop-Port $ApiPort; Stop-Port $WebPort
New-Item -ItemType Directory -Force $Dir | Out-Null
Get-ChildItem $Dir -Filter "foundry_demo.db*" -ErrorAction SilentlyContinue | Remove-Item -Force
Ok "fresh database path $Db"

# ---------------------------------------------------------------- backend
Step "Backend (SQLite, local models, local repos on)"
$env:DATABASE_BACKEND = "sqlite"; $env:SQLITE_DB_PATH = $Db; $env:CACHE_BACKEND = "memory"; $env:GRAPH_BACKEND = "none"
$env:ENABLE_LOCAL_REPOS = "1"; $env:ALLOWED_ORIGINS = $Web
$env:H3RO_PLANNER_MODEL = $Planner; $env:AGENT_CONTEXT_TOKENS = "8192"
$env:JOB_RECORD_DIR = Join-Path $Dir "node"   # this demo's own signing key and ledger
Remove-Item (Join-Path $env:JOB_RECORD_DIR "job_records.jsonl") -Force -ErrorAction SilentlyContinue
$beLog = Join-Path $Dir "backend.log"
$be = Start-Process -FilePath $Py -ArgumentList @("-m","uvicorn","app.main:app","--port","$ApiPort","--log-level","warning") `
        -WorkingDirectory $Backend -RedirectStandardOutput $beLog -RedirectStandardError "$beLog.err" -WindowStyle Hidden -PassThru
$up = $false
for ($i = 0; $i -lt 60; $i++) {
  Start-Sleep -Milliseconds 500
  try { Invoke-RestMethod "$ApiIp/health" -TimeoutSec 2 | Out-Null; $up = $true; break } catch {
    if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -lt 600) { $up = $true; break }
  }
}
if (-not $up) { Get-Content "$beLog.err" -Tail 15 -ErrorAction SilentlyContinue; throw "backend did not come up." }
Ok "backend answering on $Api (pid $($be.Id))"

# ---------------------------------------------------------------- seed
Step "Seed a fictional operator (local only)"
$seedArgs = @("scripts\seed_demo_workspace.py","--api",$ApiIp,"--db",$Db)
if ($Repo) { $seedArgs += @("--repo",$Repo) }
Push-Location $Backend
try { $seedOut = & $Py @seedArgs 2>&1 | Out-String } finally { Pop-Location }
Write-Host ($seedOut.Trim() -split "`n" | ForEach-Object { "  $_" } | Out-String).TrimEnd()
if ($LASTEXITCODE -ne 0) { throw "seeding failed." }

# ---------------------------------------------------------------- frontend
Step "Frontend (production build)"
$stamp = Join-Path $Frontend ".next\demo-build.stamp"
$srcHash = (Get-ChildItem $Frontend -Recurse -Include *.ts,*.tsx,*.css,*.mjs,*.json -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -notmatch "\\(node_modules|\.next)\\" } |
            Sort-Object FullName | ForEach-Object { "$($_.FullName)|$($_.Length)|$($_.LastWriteTimeUtc.Ticks)" } | Out-String)
$want = "$Api|" + [BitConverter]::ToString((New-Object Security.Cryptography.SHA1Managed).ComputeHash([Text.Encoding]::UTF8.GetBytes($srcHash)))
$have = if (Test-Path $stamp) { (Get-Content $stamp -Raw).Trim() } else { "" }
$env:NEXT_PUBLIC_API_URL = $Api; $env:NEXT_PUBLIC_WS_URL = "ws://localhost:$ApiPort"
Push-Location $Frontend
try {
  if ($Rebuild -or $have -ne $want -or -not (Test-Path ".next\BUILD_ID")) {
    Write-Host "  building (about a minute)..."
    # Via cmd with a log file: in Windows PowerShell 5.1, a native command's stderr (npm warnings) under
    # $ErrorActionPreference='Stop' becomes a fatal error even when the build succeeded. Judge by exit code.
    $buildLog = Join-Path $Dir "frontend-build.log"
    cmd /c "npm run build > ""$buildLog"" 2>&1"
    if ($LASTEXITCODE -ne 0) { Get-Content $buildLog -Tail 25; throw "frontend build failed (log: $buildLog)." }
    Set-Content -Path $stamp -Value $want -Encoding ascii
  } else { Ok "build is current, reusing it" }
  $feLog = Join-Path $Dir "frontend.log"
  $fe = Start-Process -FilePath "npm.cmd" -ArgumentList @("run","start","--","-p","$WebPort") -WorkingDirectory $Frontend `
          -RedirectStandardOutput $feLog -RedirectStandardError "$feLog.err" -WindowStyle Hidden -PassThru
} finally { Pop-Location }
$feUp = $false
for ($i = 0; $i -lt 60; $i++) { Start-Sleep -Milliseconds 500; try { Invoke-WebRequest "$WebIp/login" -UseBasicParsing -TimeoutSec 2 | Out-Null; $feUp = $true; break } catch {} }
if (-not $feUp) { throw "frontend did not come up on $Web." }
Ok "frontend answering on $Web"

# ---------------------------------------------------------------- warm the model
Step "Warm the planner model (so the first answer is not a cold load)"
$t0 = Get-Date
$warmBody = @{ model = $Planner; prompt = "ok"; stream = $false; keep_alive = "4h"; options = @{ num_predict = 1 } } | ConvertTo-Json
try { Invoke-RestMethod "http://127.0.0.1:11434/api/generate" -Method Post -Body $warmBody -ContentType "application/json" -TimeoutSec 180 | Out-Null
      Ok ("$Planner loaded in the GPU and held for 4 h ({0:N1}s to load)" -f ((Get-Date) - $t0).TotalSeconds) }
catch { Bad "could not load $Planner : $($_.Exception.Message)" }

# ---------------------------------------------------------------- go / no-go
Step "Go / no-go"
try {
  $login = Invoke-RestMethod "$ApiIp/api/auth/login" -Method Post -ContentType "application/json" `
           -Body (@{ email = "maya@demo.found3ry.test"; password = "demo-operator-2026" } | ConvertTo-Json)
  $h = @{ Authorization = "Bearer $($login.access_token)" }
  $today = (Get-Date).ToString("yyyy-MM-dd")
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $b = Invoke-RestMethod "$ApiIp/api/brief/today?date=$today" -Headers $h -TimeoutSec 30
  $sw.Stop()
  $needs = ($b.sections | Where-Object { $_.key -eq "needs" }).items
  if ($b.headline) { Ok ("brief generated in {0} ms: ""{1}""" -f $sw.ElapsedMilliseconds, $b.headline) } else { Bad "brief has no headline" }
  if (@($b.next_actions).Count -ge 1) { Ok "$(@($b.next_actions).Count) next actions, $(@($needs).Count) items need attention" } else { Bad "brief has no next actions" }
  if ($b.coverage.sources -and $b.coverage.not_connected) { Ok "coverage footer present (read: $($b.coverage.sources -join ', '))" } else { Bad "coverage footer missing" }
  $withEvidence = @($needs | Where-Object { $_.evidence -and @($_.evidence).Count -gt 0 }).Count
  if ($withEvidence -eq @($needs).Count -and @($needs).Count -gt 0) { Ok "every 'needs you' line has evidence ($withEvidence/$(@($needs).Count))" } else { Bad "some lines have no evidence ($withEvidence/$(@($needs).Count))" }
} catch { Bad "brief check failed: $($_.Exception.Message)" }

try {
  $r = Invoke-WebRequest "$WebIp/dashboard" -UseBasicParsing -TimeoutSec 15
  if ($r.StatusCode -eq 200) { Ok "dashboard route serves" }
} catch { Bad "dashboard route failed: $($_.Exception.Message)" }

if (-not (Get-NetTCPConnection -LocalPort 11434 -State Listen -ErrorAction SilentlyContinue)) { Bad "Ollama not listening" }
$ps = (Invoke-RestMethod "http://127.0.0.1:11434/api/ps").models.name
if ($ps -contains "${Planner}:latest") { Ok "$Planner is resident in the GPU" } else { Bad "$Planner is not resident" }
try { $gpu = (& nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader 2>$null); if ($gpu) { Note "GPU memory used/total: $gpu" } } catch {}
Note "Network: the rules brief and local-repo reading need none. Turn Wi-Fi off before you start if the room allows."

Write-Host ""
if ($script:Fail.Count -gt 0) {
  Write-Host "NO-GO: $($script:Fail.Count) check(s) failed. Fix before presenting:" -ForegroundColor Red
  $script:Fail | ForEach-Object { Write-Host "   - $_" -ForegroundColor Red }
  exit 1
}
Write-Host "GO. Open  $Web/login  and sign in once (the session then persists):" -ForegroundColor Green
Write-Host "      email     maya@demo.found3ry.test"
Write-Host "      password  demo-operator-2026      (exists only in this local demo database)"
Write-Host "   Then go to $Web/dashboard. The brief is the screen."
Write-Host "   Stop everything with:  .\scripts\demo\start-demo.ps1 -Stop"
exit 0
