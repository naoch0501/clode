<#
.SYNOPSIS
  Drama-3 Remote（サーバーと裏で動くモデル）を強制終了する。Ctrl + C で止まらないとき用。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File C:\clode\windows\drama3\remote\stop.ps1
#>
$Port = if ($env:DRAMA3_REMOTE_PORT) { [int]$env:DRAMA3_REMOTE_PORT } else { 8765 }
$ServePort = if ($env:DRAMA3_SERVE_PORT) { [int]$env:DRAMA3_SERVE_PORT } else { 18080 }
$n = 0
foreach ($p in @($Port, $ServePort)) {
  Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
    Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue; $n++
  }
}
# speech serve（モデル常駐、ポートは自動で選ばれる）と、1 本ずつ起動するモードの speech tts を止める
Get-Process speech -ErrorAction SilentlyContinue | ForEach-Object {
  Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue; $n++
}
if ($n -gt 0) { Write-Host "止めました。" } else { Write-Host "動いているサーバーはありませんでした。" }
