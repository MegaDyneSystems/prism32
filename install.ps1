param(
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

function Info($msg) { Write-Host "  $msg" }
function Ok($msg) { Write-Host "  * $msg" }
function Warn($msg) { Write-Host "  ! $msg" }

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Source = Join-Path $ScriptDir "prism32.py"
$HomeDir = [Environment]::GetFolderPath("UserProfile")
$Runtime = Join-Path $HomeDir ".prism32"
$InstallDir = Join-Path ([Environment]::GetFolderPath("LocalApplicationData")) "Programs\Prism32"
$Target = Join-Path $InstallDir "prism32.py"
$CmdShim = Join-Path $InstallDir "prism32.cmd"

Write-Host ""
Write-Host "  Prism32 Windows Installer v7.10.6"
Write-Host ""

if (!(Test-Path $Source)) {
    throw "prism32.py not found next to install.ps1"
}

$Python = $null
$PythonArgs = @()
foreach ($candidate in @("py", "python3", "python")) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd) {
        try {
            if ($candidate -eq "py") {
                & $candidate -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,7) else 1)" | Out-Null
                # Native exit codes do NOT throw in Windows PowerShell —
                # without this check the MS-Store python stub was accepted.
                if ($LASTEXITCODE -ne 0) { $Python = $null; continue }
                $Python = $candidate
                $PythonArgs = @("-3")
            } else {
                & $candidate -c "import sys; raise SystemExit(0 if sys.version_info >= (3,7) else 1)" | Out-Null
                if ($LASTEXITCODE -ne 0) { $Python = $null; continue }
                $Python = $candidate
                $PythonArgs = @()
            }
            break
        } catch {
            $Python = $null
            $PythonArgs = @()
        }
    }
}

if (!$Python) {
    throw "Python 3.7+ not found. Install Python 3.7+ and rerun this script. Windows 7/Vista-era systems need a compatible Python 3.7 install."
}

New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
New-Item -ItemType Directory -Force -Path $Runtime | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Runtime "plugins") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Runtime "skills") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Runtime "sessions") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Runtime "evolve") | Out-Null

Copy-Item -Force $Source $Target
Ok "Installed $Target"

