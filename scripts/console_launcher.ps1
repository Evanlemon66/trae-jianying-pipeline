<#
  Console 启动器（配合根目录「启动Console.bat」双击使用）
  - start          : 未运行则后台拉起服务，健康检查通过后打开浏览器
  - autostart-on   : 在「启动」文件夹放快捷方式（登录时静默起服务，不弹浏览器）
  - autostart-off  : 删除该快捷方式
  - status         : 打印服务与开机自启状态
#>
param(
    [ValidateSet('start', 'autostart-on', 'autostart-off', 'status')]
    [string]$Action = 'start',
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Url = 'http://127.0.0.1:8765/'
$Health = $Url + 'api/health'
$LogDir = Join-Path $Repo 'pipeline_ui\_console\logs'
$LnkPath = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\TraeJianyingConsole.lnk'

function Test-Health {
    try {
        $r = Invoke-WebRequest -Uri $Health -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Get-DepsVenvPython {
    # 依赖目录优先：<deps_root>\venv\Scripts（presets.json / JY_DEPS_ROOT 指向 D:\AI_Deps 等）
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
    if (-not $depsRoot) { return '' }
    foreach ($name in @('pythonw.exe', 'python.exe')) {
        $p = Join-Path $depsRoot ('venv\Scripts\' + $name)
        if (Test-Path $p) { return $p }
    }
    return ''
}

function Get-ProjectPython {
    # 项目依赖锁定 Python 3.12（rapidocr 1.4.4 不支持 3.13+）。
    # 优先依赖目录 venv，其次 TRAE_PYTHON，再次 py -3.12；绝不静默使用 3.14。
    $venv = Get-DepsVenvPython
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
        if (-not $exe -or -not (Test-Path $exe)) { continue }
        try {
            $ver = & $exe -c "import sys;print('%d.%d'%sys.version_info[:2])" 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $ver) { continue }
            if ((($ver | Select-Object -Last 1).Trim()) -ne '3.12') { continue }
            $w = Join-Path (Split-Path -Parent $exe) 'pythonw.exe'
            if (Test-Path $w) { return $w }
            return $exe
        } catch { }
    }
    return ''
}

function Start-Console {
    if (Test-Health) { return $true }
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
    $py = Get-ProjectPython
    if (-not $py) {
        Write-Host '[错误] 未找到 Python 3.12（项目依赖锁定 3.12；可用 TRAE_PYTHON 指定解释器路径）。' -ForegroundColor Red
        return $false
    }
    # 服务日志重定向到文件时，Windows 下子进程 stdout 会落回 ANSI/GBK，
    # 日志里的 ✅/⚠️ 等字符直接 print 会 UnicodeEncodeError（UI 准入页「加载失败」）。
    # 显式给子进程 UTF-8 stdout，与 envinit/runner 对子进程的口径一致。
    $env:PYTHONIOENCODING = 'utf-8'
    Start-Process -FilePath $py -ArgumentList 'pipeline_ui\console\app.py' -WorkingDirectory $Repo -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir 'server.out.log') `
        -RedirectStandardError (Join-Path $LogDir 'server.err.log')
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Health) { return $true }
    }
    Write-Host ('[错误] 服务 20 秒内未就绪，请查看日志：' + $LogDir) -ForegroundColor Red
    return $false
}

switch ($Action) {
    'start' {
        if (Start-Console) {
            Write-Host ('Console 已就绪：' + $Url) -ForegroundColor Green
            if (-not $NoBrowser) { Start-Process $Url }
        } else { exit 1 }
    }
    'autostart-on' {
        $sh = New-Object -ComObject WScript.Shell
        $s = $sh.CreateShortcut($LnkPath)
        # 指向 bat：bat 会先做 BOM 自愈，避免登录自启时脚本被重复 BOM 弄坏
        $s.TargetPath = Join-Path $Repo '启动Console.bat'
        $s.Arguments = '--no-browser'
        $s.WorkingDirectory = $Repo
        $s.WindowStyle = 7
        $s.Description = 'Trae 剪映流水线 Console 登录自启'
        $s.Save()
        Write-Host '已开启登录自启（只起服务，不弹浏览器）。' -ForegroundColor Green
    }
    'autostart-off' {
        if (Test-Path $LnkPath) {
            Remove-Item $LnkPath -Force
            Write-Host '已关闭登录自启。' -ForegroundColor Green
        } else {
            Write-Host '当前未开启登录自启。' -ForegroundColor Yellow
        }
    }
    'status' {
        if (Test-Health) { Write-Host ('服务运行中：' + $Url) -ForegroundColor Green }
        else { Write-Host '服务未运行。' -ForegroundColor Yellow }
        if (Test-Path $LnkPath) { Write-Host '登录自启：已开启' }
        else { Write-Host '登录自启：未开启' }
    }
}
