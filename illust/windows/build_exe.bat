@echo off
rem Build illustgen.exe (PC app) with the C# compiler that comes with Windows (.NET Framework 4).
rem Double-click this file. illustgen.exe is created on your Desktop.
setlocal
pushd "%~dp0"
set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
  echo [ERROR] csc.exe not found. Please enable .NET Framework 4.x in Windows features.
  goto end
)
set "DESK="
for /f "usebackq delims=" %%D in (`powershell -NoProfile -Command "[Environment]::GetFolderPath('Desktop')"`) do set "DESK=%%D"
if "%DESK%"=="" set "DESK=%USERPROFILE%\Desktop"
echo Building "%DESK%\illustgen.exe" ...
"%CSC%" /nologo /codepage:65001 /target:winexe /optimize+ /r:System.Windows.Forms.dll /r:System.Drawing.dll /out:"%DESK%\illustgen.exe" IllustLauncher.cs
if errorlevel 1 (
  echo [ERROR] Build failed. If illustgen.exe is running, close it and try again.
) else (
  echo Done: "%DESK%\illustgen.exe"
)
:end
popd
pause
