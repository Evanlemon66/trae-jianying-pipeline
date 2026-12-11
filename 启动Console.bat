@echo off
chcp 65001 >nul
rem Self-heal: strip duplicated BOMs before PowerShell parses the launcher
powershell -NoProfile -ExecutionPolicy Bypass -Command "$files=@('%~dp0scripts\console_launcher.ps1','%~dp0scripts\normalize_bom.ps1','%~dp0pipeline\install_deps.ps1'); foreach($p in $files){ if(Test-Path $p){ $t=[IO.File]::ReadAllText($p); $s=$t.TrimStart([char]0xFEFF); if($s.Length -ne $t.Length){ [IO.File]::WriteAllText($p,$s,(New-Object Text.UTF8Encoding($true))) } } }"
if exist "%~dp0scripts\normalize_bom.ps1" powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\normalize_bom.ps1" -Quiet
if /I "%~1"=="--no-browser" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\console_launcher.ps1" -Action start -NoBrowser
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\console_launcher.ps1" -Action start
)
if errorlevel 1 pause
