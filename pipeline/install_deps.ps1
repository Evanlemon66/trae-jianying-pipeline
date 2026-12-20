#Requires -Version 5.1
<#
.SYNOPSIS
  剪映 pipeline 一键依赖安装（Windows / PowerShell 5.1+）

.DESCRIPTION
  以本机已验证环境为参考基线，但安装时按当前机器状态自动选择最优组件：
    - NVIDIA GPU 且驱动 >=528  -> torch/torchaudio CUDA 版 (cu126)，demucs GPU 加速 (~42x)
      驱动 460~527               -> torch cu118；无 NVIDIA / 更旧驱动 -> torch CPU 版
    - Ollama 翻译模型分级: 显存>=20G 或 内存>=64G -> qwen3:32b；显存>=12G 或 内存>=32G -> qwen3:14b
      显存>=7G 或 内存>=24G -> qwen3:8b；内存>=12G -> qwen3:4b；更低 -> qwen3:1.7b
    - whisper 兜底模型分级: 显存>=12G -> large-v3-turbo；>=6G -> medium；>=3G -> small；
      >=1.5G -> base；纯 CPU 内存>=16G -> small(int8)；>=8G -> base；更低 -> tiny
    - ASR 链路固定: 云端(videocaptioner) -> 本地 Paraformer(int8, CPU) -> faster-whisper(分级)
  所有工具/模型/缓存统一放 -DepsRoot（未指定时依次读 JY_DEPS_ROOT -> presets.json 的 deps_root，
  都没有直接报错，不再写死任何盘符），并写入用户级环境变量：
    HF_HUB_CACHE / TORCH_HOME / OLLAMA_MODELS / PATH(ffmpeg) / pip cache-dir
  需要管理员的三项（长路径开关 / VC++ Redistributable / 缺失 ffmpeg 的 winget 安装）
  统一由 pipeline\install_deps_admin.ps1 处理；Console 会先跑两边 -DetectOnly，
  只有存在管理员项时才弹一次 UAC，随后主脚本以普通权限继续。
  每次运行都会在 pipeline\_env_profile.json 写入机器画像，pipeline 运行时据此选择
  whisper 模型/设备；-DetectOnly 只探测+写画像，不安装任何组件。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File pipeline\install_deps.ps1
  powershell -ExecutionPolicy Bypass -File pipeline\install_deps.ps1 -DetectOnly
  powershell -ExecutionPolicy Bypass -File pipeline\install_deps.ps1 -TorchChannel cpu -SkipOllama
  powershell -ExecutionPolicy Bypass -File pipeline\install_deps.ps1 -IncludeTest
#>
param(
    [string]$DepsRoot = "",
    [ValidateSet("auto","cu126","cu118","cpu")] [string]$TorchChannel = "auto",
    [string]$OllamaModel = "auto",            # auto / qwen3:8b / qwen3:14b / ... / none
    [ValidateSet("auto","tiny","base","small","medium","large-v3-turbo")]
    [string]$WhisperModel = "auto",
    [string]$PipIndexUrl = "https://pypi.tuna.tsinghua.edu.cn/simple",  # 留空则用官方源
    [switch]$DetectOnly,                       # 只做硬件探测+写画像，不安装
    [switch]$SkipOllama,
    [switch]$SkipModels,
    [switch]$SkipPlaywrightBrowser,
    [switch]$SkipWhisperWarmup,
    [switch]$IncludeTest,                      # 额外安装 requirements-dev.txt（pytest 等），仅开发/验证用
    [switch]$BootstrapOnly,                    # 只确保 Python 3.12 + venv 存在（Console 首次启动引导），不装依赖
    [switch]$UiOnly                            # 仅 UI 自动化依赖：跳过 torch/funasr/Ollama/模型/Chromium，保留 ffmpeg
)

$ErrorActionPreference = "Stop"
$ProgressPreference    = "SilentlyContinue"   # IWR 大文件下载提速
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Info($m)  { Write-Host $m -ForegroundColor Cyan }
function Ok($m)    { Write-Host "  [OK] $m" -ForegroundColor Green }
function Warn($m)  { Write-Host "  [WARN] $m" -ForegroundColor Yellow }
function Fail($m)  { Write-Host "  [FAIL] $m" -ForegroundColor Red }
function Step($n,$t,$m) { Write-Host ""; Info "[$n/$t] $m" }

function Test-PyVersion($exe, $major, $minor) {
    if (-not $exe -or -not (Test-Path $exe)) { return $false }
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'SilentlyContinue'
    try {
        $v = & $exe --version 2>&1
        $s = ($v | Out-String).Trim()
        return ($s -match "^Python $major\.$minor(\.|$)")
    } catch { return $false }
    finally { $ErrorActionPreference = $saved }
}

function Get-Py312Base {
    # 项目锁定 3.12（rapidocr 1.4.4 不支持 3.13+）。只认 3.12，拒绝 3.13/3.14。
    # 1) py launcher -3.12（最准，能定位任意盘符安装的 3.12）
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        $out = & $pyCmd.Source -3.12 -c "import sys;print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) {
            $p = (($out | Select-Object -Last 1) -as [string]).Trim().Trim('"')
            if (Test-PyVersion $p 3 12) { return $p }
        }
    }
    # 2) 固定候选路径（含自定义盘符安装，如 D:\Python312）
    foreach ($c in @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        "D:\Python312\python.exe",
        "C:\Python312\python.exe"
    )) { if (Test-PyVersion $c 3 12) { return $c } }
    # 3) PATH 上的 python（只接受 3.12，不会误拿 3.14）
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and (Test-PyVersion $cmd.Source 3 12)) { return $cmd.Source }
    return $null
}

