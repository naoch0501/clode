<#
.SYNOPSIS
  デスクトップ版 Drama-3（Drama3.exe）を作る。できた exe は windows\drama3\Drama3.exe に置かれ、
  デスクトップにショートカット「Drama3」ができる。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File C:\clode\windows\drama3\desktop\build.ps1
#>
param([switch]$NoShortcut)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONUTF8 = '1'

$Here = $PSScriptRoot
$Drama3 = Split-Path $Here -Parent
$Venv = Join-Path $Here '.venv'
$Py = Join-Path $Venv 'Scripts\python.exe'

# --- Python ---------------------------------------------------------------------
function Find-Python {
  # 環境変数 DRAMA3_PYTHON で python.exe を直接指定できる
  # Microsoft Store の「python」ダミーは実行すると失敗するので、実際にバージョンを取れるかで判断する
  # （Store 版の本物の Python も WindowsApps にあるので、場所では判断しない）
  $cands = @()
  if ($env:DRAMA3_PYTHON) { $cands += ,@($env:DRAMA3_PYTHON) }
  $cands += ,@('py', '-3')
  $cands += ,@('python')
  $cands += ,@('python3')
  foreach ($c in $cands) {
    $cmd = Get-Command $c[0] -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    # PowerShell 5.1 は ErrorActionPreference=Stop だと stderr 出力で止まるので、ここだけ緩める
    $ErrorActionPreference = 'Continue'
    $ver = $null
    try { $ver = (& $c[0] @($c[1..9] | Where-Object { $_ }) -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null) } catch {}
    $ok = ($LASTEXITCODE -eq 0) -and ("$ver".Trim() -match '^3\.(\d+)$') -and ([int]$Matches[1] -ge 10)
    $ErrorActionPreference = 'Stop'
    if ($ok) { Write-Host "==> Python $("$ver".Trim()) を使います: $($cmd.Source)"; return ,$c }
  }
  return $null
}

if (-not (Test-Path $Py)) {
  $pyCmd = Find-Python
  if (-not $pyCmd) {
    Write-Host "Python 3.10 以上が見つかりません。次を実行してから、PowerShell を開き直してもう一度実行してください:"
    Write-Host ""
    Write-Host "  winget install Python.Python.3.12"
    exit 1
  }
  Write-Host "==> ビルド用の仮想環境を作成: $Venv"
  & $pyCmd[0] @($pyCmd[1..9] | Where-Object { $_ }) -m venv $Venv
  if ($LASTEXITCODE -ne 0) { throw "仮想環境の作成に失敗しました" }
}

$ErrorActionPreference = 'Continue'
& $Py -c "import tkinter" 2>$null
$tkOk = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = 'Stop'
if (-not $tkOk) {
  throw "この Python には tkinter（画面部品）が入っていません。python.org 版か Microsoft Store 版の Python を使ってください。"
}

Write-Host "==> PyInstaller を準備"
& $Py -m pip install --disable-pip-version-check -q --upgrade pyinstaller
if ($LASTEXITCODE -ne 0) { throw "PyInstaller のインストールに失敗しました" }

Write-Host "==> Drama3.exe を作成（1〜2 分）"
$work = Join-Path $Here 'build'
Push-Location $Here
try {
  & $Py -m PyInstaller --noconfirm --clean --onefile --noconsole --name Drama3 `
      --distpath (Join-Path $work 'dist') --workpath (Join-Path $work 'tmp') --specpath $work `
      (Join-Path $Here 'drama3_app.py')
  if ($LASTEXITCODE -ne 0) { throw "exe の作成に失敗しました" }
} finally { Pop-Location }

$exe = Join-Path $Drama3 'Drama3.exe'
Get-Process Drama3 -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Copy-Item -Force (Join-Path $work 'dist\Drama3.exe') $exe
Write-Host "==> できました: $exe"

if (-not $NoShortcut) {
  $desk = [Environment]::GetFolderPath('Desktop')
  $lnk = Join-Path $desk 'Drama3.lnk'
  $sh = New-Object -ComObject WScript.Shell
  $s = $sh.CreateShortcut($lnk)
  $s.TargetPath = $exe
  $s.WorkingDirectory = $Drama3
  $s.Description = 'Drama-3 音声作成'
  $s.Save()
  Write-Host "==> デスクトップにショートカット「Drama3」を作りました"
}
