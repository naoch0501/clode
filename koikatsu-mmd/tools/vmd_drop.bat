@echo off
rem VMD / 音源ファイル（またはそれらが入ったフォルダ）をこの .bat にドラッグ＆ドロップしてください。
rem 中身を確認してから、曲ごとのフォルダにまとめて配置します。
chcp 65001 > nul
setlocal
set "HERE=%~dp0"

where py > nul 2>&1
if %errorlevel%==0 (set "PY=py -3") else (set "PY=python")

rem 初回だけ: コイカツ！の場所を聞いて config.ini を作る
if not exist "%HERE%config.ini" (
  echo ---- 初回設定 ----
  %PY% "%HERE%vmd_tool.py" setup
  if errorlevel 1 ( pause & exit /b 1 )
  echo.
)

if "%~1"=="" (
  echo VMD や音源ファイル（またはフォルダ）を、この vmd_drop.bat のアイコンにドラッグ＆ドロップしてください。
  pause
  exit /b 0
)

echo ---- 中身の確認 ----
for %%F in (%*) do (
  if /i "%%~xF"==".vmd" %PY% "%HERE%vmd_tool.py" info "%%~F"
)

set "SONG="
set /p SONG=曲名（フォルダ名・半角英数推奨。空Enterで自動）:
if "%SONG%"=="" (
  %PY% "%HERE%vmd_tool.py" import %*
) else (
  %PY% "%HERE%vmd_tool.py" import %* --name "%SONG%"
)
pause