$pyLine = if ($Python -eq "py") { "py -3" } else { $Python }
Set-Content -Path $CmdShim -Encoding ASCII -Value "@echo off`r`n$pyLine `"$Target`" %*`r`n"
Ok "Command shim $CmdShim"

try {
    & $Python @PythonArgs $Target --setup-runtime | Out-Null
    if ($LASTEXITCODE -ne 0) { Warn "Runtime setup failed; run prism32 --setup-runtime later" }
    else { Ok "Runtime memory/harness/evolve setup complete" }
} catch {
    Warn "Runtime setup skipped; run prism32 --setup-runtime later"
}

# ── Scan for remote llama.cpp instances on the local network ──
$ConfigFile = Join-Path $Runtime "config.json"
if (-not (Test-Path $ConfigFile)) {
    Write-Host ""
    Info "Scanning network for remote llama.cpp instances..."
    $ScanResult = try {
        & $Python -c @'
import socket, urllib.request, json, concurrent.futures, sys, os

# Parallel + fast (live report 2026-12-21: "install scan takes long"):
# TCP preflight before HTTP (a dead host costs one short TCP window),
# bounded batches with an explicit wait per batch (256 in-flight — the
# same bound as the in-app scanner), NO partial-results cap (the old
# as_completed(timeout=12) abandoned most of the range mid-scan), a
# cold-start retry for boxes still loading a model from disk, the FULL
# /24 (the old .1-.30 + .100-.120 window missed live boxes), and
# localhost always probed.
TCP_TIMEOUT = 0.45
HTTP_TIMEOUT = 2.5
HTTP_RETRY_TIMEOUT = 12.0
BATCH = 256

def _tcp_ok(ip, port, timeout=TCP_TIMEOUT):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False

def probe(ip, port):
    if not _tcp_ok(ip, port):
        return None
    def _fetch(timeout):
        url = "http://{0}:{1}/v1/models".format(ip, port)
        req = urllib.request.Request(url, headers={"User-Agent": "Prism32-Installer"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    def _parse(data):
        # Accept every OpenAI-compatible shape: data[].id (OpenAI/vLLM),
        # models[].name/.model (llama.cpp, KoboldCpp legacy), bare list.
        # HTML pages / 404s / web apps on common ports must never pass.
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            models = [m.get("id") or m.get("name") or "" for m in data["data"]]
        elif isinstance(data, dict) and isinstance(data.get("models"), list):
            models = [m.get("id") or m.get("name") or m.get("model") or "" for m in data["models"]]
        elif isinstance(data, list):
            models = [m.get("id") or m.get("name") or "" for m in data]
        else:
            models = []
        return [m for m in models if m]
    try:
        try:
            models = _parse(_fetch(HTTP_TIMEOUT))
        except Exception as e:
            # Cold-start retry: network TIMEOUTS only (a model still
            # loading from disk); HTTP errors fail instantly.
            if "timed out" not in str(e).lower() and "timeout" not in str(e).lower():
                return None
            models = _parse(_fetch(HTTP_RETRY_TIMEOUT))
    except Exception:
        return None
    if not models:
        return None
    return {"ip": ip, "port": port, "models": models[:8]}

# Get local subnet — prefer real adapter IP over hostname (Hyper-V/WSL)
subnet = os.environ.get("PRISM32_SCAN_SUBNET") or None
own_ip = None
try:
    import subprocess
    out = subprocess.check_output(["ipconfig"], stderr=subprocess.DEVNULL, timeout=5).decode(errors="replace")
    for line in out.splitlines():
        line = line.strip()
        if "IPv4" in line and ":" in line:
            ip = line.split(":")[-1].strip()
            if "." in ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                own_ip = ip
                if not subnet:
                    octets = ip.split(".")
                    subnet = ".".join(octets[:3])
                break
except Exception:
    pass

if not subnet:
    try:
        h = socket.gethostname()
        ip = socket.gethostbyname(h)
        octets = ip.split(".")
        if len(octets) == 4 and not ip.startswith("127."):
            if not own_ip:
                own_ip = ip
            subnet = ".".join(octets[:3])
    except Exception:
        pass

if not subnet:
    print("[]")
    sys.exit(0)

PORTS = [8080, 8000, 8081, 5000, 11434, 8082, 8087, 8090, 8091, 8001, 3000]
_env_ports = os.environ.get("PRISM32_SCAN_PORTS")
if _env_ports:
    try:
        PORTS = [int(p) for p in _env_ports.split(",") if p.strip()]
    except Exception:
        pass

# Full /24 — windowed ranges missed live boxes on .147/.163/.167/.244/.245
ips = ["{0}.{1}".format(subnet, i) for i in range(1, 255)]
if own_ip:
    ips = [ip for ip in ips if ip != own_ip]
# Localhost is always probed too (local strata/ollama/llama.cpp)
if os.environ.get("PRISM32_SCAN_LOCALHOST", "1") not in ("0", "no", "false"):
    ips.insert(0, "127.0.0.1")

targets = [(ip, p) for ip in ips for p in PORTS]
found = []
# Bounded batches of BATCH parallel probes, waiting for each batch —
# every batch completes: no endpoint is silently dropped.
for _i in range(0, len(targets), BATCH):
    batch = targets[_i:_i + BATCH]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(batch)) as ex:
        futs = {ex.submit(probe, ip, p): (ip, p) for ip, p in batch}
        concurrent.futures.wait(futs)
        for f, (ip, p) in futs.items():
            try:
                r = f.result(timeout=1)
                if r:
                    found.append(r)
            except Exception:
                pass

seen = set()
unique = []
for r in found:
    key = "{0}:{1}".format(r["ip"], r["port"])
    if key not in seen:
        seen.add(key)
        unique.append(r)
print(json.dumps(unique))
'@ 2>$null
    } catch { "[]" }

    $ScanCount = try { ($ScanResult | ConvertFrom-Json).Count } catch { 0 }
    if ($ScanCount -gt 0) {
        Ok "Found $ScanCount remote llama.cpp instance(s)"
        $ScanResult | ConvertFrom-Json | ForEach-Object {
            $url = "http://$($_.ip):$($_.port)"
            $model = if ($_.models.Count -gt 0) { $_.models[0] } else { "default" }
            Write-Host "  [$($url)]  model: $model"
        }

        # Multi-endpoint subagent swarm: the non-main endpoints become
        # subagent providers (config.json subagent_fallbacks) so when N
        # agents are called they route across the N endpoints.
        $AddSwarm = "Y"
        if ($ScanCount -gt 1) {
            Write-Host ""
            Info "Multiple endpoints found - they can serve as a subagent swarm."
            Info "Non-main endpoints become subagent providers (subagent_fallbacks)."
        }
        $ans = Read-Host "  Add other found endpoints as subagent providers? [Y/n]"
        if ($ans) { $AddSwarm = $ans }

        # Build config with scanned providers
        $Providers = @{}
        $SubFallbacks = @()
        $FirstUrl = ""
        $FirstModel = "default"
        $i = 1
        $ScanResult | ConvertFrom-Json | ForEach-Object {
            $key = "llama_remote_$i"
            $url = "http://$($_.ip):$($_.port)"
            $model = if ($_.models.Count -gt 0) { $_.models[0] } else { "default" }
            if ($i -eq 1) {
                $FirstUrl = $url
                $FirstModel = $model
                $Providers[$key] = @{ api_base = $url; model = $model; api_key = "" }
            } elseif ($AddSwarm -notmatch '^[nN]') {
                $Providers[$key] = @{ api_base = $url; model = $model; api_key = "" }
                $SubFallbacks += $key
            }
            $i++
        }
        if ($AddSwarm -match '^[nN]') {
            Warn "Skipped - only the first endpoint was added as the main provider"
        } elseif ($SubFallbacks.Count -gt 0) {
            Ok "Subagent swarm: $($SubFallbacks -join ', ')"
        }

        $Config = @{
            theme = "phosphor"
            provider = "llama_remote_1"
            model = $FirstModel
            api_base = $FirstUrl
            api_key = ""
            max_history = 2000
            max_response_tokens = 8192
            cmd_timeout = 600
            goal_max_steps = 1000
            stream = $false
            max_memory_ctx = 1024
            subagent_model = ""
            verify_ssl = $true
            agent_name = "MDS"
            providers = $Providers
        }
        if ($SubFallbacks.Count -gt 0) {
            $Config.subagent_fallbacks = $SubFallbacks
        }
        $Config | ConvertTo-Json -Depth 5 | Set-Content -Path $ConfigFile
        Ok "Config created (provider: llama_remote_1 @ $FirstUrl)"
    } else {
        Warn "No remote llama.cpp instances found on local network"
        Warn "No AI provider configured — run 'prism32' then /setup to configure one"
    }
}

$PathUser = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $PathUser) { $PathUser = "" }   # fresh profiles return $null — TrimEnd on it crashed the script
if ($PathUser -notlike "*$InstallDir*") {
    [Environment]::SetEnvironmentVariable("Path", ($PathUser.TrimEnd(';') + ";" + $InstallDir), "User")
    Warn "Added Prism32 to user PATH. Open a new terminal before running prism32."
}

Write-Host ""
Info "Run: prism32"
Info "Startup memory: $(Join-Path $Runtime 'startup_memory.md')"
Info "Harness scan: $(Join-Path $Runtime 'harnesses.json')"
Info "Evolve docs: $(Join-Path $Runtime 'evolve\evolve.md')"
Write-Host ""
