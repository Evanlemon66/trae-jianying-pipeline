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
        $py = Get-ConsolePython -Repo $Repo
        if ($py) { Write-Host ('下次启动使用解释器：' + $py) }
        else { Write-Host '未找到可用 Python 3.12：下次启动会触发引导（winget 装 3.12 + 建 venv）' -ForegroundColor Yellow }
        if (Test-Path $LnkPath) { Write-Host '登录自启：已开启' }
        else { Write-Host '登录自启：未开启' }
    }
}
