<#
.SYNOPSIS
  スマホから使う Drama-3 Remote を起動する。初回は Python の仮想環境とファイアウォールの設定も行う。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File C:\clode\windows\drama3\remote\start.ps1

.NOTES
  止めるときはこの画面で Ctrl + C。
  環境変数 DRAMA3_REMOTE_PORT でポートを変えられる（既定 8765）。
#>
param([switch]$SkipFirewall)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

$Here = $PSScriptRoot
$Venv = Join-Path $Here '.venv'
$Py = Join-Path $Venv 'Scripts\python.exe'
$Port = if ($env:DRAMA3_REMOTE_PORT) { [int]$env:DRAMA3_REMOTE_PORT } else { 8765 }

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
    Write-Host "Python 3.10 以上が見つかりません。次を実行してから、PowerShell を開き直してもう一度 start.ps1 を実行してください:"
    Write-Host ""
    Write-Host "  winget install Python.Python.3.12"
    exit 1
  }
  Write-Host "==> 仮想環境を作成: $Venv"
  & $pyCmd[0] @($pyCmd[1..9] | Where-Object { $_ }) -m venv $Venv
  if ($LASTEXITCODE -ne 0) { throw "仮想環境の作成に失敗しました" }
}

# requirements.txt が変わったときだけ pip install する
$req = Join-Path $Here 'requirements.txt'
$stamp = Join-Path $Venv 'requirements.sha256'
$hash = (Get-FileHash -Algorithm SHA256 $req).Hash
if (-not (Test-Path $stamp) -or (Get-Content $stamp -Raw).Trim() -ne $hash) {
  Write-Host "==> 必要なパッケージをインストール"
  & $Py -m pip install --disable-pip-version-check -q -r $req
  if ($LASTEXITCODE -ne 0) { throw "pip install に失敗しました" }
  Set-Content -Path $stamp -Value $hash
}

# --- ファイアウォール（初回だけ、管理者の確認あり） ---------------------------------------
$ruleName = "Drama3 Remote ($Port)"
if (-not $SkipFirewall -and -not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
  Write-Host "==> ファイアウォールに許可ルールを追加します（Tailscale と自宅のネットワークからだけ、ポート $Port）"
  Write-Host "    管理者の確認画面が出たら「はい」を押してください。"
  $cmd = "New-NetFirewallRule -DisplayName '$ruleName' -Direction Inbound -Protocol TCP -LocalPort $Port " +
         "-RemoteAddress 100.64.0.0/10,LocalSubnet -Action Allow -Profile Any | Out-Null"
  try {
    Start-Process powershell -Verb RunAs -Wait -ArgumentList @('-NoProfile', '-Command', $cmd)
  } catch {
    Write-Warning "ファイアウォールの設定をスキップしました。スマホから繋がらない場合は start.ps1 をもう一度実行してください。"
  }
}

# --- 前回の残り（強制終了したときに残った speech serve）を止める --------------------------
$orphans = @(Get-CimInstance Win32_Process -Filter "Name='speech.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -like '* serve *' })
foreach ($o in $orphans) {
  Stop-Process -Id $o.ProcessId -Force -ErrorAction SilentlyContinue
  Write-Host "==> 前回残っていた speech serve を終了しました (PID $($o.ProcessId))"
}

# --- 起動 -----------------------------------------------------------------------
Write-Host "==> Drama-3 Remote を起動します（初回はモデルの読み込みに数分かかります）"
& $Py (Join-Path $Here 'app.py')