function Ensure-DepsVenv($basePy, $depsRoot) {
    # 保证 <deps_root>\venv 是一个 3.12 venv：合格则复用，否则用基解释器创建（坏 venv 用 --clear 重建）。
    $venvPy = Join-Path $depsRoot "venv\Scripts\python.exe"
    if (Test-PyVersion $venvPy 3 12) { return $venvPy }
    if (-not $basePy) { throw "未找到 Python 3.12 基解释器，无法在 $depsRoot 创建 venv" }
    if (-not (Test-Path $depsRoot)) { New-Item -ItemType Directory -Force -Path $depsRoot | Out-Null }
    Ok "创建依赖目录 venv（基解释器 $basePy）→ $depsRoot\venv"
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & $basePy -m venv (Join-Path $depsRoot "venv") --upgrade-deps --clear
    $ErrorActionPreference = $saved
    if (-not (Test-PyVersion $venvPy 3 12)) { throw "venv 创建失败或版本不是 3.12：$venvPy" }
    return $venvPy
}

$TOTAL = 10
$summary = [System.Collections.Generic.List[string]]::new()

# ============================================================
Step 1 $TOTAL "环境探测（Python / GPU / 内存 / 磁盘）"
# ============================================================

# --- Python：项目锁定 3.12（rapidocr 1.4.4 不支持 3.13+）。先找/装一个 3.12 基解释器，再用它建 venv ---
$Py = $null; $PyPre = @()
$basePy = Get-Py312Base
if (-not $basePy) {
    Warn "未找到 Python 3.12，尝试用 winget 安装 ..."
    winget install Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    $basePy = Get-Py312Base
    if (-not $basePy) { throw "Python 3.12 安装失败，请手动安装 Python 3.12 后重跑本脚本" }
    Warn "Python 3.12 已安装，继续创建 venv"
}
$Py = $basePy
$pyVer = & $Py --version 2>&1
Ok "Python 3.12 基解释器: $pyVer ($Py)"
$summary += "Python base: $pyVer"

# --- GPU 探测 ---
$gpuName = ""; $gpuDriver = 0; $gpuVramGB = 0
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($smi) {
    try {
        $gpuName   = (& nvidia-smi --query-gpu=name --format=csv,noheader 2>$null | Select-Object -First 1).Trim()
        $gpuDriver = [double]((& nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>$null | Select-Object -First 1).Trim())
        $gpuVramGB = [math]::Round((& nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1) / 1024, 1)
    } catch {}
}
if ($gpuName) { Ok "GPU: $gpuName (driver $gpuDriver, VRAM ${gpuVramGB}GB)" } else { Warn "未检测到 NVIDIA GPU，torch 将使用 CPU 版" }
$summary += "GPU: $(if ($gpuName) { "$gpuName / driver $gpuDriver / ${gpuVramGB}GB" } else { 'none' })"

# --- 内存 ---
$ramGB = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB, 1)
Ok "RAM: ${ramGB}GB"
$summary += "RAM: ${ramGB}GB"

# --- 依赖根目录：-DepsRoot 参数 -> JY_DEPS_ROOT -> presets.json deps_root；都没有直接报错 ---
$presetFile = Join-Path $PSScriptRoot "presets.json"
$presetDeps = $null
$presetParseError = $null
if (Test-Path $presetFile) {
    try {
        $presetCfg = Get-Content -Path $presetFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($presetCfg.deps_root) { $presetDeps = [string]$presetCfg.deps_root }
    } catch { $presetParseError = $_.Exception.Message }
}
if (-not $DepsRoot) { $DepsRoot = $env:JY_DEPS_ROOT }
if (-not $DepsRoot) { $DepsRoot = $presetDeps }
if (-not $DepsRoot) {
    $reason = if ($presetParseError) { "presets.json 解析失败: $presetParseError" } else { "presets.json 的 deps_root 为空" }
    throw "未配置依赖根目录（$reason）。请用 -DepsRoot 显式指定，或设置 JY_DEPS_ROOT，或在 pipeline/presets.json 填写 deps_root。"
}
if ($presetDeps -and ($DepsRoot -ne $presetDeps)) {
    Warn "本次 DepsRoot=$DepsRoot 与 presets.json deps_root=$presetDeps 不一致，请同步（否则运行时仍按配置找工具）"
}
Ok "DepsRoot: $DepsRoot"
$summary += "DepsRoot: $DepsRoot"

# --- 依赖必须装进 <deps_root>\venv（3.12）：合格则复用，否则用基解释器创建，绝不写入系统 Python ---
$Py = Ensure-DepsVenv $basePy $DepsRoot
Ok "Python: 使用依赖目录 venv ($Py)"
$summary += "Python: venv ($Py)"

# --- torch channel 决策 ---
if ($TorchChannel -eq "auto") {
    if     (-not $gpuName)      { $TorchChannel = "cpu" }
    elseif ($gpuDriver -ge 528) { $TorchChannel = "cu126" }
    elseif ($gpuDriver -ge 460) { $TorchChannel = "cu118" }
    else                        { $TorchChannel = "cpu" }
}
Ok "Torch channel: $TorchChannel"
$summary += "Torch: $TorchChannel"

# --- Ollama 模型决策（翻译兜底，分级） ---
if ($OllamaModel -eq "auto") {
    if     ($gpuVramGB -ge 20 -or $ramGB -ge 64) { $OllamaModel = "qwen3:32b" }
    elseif ($gpuVramGB -ge 12 -or $ramGB -ge 32) { $OllamaModel = "qwen3:14b" }
    elseif ($gpuVramGB -ge 7  -or $ramGB -ge 24) { $OllamaModel = "qwen3:8b" }
    elseif ($ramGB -ge 12)                       { $OllamaModel = "qwen3:4b" }
    else                                         { $OllamaModel = "qwen3:1.7b" }
}
if (-not $SkipOllama -and $OllamaModel -ne "none") { Ok "Ollama model: $OllamaModel" }
$summary += "Ollama model: $(if ($SkipOllama) {'skipped'} else {$OllamaModel})"

