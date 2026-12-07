#Requires -Version 5.1
<#
.SYNOPSIS
  Self-test: synthesize known speech with SAPI, then transcribe it with the sidecar.

.DESCRIPTION
  Produces test\sample-zh.wav inside the workspace (so the plugin's path fence
  accepts it), runs py\ears.py against it, and prints both the expected and the
  actual text. The point is to prove the pipeline end to end without needing the
  user to supply audio.

.EXAMPLE
  .\test\selftest.ps1
#>
param(
  [string]$Text = '这是一次本地转写测试。今天是二零二六年十月二十八日，我们在测试 DeepSeek Harness 的耳朵插件。'
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $PSScriptRoot
$runtime = if ($env:DSH_HEARING_RUNTIME) { $env:DSH_HEARING_RUNTIME } else { Join-Path $HOME '.dsh\plugin-runtime\dsh-hearing' }
$python = Join-Path $runtime 'venv\Scripts\python.exe'
$sidecar = Join-Path $here 'py\ears.py'
$outDir = Join-Path $here 'test'
$wav = Join-Path $outDir 'sample-zh.wav'

if (-not (Test-Path $python)) { throw "runtime missing: $python (run setup.ps1 first)" }
New-Item -ItemType Directory -Force -Path $outDir | Out-Null

Write-Host '==> synthesizing test audio' -ForegroundColor Cyan
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$voice = $synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh-*' } | Select-Object -First 1
if (-not $voice) { throw 'no zh-CN speech voice installed' }
$synth.SelectVoice($voice.VoiceInfo.Name)
$synth.SetOutputToWaveFile($wav)
$synth.Speak($Text)
$synth.Dispose()
Write-Host ("    {0} ({1:N0} KB) voice={2}" -f $wav, ((Get-Item $wav).Length / 1KB), $voice.VoiceInfo.Name) -ForegroundColor Green

Write-Host '==> expected text' -ForegroundColor Cyan
Write-Host "    $Text"

Write-Host '==> probe' -ForegroundColor Cyan
$probe = & $python $sidecar probe --path $wav
$probe | Write-Host

Write-Host '==> transcribe' -ForegroundColor Cyan
$env:DSH_HEARING_MODEL_DIR = Join-Path $runtime 'models'
# stdout and stderr must stay separate: the sidecar's answer is one JSON line on
# stdout, while faster-whisper prints progress warnings on stderr.
$errFile = Join-Path $env:TEMP 'dsh-hearing-selftest.err'
$result = & $python $sidecar transcribe --path $wav --language zh --model small --outdir $outDir 2>$errFile
if ($LASTEXITCODE -ne 0) {
  throw "transcribe failed (exit $LASTEXITCODE): $((Get-Content $errFile -Raw))"
}

$parsed = ($result -join "`n") | ConvertFrom-Json
if (-not $parsed.ok) { throw 'transcribe returned ok=false' }
Write-Host ("    language={0} p={1:N2} segments={2} chars={3} elapsed={4}s speed={5}x" -f `
  $parsed.language, $parsed.language_probability, $parsed.segments, $parsed.chars, $parsed.elapsed_s, $parsed.speed_vs_realtime) -ForegroundColor Green
Write-Host '==> actual text' -ForegroundColor Cyan
Write-Host ("    " + $parsed.preview)
Write-Host ("    transcript: " + $parsed.transcript_path) -ForegroundColor Green

# Crude similarity: character overlap, enough to catch a broken pipeline.
$expected = ($Text -replace '[，。]', '')
$actual = ($parsed.preview -replace '[，。\s]', '')
$hit = 0
foreach ($ch in $expected.ToCharArray()) { if ($actual.Contains($ch)) { $hit++ } }
$ratio = if ($expected.Length -gt 0) { $hit / $expected.Length } else { 0 }
Write-Host ("==> recall: {0:P0} (字符命中率，低于 60% 说明链路有问题)" -f $ratio) -ForegroundColor $(if ($ratio -ge 0.6) { 'Green' } else { 'Red' })
