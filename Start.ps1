param([switch]$NoBrowser, [int]$Port = 8765, [string]$ReplayRoot, [string]$DataDir)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not $NoBrowser -and -not $ReplayRoot -and -not $DataDir) {
  $url = "http://127.0.0.1:$Port/"
  try {
    $health = Invoke-RestMethod -Uri ($url + 'api/health') -TimeoutSec 1 -ErrorAction Stop
    if ($health.service -eq 'box-test-recorder' -and -not $health.replay) {
      Start-Process -FilePath $url
      exit 0
    }
  } catch {
    # Start the local recorder if the expected instance is unavailable.
  }
}
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) {
  $base = 'D:/AppPosition/Miniforge3/python.exe'
  if (-not (Test-Path -LiteralPath $base)) { $base = (Get-Command python -ErrorAction Stop).Source }
  & $base -m venv (Join-Path $PSScriptRoot '.venv')
  if ($LASTEXITCODE -ne 0) { throw 'Cannot initialize the local Python environment.' }
}
& $python -c 'import paramiko, PIL, openpyxl, reportlab'
if ($LASTEXITCODE -ne 0) {
  & $python -m pip --isolated install --index-url https://pypi.org/simple -r (Join-Path $PSScriptRoot 'requirements.txt')
  if ($LASTEXITCODE -ne 0) { throw 'Cannot install recorder dependencies from PyPI.' }
}
$launchArgs = @('-B', (Join-Path $PSScriptRoot 'app.py'), '--port', $Port)
if ($NoBrowser) { $launchArgs += '--no-browser' }
if ($ReplayRoot) { $launchArgs += @('--replay-root', $ReplayRoot) }
if ($DataDir) { $launchArgs += @('--data-dir', $DataDir) }
& $python @launchArgs
exit $LASTEXITCODE