# --- whisper 兜底模型决策（分级；pipeline 运行时从 _env_profile.json 读取） ---
$WhisperDevice = "cpu"; $WhisperCompute = "int8"
if ($WhisperModel -eq "auto") {
    if ($gpuName) {
        if     ($gpuVramGB -ge 12)  { $WhisperModel = "large-v3-turbo" }
        elseif ($gpuVramGB -ge 6)   { $WhisperModel = "medium" }
        elseif ($gpuVramGB -ge 3)   { $WhisperModel = "small" }
        elseif ($gpuVramGB -ge 1.5) { $WhisperModel = "base" }
        else                        { $WhisperModel = "tiny" }
    } else {
        if     ($ramGB -ge 16) { $WhisperModel = "small" }
        elseif ($ramGB -ge 8)  { $WhisperModel = "base" }
        else                   { $WhisperModel = "tiny" }
    }
}
if ($gpuName -and $TorchChannel -ne "cpu") { $WhisperDevice = "cuda"; $WhisperCompute = "float16" }
Ok "Whisper fallback: $WhisperModel ($WhisperDevice/$WhisperCompute)"
$summary += "Whisper: $WhisperModel ($WhisperDevice/$WhisperCompute)"

# --- 写机器画像 pipeline\_env_profile.json（pipeline.py 运行时消费；全组件注册表） ---
$profilePath = Join-Path $PSScriptRoot "_env_profile.json"
$profile = [ordered]@{
    generated_at   = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    deps_root      = $DepsRoot
    python         = "$pyVer"
    gpu            = @{ name = $gpuName; driver = $gpuDriver; vram_gb = $gpuVramGB }
    ram_gb         = $ramGB
    torch_channel  = $TorchChannel
    whisper        = @{ model = $WhisperModel; device = $WhisperDevice; compute_type = $WhisperCompute
                        options = @("tiny","base","small","medium","large-v3-turbo") }
    ollama_model   = $(if ($SkipOllama) { "none" } else { $OllamaModel })
    paraformer     = @{ quantize = $true   # int8；fp32(model.onnx) 需实测验证后才开放，本机不做
                        model_dir = Join-Path $DepsRoot "models\paraformer\iic_onnx"
                        vad_dir   = Join-Path $DepsRoot "models\paraformer\vad_onnx" }
    demucs         = @{ model = "htdemucs_ft"; fallback = "htdemucs"
                        options = @("htdemucs_ft","htdemucs","htdemucs_6s") }
    translate      = @{ glm_model = "glm-4-flash"; xfyun_model = "lite"
                        ollama_model = $(if ($SkipOllama) { "none" } else { $OllamaModel })
                        ollama_options = @("qwen3:1.7b","qwen3:4b","qwen3:8b","qwen3:14b","qwen3:32b") }
    tts            = @{ backend = "sami"; fallback = "edge"; speaker = "zh_male_huoli"
                        note = "云端服务，与硬件无关；speaker 见 scripts/universal_tts.py" }
    asr_chain      = @("jianying-cloud", "paraformer", "faster-whisper")
    translate_chain = @("glm-4-flash", "spark-lite", "ollama")
}
($profile | ConvertTo-Json -Depth 5) | Out-File -FilePath $profilePath -Encoding utf8
Ok "机器画像已写入: $profilePath"

if ($DetectOnly) {
    Write-Host ""
    Info "================ 探测摘要（-DetectOnly，未安装任何组件）================"
    $summary | ForEach-Object { Write-Host "  $_" }
    exit 0
}

# ============================================================
Step 2 $TOTAL "创建统一目录 + 用户级环境变量"
# ============================================================
$dirs = @{
    tools    = Join-Path $DepsRoot "tools\ffmpeg\bin"
    hfhub    = Join-Path $DepsRoot "models\huggingface\hub"
    torch    = Join-Path $DepsRoot "models\torch"
    para     = Join-Path $DepsRoot "models\paraformer\iic_onnx"
    vad      = Join-Path $DepsRoot "models\paraformer\vad_onnx"
    ollama   = Join-Path $DepsRoot "Ollama\models"
    pipcache = Join-Path $DepsRoot "pip_cache"
}
foreach ($d in $dirs.Values) { New-Item -ItemType Directory -Force -Path $d | Out-Null }
Ok "目录已创建: $DepsRoot\{tools\ffmpeg\bin, models\{huggingface\hub,torch,paraformer}, Ollama\models, pip_cache}"

