param([switch]$NoBrowser, [int]$Port = 8765, [string]$ReplayRoot, [string]$DataDir, [switch]$Setup)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (-not $Setup -and -not $NoBrowser -and -not $ReplayRoot -and -not $DataDir) {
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
$runtime = Join-Path $env:LOCALAPPDATA 'FiveAges/BoxTestRecorderRuntime'
$prefix = Join-Path $runtime 'box-test-recorder'
$condaLocation = Join-Path $runtime 'conda-path.txt'
$history = Join-Path $prefix 'conda-meta/history'
$setupHint = '请打开 Miniforge Prompt，进入工具目录，执行 Start.cmd -Setup。'

if ($Setup) {
  $conda = $env:CONDA_EXE
  if (-not $conda -or -not (Test-Path -LiteralPath $conda -PathType Leaf)) {
    throw "未找到 Miniforge 提供的 Conda。$setupHint"
  }
  $definition = Join-Path $PSScriptRoot 'environment.yml'
  $action = if (Test-Path -LiteralPath $history) { 'install' } else { 'create' }
  & $conda $action --yes --prefix $prefix --override-channels -c conda-forge --file $definition
  if ($LASTEXITCODE -ne 0) { throw '配置环境失败。请查看上面的 Conda 报错并检查 conda-forge 的网络连通性。' }
  $unexpectedSource = Select-String -Path (Join-Path $prefix 'conda-meta/*.json') -Pattern 'repo\.anaconda\.com'
  if ($unexpectedSource) { throw '检测到非预期的 Anaconda 官方源包，请检查此环境后重新配置。' }
  & $conda run --prefix $prefix python -c 'import paramiko, PIL, openpyxl, reportlab'
  if ($LASTEXITCODE -ne 0) { throw '环境依赖检查失败，请查看上面的错误。' }
  [IO.File]::WriteAllText($condaLocation, $conda)
  Write-Host '环境配置完成。现在可以双击 Start.cmd 启动测试台。'
  exit 0
}

if (-not (Test-Path -LiteralPath $condaLocation -PathType Leaf) -or -not (Test-Path -LiteralPath $history -PathType Leaf)) {
  Write-Host "还没有为测试台配置独立环境。$setupHint" -ForegroundColor Red
  exit 1
}
$conda = [IO.File]::ReadAllText($condaLocation)
if (-not $conda -or -not (Test-Path -LiteralPath $conda -PathType Leaf)) {
  Write-Host "找不到之前配置的 Miniforge。$setupHint" -ForegroundColor Red
  exit 1
}
$launchArgs = @('-B', (Join-Path $PSScriptRoot 'app.py'), '--port', $Port)
if ($NoBrowser) { $launchArgs += '--no-browser' }
if ($ReplayRoot) { $launchArgs += @('--replay-root', $ReplayRoot) }
if ($DataDir) { $launchArgs += @('--data-dir', $DataDir) }
& $conda run --no-capture-output --prefix $prefix python @launchArgs
exit $LASTEXITCODE
