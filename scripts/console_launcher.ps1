<#
  Console 启动器（配合根目录「启动Console.bat」/「停止Console.bat」双击使用）
  - start          : 未运行则后台拉起服务，健康检查通过后打开浏览器
  - stop           : 停止服务（先停 supervisor 防止它自动重拉，再收干净服务进程）
                     -WithAutostart 同时关闭登录自启；-Force 跳过「有任务在跑」保护
  - autostart-on   : 在「启动」文件夹放快捷方式（登录时静默起服务，不弹浏览器）
  - autostart-off  : 删除该快捷方式
  - status         : 打印服务与开机自启状态
#>
param(
    [ValidateSet('start', 'stop', 'autostart-on', 'autostart-off', 'status')]
    [string]$Action = 'start',
    [switch]$NoBrowser,
    [switch]$WithAutostart,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Url = 'http://127.0.0.1:8765/'
$Health = $Url + 'api/health'
$LogDir = Join-Path $Repo 'pipeline_ui\_console\logs'
$LnkPath = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\TraeJianyingConsole.lnk'

. (Join-Path $PSScriptRoot 'console_env.ps1')

function Test-Health {
    try {
        $r = Invoke-WebRequest -Uri $Health -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

# 解释器解析统一放在 console_env.ps1：
#   venv(3.12+psutil 探针) → TRAE_PYTHON → py -3.12 → PATH 3.12，绝不静默使用 3.13/3.14

function Start-Console {
    if (Test-Health) { return $true }
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

    # 统一由 supervisor 负责：解析环境 → 必要时引导安装 3.12/venv → 启动服务 →
    # 安装完成收到 restart.flag 后自动切换解释器重启。
    $sup = Join-Path $PSScriptRoot 'console_supervisor.ps1'
    if (-not (Test-Path $sup)) {
        Write-Host ('[错误] 未找到守护脚本：' + $sup) -ForegroundColor Red
        return $false
    }
    Start-Process -FilePath 'powershell.exe' -WindowStyle Hidden `
        -ArgumentList ('-NoProfile -ExecutionPolicy Bypass -File "{0}" -Repo "{1}"' -f $sup, $Repo)
    for ($i = 0; $i -lt 120; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Health) { return $true }
    }
    Write-Host ('[错误] 服务 60 秒内未就绪，请查看日志：' + $LogDir + '（supervisor.log / server.err.log）') -ForegroundColor Red
    return $false
}

# ── 停止服务 ──────────────────────────────────────────────────────
# 顺序要点：supervisor 每 2 秒巡检服务进程，先杀服务会被它重新拉起，
# 因此必须先停 supervisor（/T 连带服务子进程），再按端口与命令行补刀。

function Get-ConsolePortPids {
    param([int]$Port)
    $pids = @()
    try {
        $pids = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop |
            Select-Object -ExpandProperty OwningProcess -Unique)
    } catch { }
    if ($pids.Count -gt 0) { return $pids }
    # 兜底：Get-NetTCPConnection 不可用时用 netstat 解析监听 pid
    try {
        foreach ($line in @(& netstat -ano -p tcp 2>$null)) {
            if ($line -match ('^\s*TCP\s+\S+:' + $Port + '\s+\S+\s+LISTENING\s+(\d+)\s*$')) {
                $pids += [int]$Matches[1]
            }
        }
    } catch { }
    return @($pids | Select-Object -Unique)
}

function Test-ConsoleAppProcess {
    # 只认命令行跑 pipeline_ui\console\app.py 的进程，避免误杀其他服务
    param([int]$ProcId)
    $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $ProcId) -ErrorAction SilentlyContinue
    if (-not $p) { return $false }
    return ([string]$p.CommandLine -like '*pipeline_ui\console\app.py*')
}

function Get-CurrentRunStatus {
    # 服务不可达时返回空串，调用方按「没有任务」处理
    try {
        $r = Invoke-WebRequest -Uri ($Url + 'api/run/current') -UseBasicParsing -TimeoutSec 3
        $j = $r.Content | ConvertFrom-Json
        if ($j.run -and $j.run.status) { return [string]$j.run.status }
        return ''
    } catch { return '' }
}

function Stop-Console {
    param([switch]$WithAutostart, [switch]$Force, [int]$Port = 0)

    # 端口与 $Url 保持同一来源，避免两处写死后走偏
    if (-not $Port) { $Port = [int]([uri]$Url).Port }
    $stateDir = Join-Path $Repo 'pipeline_ui\_console'
    $lockFile = Join-Path $stateDir 'supervisor.json'
    $done = New-Object System.Collections.ArrayList

    # 有任务在跑时停服务等于中断任务：默认拒绝，-Force 才放行
    if (-not $Force) {
        $st = Get-CurrentRunStatus
        if ($st -eq 'running' -or $st -eq 'queued') {
            Write-Host ('[拒绝] Console 里有未结束的任务（status=' + $st + '），停止服务会中断它。') -ForegroundColor Yellow
            Write-Host '       请先在页面「停止任务」后再停服务；确实要强停可加 -Force（停止脚本传 --force）。' -ForegroundColor Yellow
            return $false
        }
    }

    # 1) supervisor：按 supervisor.json 校验命令行，确认是本仓库守护进程才杀
    $supPid = 0
    if (Test-Path $lockFile) {
        try { $supPid = [int](Get-Content $lockFile -Raw -Encoding UTF8 | ConvertFrom-Json).pid } catch { $supPid = 0 }
    }
    if ($supPid) {
        $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $supPid) -ErrorAction SilentlyContinue
        if ($p -and ([string]$p.CommandLine -like '*console_supervisor.ps1*')) {
            & taskkill /PID $supPid /T /F 2>$null | Out-Null
            [void]$done.Add('supervisor pid=' + $supPid)
        }
    }

    # 2) 兜底：监听 8765 且命令行是本仓库 app.py 的进程（手工起服务 / supervisor 先退的场景）
    foreach ($portPid in @(Get-ConsolePortPids -Port $Port)) {
        if (-not (Test-ConsoleAppProcess -ProcId $portPid)) { continue }
        & taskkill /PID $portPid /T /F 2>$null | Out-Null
        [void]$done.Add('服务 pid=' + $portPid)
    }

    # 3) 再兜底：命令行是本仓库 app.py 的 pythonw（venv redirector 与基解释器是父子两个进程，
    #    端口可能记在子进程名下）。已知边界：同机并存多份仓库副本时会一并停掉。
    foreach ($p in @(Get-CimInstance Win32_Process -Filter "name='pythonw.exe'" -ErrorAction SilentlyContinue)) {
        if ([string]$p.CommandLine -notlike '*pipeline_ui\console\app.py*') { continue }
        & taskkill /PID $p.ProcessId /T /F 2>$null | Out-Null
        [void]$done.Add('pythonw pid=' + $p.ProcessId)
    }

    # 4) 等端口与健康检查都归零（taskkill 是异步的）
    for ($i = 0; $i -lt 20; $i++) {
        if (@(Get-ConsolePortPids -Port $Port).Count -eq 0 -and -not (Test-Health)) { break }
        Start-Sleep -Milliseconds 500
    }

    # 5) supervisor 被强杀时不走 finally，锁文件与 restart.flag 会残留；
    #    确认 supervisor 确实退出后再清，避免误删活实例的锁
    $supAlive = $false
    if ($supPid) {
        $supAlive = [bool](Get-CimInstance Win32_Process -Filter ('ProcessId=' + $supPid) -ErrorAction SilentlyContinue)
    }
    if (-not $supAlive) { Remove-Item $lockFile -Force -ErrorAction SilentlyContinue }
    Remove-Item (Join-Path $stateDir 'restart.flag') -Force -ErrorAction SilentlyContinue

    # 6) 需要时同时关登录自启，否则下次登录又会自动起服务
    if ($WithAutostart -and (Test-Path $LnkPath)) {
        Remove-Item $LnkPath -Force
        [void]$done.Add('登录自启快捷方式')
    }

    if ($supAlive -or @(Get-ConsolePortPids -Port $Port).Count -gt 0 -or (Test-Health)) {
        Write-Host '[错误] Console 未完全停止，请查看端口占用：netstat -ano | findstr :8765' -ForegroundColor Red
        return $false
    }
    if ($done.Count -eq 0) {
        Write-Host 'Console 未在运行。' -ForegroundColor Yellow
    } else {
        Write-Host ('已停止：' + ($done -join '、')) -ForegroundColor Green
        Write-Host '浏览器里的 Console 页面会显示连接失败，属正常。' -ForegroundColor Green
    }
    return $true
}

switch ($Action) {
    'start' {
        if (Start-Console) {
            Write-Host ('Console 已就绪：' + $Url) -ForegroundColor Green
            if (-not $NoBrowser) { Start-Process $Url }
        } else { exit 1 }
    }
    'stop' {
        if (-not (Stop-Console -WithAutostart:$WithAutostart -Force:$Force)) { exit 1 }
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
        $py = Get-ConsolePython -Repo $Repo
        if ($py) { Write-Host ('下次启动使用解释器：' + $py) }
        else { Write-Host '未找到可用 Python 3.12：下次启动会触发引导（winget 装 3.12 + 建 venv）' -ForegroundColor Yellow }
        if (Test-Path $LnkPath) { Write-Host '登录自启：已开启' }
        else { Write-Host '登录自启：未开启' }
    }
}
