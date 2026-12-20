@echo off
chcp 65001 >nul
rem Self-heal: strip duplicated BOMs before PowerShell parses the launcher
powershell -NoProfile -ExecutionPolicy Bypass -Command "$files=@('%~dp0scripts\console_launcher.ps1','%~dp0scripts\normalize_bom.ps1'); foreach($p in $files){ if(Test-Path $p){ $t=[IO.File]::ReadAllText($p); $s=$t.TrimStart([char]0xFEFF); if($s.Length -ne $t.Length){ [IO.File]::WriteAllText($p,$s,(New-Object Text.UTF8Encoding($true))) } } }"
if exist "%~dp0scripts\normalize_bom.ps1" powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\normalize_bom.ps1" -Quiet
rem Optional args: --with-autostart / --force / --force-autostart
set "EXTRA="
if /I "%~1"=="--with-autostart" set "EXTRA=-WithAutostart"
if /I "%~1"=="--force" set "EXTRA=-Force"
if /I "%~1"=="--force-autostart" set "EXTRA=-Force -WithAutostart"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\console_launcher.ps1" -Action stop %EXTRA%
pause