# 系统长路径开关：模型/缓存路径很容易超过 260 字符（需管理员）。
# 非管理员运行时不报错、也不静默跳过：明确提示改由 install_deps_admin.ps1 处理。
$isAdmin = ([Security.Principal.WindowsPrincipal](
    [Security.Principal.WindowsIdentity]::GetCurrent())
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    try {
        $fsKey = "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem"
        $lp = (Get-ItemProperty -Path $fsKey -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled
        if ($lp -ne 1) {
            New-ItemProperty -Path $fsKey -Name LongPathsEnabled -Value 1 -PropertyType DWord -Force | Out-Null
            Ok "已开启系统长路径支持（LongPathsEnabled=1，重启后对已有进程生效）"
        } else {
            Ok "系统长路径支持已开启"
        }
    } catch {
        Warn "长路径开关设置失败：$($_.Exception.Message)"
    }
} else {
    Warn "当前非管理员：长路径 / VC++ Redistributable / 缺失 ffmpeg 由 install_deps_admin.ps1 处理（Console 会自动弹一次 UAC）"
}

# 用户级环境变量（已存在且相同则跳过）
$envMap = @{
    HF_HUB_CACHE  = $dirs.hfhub
    TORCH_HOME    = $dirs.torch
    OLLAMA_MODELS = $dirs.ollama
}
foreach ($k in $envMap.Keys) {
    $cur = [Environment]::GetEnvironmentVariable($k, "User")
    if ($cur -ne $envMap[$k]) {
        [Environment]::SetEnvironmentVariable($k, $envMap[$k], "User")
        Ok "设置用户环境变量 $k = $($envMap[$k])"
    } else { Ok "$k 已是目标值" }
    Set-Item "env:$k" $envMap[$k]   # 当前会话立即生效
}

# pip 全局缓存
& $Py @PyPre -m pip config set global.cache-dir $dirs.pipcache | Out-Null
Ok "pip cache-dir -> $($dirs.pipcache)"

# 引导模式：仅确保 Python 3.12 + venv 就绪，不安装任何依赖（Console supervisor 首次启动用）
if ($BootstrapOnly) {
    Ok "引导完成：Python 3.12 + venv 就绪（未安装依赖，请在 Console 环境页安装）"
    exit 0
}

# ============================================================
Step 3 $TOTAL "安装 torch / torchaudio（$TorchChannel）"
# ============================================================
$pipIdx = @()
if ($PipIndexUrl) { $pipIdx = @("-i", $PipIndexUrl) }

# pip >= 24：新版依赖解析与 --index-url 行为更稳；低于 24 先升级 pip/setuptools/wheel
$pipVer = ((& $Py @PyPre -m pip --version 2>&1) -join " ")
if ($pipVer -match 'pip\s+(\d+)\.') {
    if ([int]$Matches[1] -lt 24) {
        Info "当前 $pipVer 低于 24，先升级 pip / setuptools / wheel"
        & $Py @PyPre -m pip install --upgrade pip setuptools wheel @pipIdx | Out-Null
    } else {
        Ok "pip 版本满足要求：$pipVer"
    }
} else {
    Warn "无法识别 pip 版本：$pipVer"
}

# 版本校验：torch/torchaudio 已装且 CUDA 通道与本次选择一致 → 跳过联网重装
$torchProbe = @'
import sys
want = (sys.argv[1] if len(sys.argv) > 1 else "").strip().lower()
try:
    import torch, torchaudio  # noqa: F401
except Exception as exc:
    print("TORCH_MISS " + str(exc).splitlines()[0])
    raise SystemExit(0)
have = (torch.version.cuda or "").replace(".", "")
if want.startswith("cu"):
    ok = (have == want[2:])
elif want == "cpu":
    ok = (have == "")
else:
    ok = True
print("TORCH_OK" if ok else ("TORCH_MISS cuda=" + (have or "none") + " want=" + want))
'@
# torch 探测会 import torch；venv 里缺 numpy 时 PyTorch 会向 stderr 写
# "Failed to initialize NumPy" 警告，而本脚本是 Stop 模式，stderr 会被 2>&1
# 变成终止性错误（空 venv 首次安装必踩）。先确保 numpy 就位（与 requirements 同版本），
# 并在探测期间临时放宽错误策略，避免任何原生命令 stderr 噪声打断安装。
if ($UiOnly) {
    Warn "跳过 torch / torchaudio（-UiOnly：界面自动化不需要）"
    $summary += "torch: skipped (-UiOnly)"
} else {
& $Py @PyPre -m pip install "numpy==2.2.4" @pipIdx
if ($LASTEXITCODE -ne 0) { throw "numpy 预装失败" }
$savedEap = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
$torchState = (($torchProbe | & $Py @PyPre - $TorchChannel 2>&1) -join " ")
$ErrorActionPreference = $savedEap
if ($torchState -match "TORCH_OK") {
    Ok "torch / torchaudio 已满足 $TorchChannel，跳过 pip 重装"
} else {
    Info "torch 校验未通过：$torchState"
    if ($TorchChannel -eq "cpu") {
        & $Py @PyPre -m pip install --upgrade torch torchaudio @pipIdx
    } else {
        & $Py @PyPre -m pip install --upgrade torch torchaudio --index-url "https://download.pytorch.org/whl/$TorchChannel"
    }
    if ($LASTEXITCODE -ne 0) { throw "torch 安装失败" }
}
& $Py @PyPre -c "import torch; print('  torch', torch.__version__, '| cuda:', torch.cuda.is_available())"
}

# ============================================================
Step 4 $TOTAL "预装 funasr-onnx 并打元数据补丁（先于 requirements 解析）"
# ============================================================
if ($UiOnly) {
    Info "跳过 funasr-onnx 预装与元数据补丁（-UiOnly 不含 ASR 依赖）"
} else {
# funasr-onnx 0.4.x 的 wheel 元数据把 numpy 钉在 <=1.26.4，与 requirements 的
# numpy==2.2.4 在解析阶段直接死锁（ResolutionImpossible）。历史系统 Python 因
# 早已装好并打过补丁才没暴露；空 venv 必须先 --no-deps 装上它、补齐运行时依赖、
# 打补丁，否则下面的 pip install -r 永远走不到补丁步骤。
$FaVersion = "0.4.3"
& $Py @PyPre -m pip install --no-deps "funasr-onnx==$FaVersion" @pipIdx
if ($LASTEXITCODE -ne 0) { throw "funasr-onnx 预装失败" }
& $Py @PyPre -m pip install "numpy==2.2.4" librosa onnxruntime scipy kaldi-native-fbank PyYAML jieba sentencepiece @pipIdx
if ($LASTEXITCODE -ne 0) { throw "funasr-onnx 运行时依赖安装失败" }
Ok "funasr-onnx $FaVersion 及其运行时依赖就绪"

# 必须用 Python 以 utf-8 读写，禁止 PowerShell 重写 METADATA（BOM 会被破坏导致 pip show 崩溃）
$patchCode = @'
import importlib.metadata, pathlib, sys
dist = None
for d in importlib.metadata.distributions():
    # 分发名实际是 funasr_onnx（下划线），必须归一化后再比较，否则永远匹配不到
    name = (d.metadata.get("Name") or "").lower().replace("_", "-")
    if name == "funasr-onnx":
        dist = d; break
if dist is None:
    print("funasr-onnx 未安装，跳过补丁"); sys.exit(0)
meta = pathlib.Path(dist._path) / "METADATA"
text = meta.read_text(encoding="utf-8")
old_pins = ["Requires-Dist: numpy<=1.26.4", "Requires-Dist: numpy (<=1.26.4)"]
patched = False
for pin in old_pins:
    if pin in text:
        text = text.replace(pin, "Requires-Dist: numpy (>=2.0,<2.5)")
        patched = True
if patched:
    meta.write_text(text, encoding="utf-8")
    print(f"已打补丁: {meta}")
else:
    print("无需补丁（pin 已是新值或格式不同）: " + str(meta))
'@
$patchCode | & $Py @PyPre -
}

# ============================================================
Step 5 $TOTAL "安装 requirements.txt 全部 Python 包"
# ============================================================
$reqFile = Join-Path $PSScriptRoot "..\requirements.txt"
$reqLabel = "requirements.txt"
if ($UiOnly) {
    # 与 envinit 的 UI 安装共用同一份过滤清单，避免两处漂移
    $skipNames = @('demucs', 'faster-whisper', 'funasr-onnx', 'videocaptioner',
        'audio-separator', 'pyloudnorm', 'silero-vad', 'torch', 'torchaudio')
    $uiLines = @()
    foreach ($line in (Get-Content $reqFile -Encoding UTF8)) {
        $spec = ($line -split '#', 2)[0].Trim()
        if (-not $spec) { continue }
        $name = ($spec -split '[<>=!~\[]', 2)[0].Trim().ToLower()
        if ($skipNames -contains $name) { continue }
        $uiLines += $spec
    }
    if (-not $uiLines) { throw "requirements.txt 中未找到 UI 依赖" }
    $reqFile = Join-Path $env:TEMP 'trae_ui_requirements.txt'
    Set-Content -Path $reqFile -Value $uiLines -Encoding UTF8
    $reqLabel = "UI 依赖清单（已剔除 AI 大包 / torch）"
    Info "UI 模式：requirements 过滤后 $($uiLines.Count) 项"
}
# 版本校验：requirements.txt 里所有 `==` 定版均已装且版本一致 → 跳过 pip
$reqProbe = @'
import importlib.metadata as md, re, sys
def vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))
miss = []
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.split("#", 1)[0].strip()
    m = re.match(r"^([A-Za-z0-9_.\-]+)\s*(==|>=)\s*([A-Za-z0-9_.\-+]+)$", line)
    if not m:
        continue
    name, op, ver = m.group(1), m.group(2), m.group(3)
    try:
        have = md.version(name)
    except md.PackageNotFoundError:
        miss.append(name + " 缺失")
        continue
    if op == "==" and have != ver:
        miss.append(name + " " + have + "!=" + ver)
    elif op == ">=" and vt(have) < vt(ver):
        miss.append(name + " " + have + "<" + ver)
