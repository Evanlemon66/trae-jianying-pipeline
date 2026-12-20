# Console 解释器解析（console_launcher.ps1 / console_supervisor.ps1 共用）
#
# 目标：任何入口都按同一口径挑选「能真正跑起 Console」的解释器：
#   1) <deps_root>\venv 里的 Python 3.12，且关键包可导入（空 venv / 坏 venv 不算）
#   2) TRAE_PYTHON 指定的 3.12
#   3) py -3.12
#   4) PATH 上的 3.12（绝不静默使用 3.13/3.14）
# 注意：本文件被点源（dot-source），不要修改调用方的 $ErrorActionPreference。

function Get-ConsoleDepsRoot {
    param([string]$Repo)
    $depsRoot = $env:JY_DEPS_ROOT
    if (-not $depsRoot) {
        $preset = Join-Path $Repo 'pipeline\presets.json'
        if (Test-Path $preset) {
            try {
                $depsRoot = [string](Get-Content $preset -Raw -Encoding UTF8 |
                    ConvertFrom-Json).deps_root
            } catch { }
        }
    }
    return $depsRoot
}

function Get-ConsoleVenvPython {
    param([string]$Repo)
    $depsRoot = Get-ConsoleDepsRoot -Repo $Repo
    if (-not $depsRoot) { return '' }
    foreach ($name in @('pythonw.exe', 'python.exe')) {
        $p = Join-Path $depsRoot ('venv\Scripts\' + $name)
        if (Test-Path $p) { return $p }
    }
    return ''
}

function Test-ConsolePy312 {
    param([string]$Exe)
    if (-not $Exe -or -not (Test-Path $Exe)) { return $false }
    try {
        $ver = & $Exe -c "import sys;print('%d.%d'%sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $ver) { return $false }
        return ((($ver | Select-Object -Last 1) -as [string]).Trim() -eq '3.12')
    } catch { return $false }
}

function Test-ConsoleVenvReady {
    # venv 合格判据：3.12 + Console 自身能 import psutil（空 venv 不能直接跑服务）
    param([string]$Repo)
    $venv = Get-ConsoleVenvPython -Repo $Repo
    if (-not $venv) { return '' }
    $probe = $venv
    if ($probe -like '*pythonw.exe') { $probe = $probe -replace 'pythonw\.exe$', 'python.exe' }
    if (-not (Test-ConsolePy312 -Exe $probe)) { return '' }
    try {
        & $probe -c "import psutil" 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { return '' }
    } catch { return '' }
    return $venv
}

function Get-ConsolePython {
    param([string]$Repo)
    $venv = Test-ConsoleVenvReady -Repo $Repo
    if ($venv) { return $venv }

    $candidates = @()
    if ($env:TRAE_PYTHON) { $candidates += $env:TRAE_PYTHON }
    $py = (Get-Command py.exe -ErrorAction SilentlyContinue).Source
    if ($py) {
        try {
            $exe = & $py -3.12 -c "import sys;print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) {
                $candidates += (($exe | Select-Object -Last 1).Trim())
            }
        } catch { }
    }
    foreach ($name in @('python3.12.exe', 'python.exe', 'pythonw.exe')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $candidates += $cmd.Source }
    }
    foreach ($exe in ($candidates | Select-Object -Unique)) {
        if (-not (Test-ConsolePy312 -Exe $exe)) { continue }
        $w = Join-Path (Split-Path -Parent $exe) 'pythonw.exe'
        if (Test-Path $w) { return $w }
        return $exe
    }
    return ''
}
