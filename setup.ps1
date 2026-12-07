#Requires -Version 5.1
<#
.SYNOPSIS
  Build the dsh-hearing runtime: venv, Python deps, and the Whisper weights.

.DESCRIPTION
  Everything this script creates lives outside the workspace, under
  %USERPROFILE%\.dsh\plugin-runtime\dsh-hearing, and is read-only at runtime.
  After this runs once, the plugin never touches the network again.

  Downloads: Python wheels (~120 MB) + the small Whisper weights (~244 MB).

.PARAMETER Python
  Interpreter to build the venv from. Defaults to `py -3.11`, then `python`.

.PARAMETER Model
  Whisper size to pre-download. Defaults to `small`.

.PARAMETER NoModel
  Build the environment only; skip the weight download.

.EXAMPLE
  .\setup.ps1
#>
param(
  [string]$Python = '',
  [string]$Model = 'small',
  [switch]$NoModel
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$RuntimeDir = if ($env:DSH_HEARING_RUNTIME) { $env:DSH_HEARING_RUNTIME } else { Join-Path $HOME '.dsh\plugin-runtime\dsh-hearing' }
$VenvDir = Join-Path $RuntimeDir 'venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
$ModelDir = Join-Path $RuntimeDir 'models'

function Write-Step($message) { Write-Host "`n==> $message" -ForegroundColor Cyan }
function Write-Ok($message) { Write-Host "    $message" -ForegroundColor Green }
function Write-Warn2($message) { Write-Host "    $message" -ForegroundColor Yellow }

# --- 1. pick an interpreter -------------------------------------------------
Write-Step 'Locating Python 3.11+'
if ($Python -ne '') {
  $base = $Python
  $script:BaseArgs = @()
  Write-Ok "using -Python $Python"
} else {
  # Windows PowerShell 5.1 strips embedded double quotes when it builds the
  # command line for a native program, which turned a dotted version string
  # into a SyntaxError. The probe therefore prints one integer and nothing is
  # quoted inside it.
  $probeCode = 'import sys;print(sys.version_info[0]*100+sys.version_info[1])'

  $candidates = @()
  foreach ($name in @('python', 'py')) {
    $found = Get-Command $name -ErrorAction SilentlyContinue
    if ($found) {
      $preArgs = if ($name -eq 'py') { @('-3.11') } else { @() }
      $candidates += @{ Exe = $found.Source; Args = $preArgs }
    }
  }
  foreach ($root in @("$env:LOCALAPPDATA\Programs\Python", 'C:\Python3', 'C:\Program Files\Python3')) {
    Get-ChildItem $root -Directory -ErrorAction SilentlyContinue |
      Sort-Object Name |
      ForEach-Object {
        $exe = Join-Path $_.FullName 'python.exe'
        if (Test-Path $exe) { $candidates += @{ Exe = $exe; Args = @() } }
      }
  }

  $base = $null
  $fallback = $null
  foreach ($candidate in $candidates) {
    try {
      $probe = & $candidate.Exe @($candidate.Args + @('-c', $probeCode)) 2>$null
      $version = ("$probe").Trim()
      if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+$') { continue }
      $number = [int]$version
      $label = '{0}.{1}' -f [math]::Floor($number / 100), ($number % 100)
      # faster-whisper / ctranslate2 wheels lag the newest CPython, so 3.9-3.12
      # wins even when a 3.13/3.14 install is also present.
      if ($number -ge 309 -and $number -le 312 -and -not $base) {
        $base = $candidate.Exe
        $script:BaseArgs = $candidate.Args
        Write-Ok "$($candidate.Exe) -> Python $label"
        break
      }
      if ($number -gt 312 -and -not $fallback) { $fallback = @{ Exe = $candidate.Exe; Args = $candidate.Args; Label = $label } }
    } catch { }
  }
  if (-not $base -and $fallback) {
    $base = $fallback.Exe
    $script:BaseArgs = $fallback.Args
    Write-Warn2 "only Python $($fallback.Label) found; wheels may be missing for it"
  }
}
if (-not $base) { throw 'No Python 3.9+ found. Install Python 3.11 from python.org and re-run.' }
if (-not $script:BaseArgs) { $script:BaseArgs = @() }

# --- 2. venv ----------------------------------------------------------------
Write-Step "Creating venv at $VenvDir"
New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
if (-not (Test-Path $VenvPython)) {
  & $base @($script:BaseArgs + @('-m', 'venv', $VenvDir))
  if ($LASTEXITCODE -ne 0) { throw 'venv creation failed' }
} else {
  Write-Ok 'already exists'
}
& $VenvPython -c "import sys;print('python', sys.version.split()[0])"

# --- 3. dependencies --------------------------------------------------------
Write-Step 'Installing Python dependencies (this takes a few minutes)'
& $VenvPython -m pip install --disable-pip-version-check --quiet --upgrade pip
if ($LASTEXITCODE -ne 0) { Write-Warn2 'pip self-upgrade failed; continuing with the bundled version' }

& $VenvPython -m pip install --disable-pip-version-check --quiet `
  'faster-whisper==1.2.1' 'av>=13.0.0' 'pillow>=10.0.0' `
  'imageio-ffmpeg>=0.5' 'rapidocr-onnxruntime>=1.3' 'yt-dlp>=2024.1.1'
if ($LASTEXITCODE -ne 0) { throw 'pip install failed (network?) - check connectivity and re-run' }

& $VenvPython -c "import av, faster_whisper, PIL; print('av', av.__version__); print('faster_whisper', faster_whisper.__version__ if hasattr(faster_whisper,'__version__') else 'ok')"
if ($LASTEXITCODE -ne 0) { throw 'dependency import check failed' }

# --- 4. weights -------------------------------------------------------------
if (-not $NoModel) {
  Write-Step "Downloading the '$Model' Whisper weights (offline after this)"
  New-Item -ItemType Directory -Force -Path $ModelDir | Out-Null
  $env:DSH_HEARING_MODEL_DIR = $ModelDir
  $code = @"
import os, sys
from faster_whisper import WhisperModel
root = os.environ['DSH_HEARING_MODEL_DIR']
m = WhisperModel('$Model', device='cpu', compute_type='int8', download_root=root)
print('model ready:', '$Model', '->', root)
"@
  & $VenvPython -c $code
  if ($LASTEXITCODE -ne 0) {
    Write-Warn2 'download failed; retrying through the hf-mirror endpoint'
    $env:HF_ENDPOINT = 'https://hf-mirror.com'
    & $VenvPython -c $code
    if ($LASTEXITCODE -ne 0) { throw "model download failed for '$Model'" }
  }
  $size = (Get-ChildItem $ModelDir -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
  Write-Ok ("weights on disk: {0:N0} MB" -f ($size / 1MB))
}

# --- 5. record the shape ----------------------------------------------------
$manifest = [ordered]@{
  built_at   = (Get-Date).ToString('s')
  runtime    = $RuntimeDir
  python     = (& $VenvPython -c "import sys;print(sys.version.split()[0])").Trim()
  model      = $Model
  model_dir  = $ModelDir
  offline    = $true
}
$manifest | ConvertTo-Json | Set-Content -Path (Join-Path $RuntimeDir 'runtime.json') -Encoding UTF8

Write-Step 'Done'
Write-Ok "runtime: $RuntimeDir"
Write-Ok 'The plugin now runs fully offline. Verify with: .\setup.ps1 -NoModel (should be a no-op)'