print("REQ_OK" if not miss else "REQ_MISS " + " | ".join(miss))
'@
$reqState = (($reqProbe | & $Py @PyPre - $reqFile 2>&1) -join " ")
if ($reqState -match "REQ_OK") {
    Ok "$reqLabel 全部版本已满足，跳过 pip install"
} else {
    Info "待补齐：$reqState"
    & $Py @PyPre -m pip install -r $reqFile @pipIdx
    if ($LASTEXITCODE -ne 0) { throw "$reqLabel 安装失败" }
    Ok "$reqLabel 安装完成"
}

# ============================================================
Step 6 $TOTAL "Playwright Chromium 浏览器（web_recorder 用）"
# ============================================================
if ($UiOnly -or $SkipPlaywrightBrowser) {
    Warn $(if ($UiOnly) { "跳过（-UiOnly：界面自动化不需要 web_recorder）" } else { "跳过（-SkipPlaywrightBrowser）" })
} else {
    & $Py @PyPre -m playwright install chromium
    if ($LASTEXITCODE -eq 0) { Ok "chromium 就绪" } else { Warn "chromium 安装失败，可稍后手动: python -m playwright install chromium" }
}

# ============================================================
Step 7 $TOTAL "FFmpeg（优先 $DepsRoot\tools\ffmpeg -> PATH/WinGet -> winget 安装）"
# ============================================================
$ffDir  = $dirs.tools
$ffExe  = Join-Path $ffDir "ffmpeg.exe"
$ffmpegReady = $false
if (Test-Path $ffExe) {
    Ok "已存在: $ffExe"
    $ffmpegReady = $true
} else {
    $cmd = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($cmd) {
        Ok "PATH 已有 ffmpeg: $($cmd.Source)（pipeline 可定位，未复制到 $DepsRoot）"
        $ffmpegReady = $true
    } else {
        Warn "未找到 ffmpeg，尝试 winget 安装 Gyan.FFmpeg ..."
        winget install Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
        $cmd = Get-Command ffmpeg -ErrorAction SilentlyContinue
        if ($cmd) { $ffmpegReady = $true; Ok "winget 安装完成: $($cmd.Source)" }
    }
}
if (-not $ffmpegReady) {
    Warn "winget 不可用，回退 BtbN 直链下载到 $ffDir"
    $zip = Join-Path $env:TEMP "ffmpeg-btbn.zip"
    Invoke-WebRequest -Uri "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip" -OutFile $zip
    $extractTo = Join-Path $env:TEMP "ffmpeg-btbn"
    if (Test-Path $extractTo) { Remove-Item $extractTo -Recurse -Force }
    tar -xf $zip -C $env:TEMP
    $inner = Get-ChildItem $env:TEMP -Directory -Filter "ffmpeg-master-latest-win64-gpl" | Select-Object -First 1
    Copy-Item (Join-Path $inner.FullName "bin\*") $ffDir -Force
    Remove-Item $zip, $inner.FullName -Recurse -Force -ErrorAction SilentlyContinue
    Ok "ffmpeg 已解压到 $ffDir"
    $ffmpegReady = $true
}
# PATH 追加（用户级，防重复）
if (Test-Path $ffExe) {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (($userPath -split ";") -notcontains $ffDir) {
        [Environment]::SetEnvironmentVariable("Path", "$userPath;$ffDir", "User")
        Ok "用户 PATH 追加: $ffDir"
    }
    $env:Path = "$env:Path;$ffDir"
}
$summary += "ffmpeg: $ffmpegReady"

