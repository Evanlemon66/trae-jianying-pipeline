<#
  Console 守护进程（由 console_launcher.ps1 的 start 动作拉起）

  职责：
    1. 每轮启动前解析解释器：venv(3.12+psutil 探针) → TRAE_PYTHON → py -3.12 → PATH 3.12
    2. 完全没有 3.12 时，调用 install_deps.ps1 -BootstrapOnly（winget 装 3.12 + 建 venv，不装依赖）
    3. 以选中的解释器启动 app.py，等健康
    4. 监视 restart.flag（依赖安装成功后由安装 wrapper 写入）→ 重新解析解释器并重启服务
    5. 服务异常退出时按退避重启；连续失败 3 次落日志退出，避免崩溃风暴
    6. 单实例：supervisor.json 记录 pid，已有存活实例则直接退出
#>
param(
    [string]$Repo = '',
    [int]$Port = 8765
)

$ErrorActionPreference = 'Continue'
if (-not $Repo) { $Repo = Split-Path -Parent $PSScriptRoot }
. (Join-Path $PSScriptRoot 'console_env.ps1')

$StateDir = Join-Path $Repo 'pipeline_ui\_console'
$LogDir = Join-Path $StateDir 'logs'
$LockFile = Join-Path $StateDir 'supervisor.json'
$Flag = Join-Path $StateDir 'restart.flag'
$StopFlag = Join-Path $StateDir 'stop.flag'
$Log = Join-Path $LogDir 'supervisor.log'
New-Item -ItemType Directory -Force -Path $LogDir, $StateDir | Out-Null

function Log($m) {
    $line = ('[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m)
    Add-Content -Path $Log -Value $line -Encoding UTF8
}

function Test-Health {
    try {
        $r = Invoke-WebRequest -Uri ('http://127.0.0.1:{0}/api/health' -f $Port) -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Test-SupervisorAlive {
    if (-not (Test-Path $LockFile)) { return $false }
    try {
        $j = Get-Content $LockFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $j.pid) { return $false }
        $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + [int]$j.pid) -ErrorAction SilentlyContinue
        if (-not $p) { return $false }
        return ([string]$p.CommandLine -like '*console_supervisor.ps1*')
    } catch { return $false }
}

if (Test-SupervisorAlive) { Log '已有 supervisor 在运行，本实例退出'; exit 0 }
@{ pid = $PID; started_at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') } |
    ConvertTo-Json | Set-Content -Path $LockFile -Encoding UTF8
Log ('supervisor 启动 pid={0} repo={1}' -f $PID, $Repo)
Remove-Item $Flag -Force -ErrorAction SilentlyContinue
# 上次「页面停止服务」遗留的标记必须清掉，否则本实例刚起就自杀
Remove-Item $StopFlag -Force -ErrorAction SilentlyContinue

$failures = 0
$shutdown = $false
try {
    while ($true) {
        $py = Get-ConsolePython -Repo $Repo
        if (-not $py) {
            Log '未找到可用的 Python 3.12 / venv，运行引导（仅安装 3.12 并建 venv，不装依赖）'
            $installer = Join-Path $Repo 'pipeline\install_deps.ps1'
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $installer -BootstrapOnly *>> $Log
            Log ('引导退出码: ' + $LASTEXITCODE)
            $py = Get-ConsolePython -Repo $Repo
        }
        if (-not $py) {
            Log '引导后仍无可用 Python 3.12，supervisor 退出（请手动运行 pipeline\install_deps.ps1）'
            break
        }
        Remove-Item $Flag -Force -ErrorAction SilentlyContinue
        Log ('使用解释器: ' + $py)

        $env:PYTHONIOENCODING = 'utf-8'
        $p = Start-Process -FilePath $py -ArgumentList 'pipeline_ui\console\app.py' `
            -WorkingDirectory $Repo -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput (Join-Path $LogDir 'server.out.log') `
            -RedirectStandardError (Join-Path $LogDir 'server.err.log')

        $ready = $false
        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-Health) { $ready = $true; break }
        }
        if (-not $ready) {
            Log ('服务未就绪，停止进程 pid=' + $p.Id + '（详见 server.err.log）')
            # Windows venv 的 pythonw.exe 是 redirector，会再拉起基解释器子进程，
            # 必须 /T 连子进程一起结束，否则端口仍被占用导致下一轮起不来。
            try { & taskkill /PID $p.Id /T /F 2>$null | Out-Null } catch { }
            $failures++
            if ($failures -ge 3) {
                Log '连续 3 次启动失败，supervisor 退出；请查看 server.err.log 或手动运行 install_deps.ps1'
                break
            }
            Start-Sleep -Seconds 5
            continue
        }
        $failures = 0
        Log ('服务就绪 pid=' + $p.Id)

        while ($true) {
            Start-Sleep -Seconds 2
            if (Test-Path $StopFlag) {
                # 页面「停止 Console 服务」：结束服务后本实例不再重启它
                Log '收到 stop.flag（页面请求停止服务），结束服务并退出 supervisor'
                Remove-Item $StopFlag -Force -ErrorAction SilentlyContinue
                $shutdown = $true
                break
            }
            if (Test-Path $Flag) {
                Log '收到 restart.flag（依赖已安装），用新环境重启服务'
                Remove-Item $Flag -Force -ErrorAction SilentlyContinue
                break
            }
            $p.Refresh()
            if ($p.HasExited) {
                Log ('服务进程退出 code=' + $p.ExitCode + '，准备重启')
                break
            }
        }

        try {
            $p.Refresh()
            if (-not $p.HasExited) {
                # /T 连 venv redirector 拉起的基解释器子进程一起结束，避免端口残留
                & taskkill /PID $p.Id /T /F 2>$null | Out-Null
            }
        } catch { }

        if ($shutdown) { break }
    }
} finally {
    Remove-Item $LockFile -Force -ErrorAction SilentlyContinue
    Log 'supervisor 退出'
}