# ============================================================
Step 8 $TOTAL "Ollama + 本地翻译兜底模型（$OllamaModel）"
# ============================================================
if ($UiOnly -or $SkipOllama -or $OllamaModel -eq "none") {
    Warn $(if ($UiOnly) { "跳过 Ollama（-UiOnly 不含翻译链路）" } else { "跳过 Ollama（翻译兜底链将缺少本地一层）" })
} else {
    $ollama = Get-Command ollama -ErrorAction SilentlyContinue
    if (-not $ollama) {
        Warn "未找到 ollama，尝试 winget 安装 ..."
        winget install Ollama.Ollama --accept-source-agreements --accept-package-agreements
        $ollama = Get-Command ollama -ErrorAction SilentlyContinue
        if (-not $ollama) {
            $defaultOllama = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
            if (Test-Path $defaultOllama) { $ollama = @{ Source = $defaultOllama } }
        }
    }
    if (-not $ollama) {
        Fail "Ollama 安装失败，请手动安装 https://ollama.com/download 后重跑本步骤"
    } else {
        Ok "ollama: $($ollama.Source)"
        # 确保 serve 已启动
        $running = $false
        try { Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/version" -TimeoutSec 3 | Out-Null; $running = $true } catch {}
        if (-not $running) {
            Start-Process -FilePath $ollama.Source -ArgumentList "serve" -WindowStyle Hidden
            Start-Sleep -Seconds 5
        }
        $hasModel = (& $ollama.Source list 2>$null | Select-String -SimpleMatch $OllamaModel) -ne $null
        if ($hasModel) { Ok "模型已存在: $OllamaModel" }
        else {
            Info "  拉取模型 $OllamaModel（可能数 GB，请耐心等待）..."
            & $ollama.Source pull $OllamaModel
            if ($LASTEXITCODE -eq 0) { Ok "模型就绪: $OllamaModel" } else { Fail "模型拉取失败: $OllamaModel" }
        }
        # 同步 presets.json 的 translate.ollama.model（Python utf-8 读写，保留 api_key 等其它字段）
        $vcCfg = Join-Path $PSScriptRoot "presets.json"
        if (Test-Path $vcCfg) {
            @'
import json, sys
cfg_path, model = sys.argv[1], sys.argv[2]
cfg = json.load(open(cfg_path, encoding="utf-8"))
tr = cfg.setdefault("translate", {})
old = tr.setdefault("ollama", {}).get("model")
tr["ollama"]["enabled"] = True
tr["ollama"]["model"] = model
json.dump(cfg, open(cfg_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print(f"  presets.json translate.ollama.model: {old} -> {model}")
'@ | & $Py @PyPre - $vcCfg $OllamaModel
        } else {
            Warn "presets.json 不存在（gitignore 文件），请参照 presets.example.json 创建并填 GLM API key，translate.ollama.model 设为 $OllamaModel"
        }
    }
}
$summary += "Ollama: $(if ($UiOnly -or $SkipOllama -or $OllamaModel -eq 'none') {'skipped'} else {$OllamaModel})"

# ============================================================
Step 9 $TOTAL "模型权重下载（Paraformer + demucs + whisper）"
# ============================================================
function Save-ModelFile($url, $dst, $minKB = 1) {
    if ((Test-Path $dst) -and ((Get-Item $dst).Length -gt ($minKB * 1KB))) { Ok "已存在: $(Split-Path $dst -Leaf)"; return $true }
    for ($i = 1; $i -le 3; $i++) {
        try {
            Invoke-WebRequest -Uri $url -OutFile $dst -UseBasicParsing
            if ((Get-Item $dst).Length -gt ($minKB * 1KB)) { Ok "下载完成: $(Split-Path $dst -Leaf)"; return $true }
        } catch { Warn "下载失败($i/3): $url -> $($_.Exception.Message)" }
    }
    Fail "下载失败: $url"; return $false
}

if ($UiOnly -or $SkipModels) {
    Warn $(if ($UiOnly) { "跳过模型权重（-UiOnly 不做字幕/人声分离）" } else { "跳过模型下载（-SkipModels）" })
} else {
    # --- Paraformer int8 + Fsmn VAD（ModelScope 国内 CDN）---
    $msBase = "https://modelscope.cn/models"
    $paraRepo = "$msBase/iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-onnx/resolve/master"
    $vadRepo  = "$msBase/iic/speech_fsmn_vad_zh-cn-16k-common-onnx/resolve/master"

    Info "  Paraformer int8 ASR -> $($dirs.para)"
    Save-ModelFile "$paraRepo/model_quant.onnx" (Join-Path $dirs.para "model_quant.onnx") 100000 | Out-Null
    Save-ModelFile "$paraRepo/am.mvn"           (Join-Path $dirs.para "am.mvn") 1 | Out-Null
    Save-ModelFile "$paraRepo/config.yaml"      (Join-Path $dirs.para "config.yaml") 1 | Out-Null
    # tokens：优先 tokens.txt，失败则下 tokens.json 并用 Python 转成 "token id" 每行
    $tokensTxt = Join-Path $dirs.para "tokens.txt"
    if (-not (Save-ModelFile "$paraRepo/tokens.txt" $tokensTxt 1)) {
        $tokensJson = Join-Path $dirs.para "tokens.json"
        if (Save-ModelFile "$paraRepo/tokens.json" $tokensJson 1) {
            @'
import json, sys
src, dst = sys.argv[1], sys.argv[2]
tokens = json.load(open(src, encoding="utf-8"))
with open(dst, "w", encoding="utf-8") as f:
    for i, t in enumerate(tokens):
        f.write(f"{t} {i}\n")
print(f"tokens.json -> tokens.txt ({len(tokens)} 行)")
'@ | & $Py @PyPre - $tokensJson $tokensTxt
        }
    }

    Info "  Fsmn VAD -> $($dirs.vad)"
    Save-ModelFile "$vadRepo/model_quant.onnx" (Join-Path $dirs.vad "model_quant.onnx") 100 | Out-Null
    Save-ModelFile "$vadRepo/am.mvn"           (Join-Path $dirs.vad "am.mvn") 1 | Out-Null
    Save-ModelFile "$vadRepo/config.yaml"      (Join-Path $dirs.vad "config.yaml") 1 | Out-Null

    # --- demucs 权重预下载（htdemucs_ft 主 + htdemucs 回退，存 TORCH_HOME）---
    Info "  demucs 权重预下载（htdemucs_ft + htdemucs）"
    & $Py @PyPre -c "from demucs.pretrained import get_model; get_model('htdemucs_ft'); get_model('htdemucs'); print('  demucs 权重就绪')"
    if ($LASTEXITCODE -ne 0) { Warn "demucs 预下载失败，首次运行时会自动重试" }

    # --- faster-whisper 分级模型预热（最终兜底，存 HF_HUB_CACHE；型号来自 Step 1 决策）---
    if ($SkipWhisperWarmup) {
        Warn "跳过 whisper 预热（-SkipWhisperWarmup）"
    } else {
        Info "  faster-whisper $WhisperModel 预热 ($WhisperDevice/$WhisperCompute)"
        & $Py @PyPre -c "from faster_whisper import WhisperModel; WhisperModel('$WhisperModel', device='$WhisperDevice', compute_type='$WhisperCompute'); print('  whisper $WhisperModel 就绪')"
        if ($LASTEXITCODE -ne 0) { Warn "whisper 预热失败，首次运行时会自动下载（GPU 加载失败时 pipeline 自动回退 CPU）" }
    }
}
$summary += "Models: $(if ($UiOnly -or $SkipModels) {'skipped'} else {"paraformer+vad / demucs / whisper $WhisperModel"})"

# ============================================================
Step 9b $TOTAL "测试依赖 requirements-dev.txt（默认跳过，-IncludeTest 才装）"
# ============================================================
# pytest 只用于跑 tests/，终端用户不需要；默认不碰，避免给运行环境塞开发包。
if ($IncludeTest) {
    $devReq = Join-Path $PSScriptRoot "..\requirements-dev.txt"
    if (-not (Test-Path $devReq)) { throw "缺少 requirements-dev.txt: $devReq" }
    Info "安装测试依赖: $devReq"
    & $Py @PyPre -m pip install -r $devReq @pipIdx
    if ($LASTEXITCODE -ne 0) { throw "测试依赖安装失败（requirements-dev.txt）" }
    $pytestVer = [string]((& $Py @PyPre -m pytest --version 2>&1) | Select-Object -Last 1)
    if ($LASTEXITCODE -ne 0 -or -not $pytestVer) { throw "pytest 不可用: $pytestVer" }
    Ok "pytest 可用: $pytestVer"
    $summary += "Test deps: requirements-dev.txt ($pytestVer)"
} else {
    Info "跳过测试依赖（需要跑 tests/ 时加 -IncludeTest）"
    $summary += "Test deps: skipped"
}

# ============================================================
Step 10 $TOTAL "验证汇总"
# ============================================================
$checkCode = @'
import importlib.util, shutil, os
ui_only = os.environ.get("UI_ONLY") == "1"
mods = ["torch", "demucs", "faster_whisper", "funasr_onnx", "videocaptioner",
        "audio_separator", "numpy", "PIL", "uiautomation", "playwright", "psutil",
        "requests", "cv2", "imageio", "websockets", "edge_tts", "pymediainfo", "pynput",
        "pyautogui", "plyer", "rapidocr_onnxruntime"]
if ui_only:
    # -UiOnly 只保证界面自动化链路，AI 大包/浏览器缺失属预期，不计入失败
    mods = [m for m in mods if m not in ("torch", "demucs", "faster_whisper", "funasr_onnx",
                                         "videocaptioner", "audio_separator", "playwright")]
bad = 0
for m in mods:
    ok = importlib.util.find_spec(m) is not None
    print(("  [OK] " if ok else "  [MISS] ") + m)
    bad += 0 if ok else 1
for exe in ["ffmpeg", "ffprobe"]:
    p = shutil.which(exe)
    print(("  [OK] " if p else "  [MISS] ") + exe + (f" -> {p}" if p else "（重开终端后生效）"))
    if not p: bad += 1
if ui_only:
    print("  [INFO] torch / demucs / funasr / whisper 已按 -UiOnly 跳过（需要 AI 链路时再跑全量安装）")
else:
    import torch
    print(f"  torch.cuda.is_available() = {torch.cuda.is_available()}")
    para = os.environ.get("PARA_HOME", "")
    for rel in [r"iic_onnx\model_quant.onnx", r"iic_onnx\tokens.txt", r"iic_onnx\am.mvn", r"iic_onnx\config.yaml",
                r"vad_onnx\model_quant.onnx", r"vad_onnx\am.mvn", r"vad_onnx\config.yaml"]:
        p = os.path.join(para, rel)
        print(("  [OK] " if os.path.exists(p) else "  [MISS] ") + p)
# --- 画像声明组件校验 ---
import json, glob, subprocess
prof_path = os.environ.get("PROFILE_PATH", "_env_profile.json")
try:
    prof = json.load(open(prof_path, encoding="utf-8-sig"))
except Exception:
    prof = {}
    print("  [WARN] _env_profile.json 缺失，跳过画像组件校验")
if prof and not ui_only:
    ckpts = glob.glob(os.path.join(torch.hub.get_dir(), "checkpoints", "*.th"))
    ok = len(ckpts) >= 1
    print(("  [OK] " if ok else "  [MISS] ") + f"demucs 权重缓存 ({len(ckpts)} 个文件, {torch.hub.get_dir()})")
    bad += 0 if ok else 1
    wm = (prof.get("whisper") or {}).get("model", "base")
    hf = os.environ.get("HF_HUB_CACHE", "")
    wdir = os.path.join(hf, f"models--Systran--faster-whisper-{wm}")
    ok = os.path.isdir(wdir)
    print(("  [OK] " if ok else "  [WARN] ") + f"whisper {wm} 缓存" + ("" if ok else "（未预热，首次兜底时自动下载）"))
    om = (prof.get("translate") or {}).get("ollama_model", "none")
    if om and om != "none":
        try:
            out = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=10).stdout
            ok = om in out
        except Exception:
            ok = False
        print(("  [OK] " if ok else "  [MISS] ") + f"ollama 模型 {om}")
        bad += 0 if ok else 1
# --- 运行库 / 媒体库 / numpy 一致性（只报告，不计入 bad）---
try:
    import ctypes
    ctypes.WinDLL("vcruntime140.dll")
    ctypes.WinDLL("vcruntime140_1.dll")
    print("  [OK] VC++ Redistributable x64（vcruntime140 / 140_1 可加载）")
except Exception as e:
    print("  [WARN] VC++ Redistributable x64 缺失或不可加载（onnxruntime/torch 可能起不来）: " + str(e))
try:
    import pymediainfo
    if pymediainfo.MediaInfo.can_parse():
        print("  [OK] MediaInfo DLL 可用")
    else:
        print("  [WARN] pymediainfo 可导入但找不到 MediaInfo DLL（vendor 脚本会自动回退 ffprobe）")
except Exception as e:
    print("  [WARN] pymediainfo 不可用（vendor 脚本回退 ffprobe）: " + str(e))
try:
    import numpy
    print("  [OK] numpy " + numpy.__version__ + " (global)")
except Exception as e:
    print("  [WARN] numpy 检查失败: " + str(e))
print(f"EXIT_BAD={bad}")
'@
$env:PARA_HOME = Join-Path $DepsRoot "models\paraformer"
$env:PROFILE_PATH = $profilePath
$env:UI_ONLY = if ($UiOnly) { '1' } else { '0' }
$checkOut = $checkCode | & $Py @PyPre -
$checkOut | ForEach-Object { Write-Host $_ }
$badCount = 0
if ($checkOut -match "EXIT_BAD=(\d+)") { $badCount = [int]$Matches[1] }

Write-Host ""
Info "================ 安装摘要 ================"
$summary | ForEach-Object { Write-Host "  $_" }
if ($badCount -gt 0) {
    Warn "有 $badCount 项缺失/未生效（ffmpeg 类可能重开终端后正常），请检查上方 [MISS] 行"
} else {
    Ok "全部依赖就绪"
}
Write-Host ""
Info "后续手工事项："
if ($UiOnly) {
    Write-Host "  1. UI 自动化链路已就绪；需要命令行字幕/人声分离/翻译时，再跑一次全量安装"
    Write-Host "  2. 剪映 5.9 需位于 skill 约定路径；导出 UI 自动化使用 5.9 版 JianyingPro.exe"
} else {
    Write-Host "  1. pipeline\presets.json 填入智谱 GLM-4-Flash API key（translate.providers，翻译主链路，免费）: https://open.bigmodel.cn/"
    Write-Host "  2. 确认 presets.json 的 translate.ollama.model 与本机已拉取模型一致（当前选择: $OllamaModel）"
    Write-Host "  3. 剪映 5.9 需位于 skill 约定路径；导出 UI 自动化使用 5.9 版 JianyingPro.exe"
}
Write-Host ""
Ok "Done!"
