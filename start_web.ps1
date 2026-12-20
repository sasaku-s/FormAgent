<#
  FormAgent V2 工作台启动与运维脚本（PowerShell 5.1 兼容）

  说明：
    - 默认监听 http://127.0.0.1:8021/，绝对隔离旧版 FormAgent（8018）与 D:\FormAgentData。
    - 复用外置共享 Python 环境（-B + PYTHONDONTWRITEBYTECODE=1，不生成 __pycache__）。
    - 保留独立试用数据目录 D:\OcraWorkSpace\FormAgent-v2-preview\data，支持环境变量 FORMAGENT_DATA_DIR 覆盖。
    - 启停前严格校验进程归属（命令行含 formagent.web.app:app 与 --port 8021，且绝不包含 --port 8018），防止误停其他服务。

  用法示例：
    .\start_web.ps1                           # 启动（已运行则校验归属与数据目录后复用）并打开默认浏览器
    .\start_web.ps1 -Action start -NoBrowser  # 仅启动不打开浏览器
    .\start_web.ps1 -Action status            # 查看监听、归属与健康状态
    .\start_web.ps1 -Action restart -NoBrowser
    .\start_web.ps1 -Action start -ForceOffline # 临时强制纯离线运行（忽略已保存模型配置）
    .\start_web.ps1 -Action stop
#>
param(
    [ValidateSet('start', 'stop', 'restart', 'status')]
    [string]$Action = 'start',
    [switch]$NoBrowser,
    [switch]$ForceOffline
)

$ErrorActionPreference = 'Stop'

# ==================== 【块 1】路径与监听配置（以脚本所在目录为应用根） ====================
$RepoRoot   = Split-Path -Parent $MyInvocation.MyCommand.Path
$DefaultData = 'D:\OcraWorkSpace\FormAgent-v2-preview\data'
$DataDir    = if ($env:FORMAGENT_DATA_DIR) { $env:FORMAGENT_DATA_DIR } else { $DefaultData }
$LogBase    = Split-Path -Parent $DataDir
$LogDir     = if ($env:FORMAGENT_DATA_DIR) { Join-Path $DataDir 'logs' } else { Join-Path $LogBase 'logs' }
$PidFile    = Join-Path $LogDir 'v2_preview.pid'
$OutLog     = Join-Path $LogDir 'v2_stdout.log'
$ErrLog     = Join-Path $LogDir 'v2_stderr.log'
$PythonExe  = 'D:\OcraWorkSpace\venvs\ecommerceagent\Scripts\python.exe'
$HostIp     = '127.0.0.1'
$Port       = 8021
$Url        = "http://${HostIp}:${Port}/"
$StatusUrl  = "http://${HostIp}:${Port}/api/status"

# ==================== 【块 2】路径归一化、健康探测与进程归属校验 ====================
function Normalize-Dir([string]$p) {
    if (-not $p) { return '' }
    return [System.IO.Path]::GetFullPath($p).TrimEnd('\', '/').ToLowerInvariant()
}

function Get-V2Status {
    # 请求本机 8021 健康接口，返回 JSON 对象；失败则返回 $null
    try {
        $resp = Invoke-WebRequest -Uri $StatusUrl -UseBasicParsing -TimeoutSec 2
        if ($resp.StatusCode -eq 200) {
            return ($resp.Content | ConvertFrom-Json)
        }
    } catch {}
    return $null
}

function Get-ListeningPid {
    # 读取实际监听 8021 端口的 OwningProcess PID（兼容 venv 转发子进程）
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { return [int]$conn.OwningProcess }
    return $null
}

function Get-ProcessInfo([int]$targetPid) {
    if ($targetPid -le 0) { return $null }
    return Get-CimInstance Win32_Process -Filter "ProcessId=$targetPid" -ErrorAction SilentlyContinue
}

function Test-IsV2UvicornProcess([int]$targetPid) {
    # 严格核验目标进程为 FormAgent V2（8021），绝不误判 8018 或无关服务
    $info = Get-ProcessInfo $targetPid
    if (-not $info -or -not $info.CommandLine) { return $false }
    $cmd = $info.CommandLine
    $isFormAgent = ($cmd -like '*formagent.web.app:app*')
    $isPort8021  = ($cmd -match '--port\s+8021(\s|$)')
    $isPort8018  = ($cmd -match '--port\s+8018(\s|$)')
    return ($isFormAgent -and $isPort8021 -and (-not $isPort8018))
}

function Stop-ProcessTreeSafe([int]$targetPid) {
    # 仅在确认归属后结束进程树；屏蔽已退出父子进程的竞态 stderr
    $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    if ($proc) {
        & cmd.exe /c "taskkill /PID $targetPid /T /F >nul 2>nul"
    }
}

function Open-DefaultBrowser([string]$targetUrl) {
    # 通过 Windows Shell 默认 HTTP 关联打开浏览器，等价于用户双击网址/图标
    Start-Process -FilePath $targetUrl | Out-Null
}

# ==================== 【块 3】stop / start / status 核心动作 ====================
function Invoke-Stop {
    $pidsToStop = New-Object System.Collections.Generic.HashSet[int]

    # 先校验当前实际监听 8021 的进程归属，发现非 V2 进程立即中止防止误杀
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        $lp = [int]$c.OwningProcess
        if (-not (Test-IsV2UvicornProcess $lp)) {
            $info = Get-ProcessInfo $lp
            throw "端口 $Port 当前被非 FormAgent V2 进程占用（PID=$lp，命令行：$($info.CommandLine)），已拒绝停止。"
        }
        [void]$pidsToStop.Add($lp)
        # 同步收集对应的 venv 启动器父进程（同样须排除 8018）
        $childInfo = Get-ProcessInfo $lp
        if ($childInfo -and $childInfo.ParentProcessId -gt 0) {
            $par = Get-ProcessInfo ([int]$childInfo.ParentProcessId)
            if ($par -and $par.CommandLine -and (Test-IsV2UvicornProcess ([int]$par.ProcessId))) {
                [void]$pidsToStop.Add([int]$par.ProcessId)
            }
        }
    }

    # PID 文件仅在确实指向存活的 V2 进程时才纳入停止列表，避免误杀复用了旧 PID 的无关程序
    if (Test-Path $PidFile) {
        $rawPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
        if ($rawPid -match '^\d+$') {
            $pfPid = [int]$rawPid
            if (Test-IsV2UvicornProcess $pfPid) {
                [void]$pidsToStop.Add($pfPid)
            }
        }
    }

    foreach ($p in $pidsToStop) {
        Stop-ProcessTreeSafe -targetPid $p
    }
    if (Test-Path $PidFile) {
        Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
    }

    # 轮询等待 8021 端口彻底释放
    for ($i = 0; $i -lt 25; $i++) {
        if (-not (Get-ListeningPid)) { break }
        Start-Sleep -Milliseconds 200
    }
    $remain = Get-ListeningPid
    if ($remain) {
        throw "端口 $Port 仍被进程 PID=$remain 占用，未能彻底停止。"
    }
    Write-Host "FormAgent V2 服务已停止，端口 $Port 已释放。"
}

function Invoke-Start {
    # 基础前置检查：目录、共享 venv 与入口代码文件
    if (-not (Test-Path (Join-Path $RepoRoot 'formagent\web\app.py'))) {
        throw "未找到 FormAgent V2 入口文件：$RepoRoot\formagent\web\app.py"
    }
    if (-not (Test-Path $PythonExe)) {
        throw "未找到外置共享 Python 环境：$PythonExe"
    }
    New-Item -ItemType Directory -Force -Path $DataDir, $LogDir | Out-Null

    # 幂等复用检测：8021 已健康响应时，校验进程归属、数据目录与强制离线要求一致才允许复用
    $wantForceOffline = $ForceOffline.IsPresent -or ([bool]$env:FORMAGENT_FORCE_OFFLINE -and ($env:FORMAGENT_FORCE_OFFLINE.Trim() -match '^(1|true|yes|on)$'))
    $curStatus = Get-V2Status
    if ($null -ne $curStatus) {
        $listenPid = Get-ListeningPid
        if ($listenPid -and (-not (Test-IsV2UvicornProcess $listenPid))) {
            $info = Get-ProcessInfo $listenPid
            throw "端口 $Port 已响应但进程归属不是 FormAgent V2（PID=$listenPid，命令行：$($info.CommandLine)）。"
        }
        $expectedNorm = Normalize-Dir $DataDir
        $actualNorm   = Normalize-Dir $curStatus.data_dir
        if ($actualNorm -ne $expectedNorm) {
            throw "端口 $Port 已被其他数据目录实例占用（当前：$($curStatus.data_dir)，期望：$DataDir）。请先执行 .\start_web.ps1 -Action stop。"
        }
        # 若本次要求强制离线（显式 -ForceOffline 或外层环境已设 FORMAGENT_FORCE_OFFLINE），
        # 绝不静默复用仍在联网/非强制离线的旧实例，必须显式提示重启切换。
        if ($wantForceOffline -and ((-not $curStatus.llm_forced_offline) -or ($curStatus.mode -ne 'offline'))) {
            throw "检测到在线实例（PID=$listenPid，mode=$($curStatus.mode)，llm_forced_offline=$($curStatus.llm_forced_offline)）未处于强制离线模式，已拒绝复用；请执行 .\start_web.ps1 -Action restart -ForceOffline。"
        }
        if ($listenPid) {
            Set-Content -Path $PidFile -Value $listenPid -Encoding ASCII
        }
        Write-Host "FormAgent V2 已在运行并复用现有服务：$Url (PID=$listenPid, mode=$($curStatus.mode), data_dir=$($curStatus.data_dir))"
        if (-not $NoBrowser) {
            Open-DefaultBrowser $Url
        }
        return
    }

    # 端口被未通过健康检查的进程占用时直接报错，不强杀无关进程
    $busyPid = Get-ListeningPid
    if ($busyPid) {
        $busyInfo = Get-ProcessInfo $busyPid
        throw "端口 $Port 已被进程 PID=$busyPid 占用但健康检查失败（命令行：$($busyInfo.CommandLine)）。"
    }

    # 默认保持离线启动（load_settings 默认 llm_enabled=False），同时允许恢复用户明确保存的持久化配置；
    # 仅在显式传入 -ForceOffline 时设置 FORMAGENT_FORCE_OFFLINE=true，未传时保持外层环境原样，绝不悄悄解除已有强制离线设置。
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:FORMAGENT_DATA_DIR      = $DataDir
    $env:FORMAGENT_TIMEZONE      = 'Asia/Shanghai'
    if ($ForceOffline) {
        $env:FORMAGENT_FORCE_OFFLINE = 'true'
    }

    # 从脚本所在的新目录 $RepoRoot 启动 uvicorn，确保实际运行代码来自 AgentStudy\FormAgent-V2
    $proc = Start-Process -FilePath $PythonExe `
        -ArgumentList '-B','-m','uvicorn','formagent.web.app:app','--host',$HostIp,'--port',"$Port" `
        -WorkingDirectory $RepoRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $OutLog `
        -RedirectStandardError $ErrLog `
        -PassThru

    # 轮询健康检查并核验数据目录与监听归属
    $readyStatus = $null
    for ($i = 0; $i -lt 50; $i++) {
        if ($proc.HasExited) {
            throw "FormAgent V2 启动失败提前退出（ExitCode=$($proc.ExitCode)），请检查日志：$ErrLog"
        }
        $st = Get-V2Status
        if ($null -ne $st) {
            $readyStatus = $st
            break
        }
        Start-Sleep -Milliseconds 300
    }
    if ($null -eq $readyStatus) {
        throw "FormAgent V2 启动超时未响应 HTTP 200，请检查日志：$ErrLog"
    }
    if ((Normalize-Dir $readyStatus.data_dir) -ne (Normalize-Dir $DataDir)) {
        throw "启动后检测到 data_dir 不一致（实际：$($readyStatus.data_dir)，期望：$DataDir）。"
    }

    # 写入真实监听 8021 的 OwningProcess PID（兼容 venv 转发子进程）
    $realPid = Get-ListeningPid
    if (-not $realPid) { $realPid = $proc.Id }
    Set-Content -Path $PidFile -Value $realPid -Encoding ASCII

    Write-Host "FormAgent V2 工作台已启动：$Url"
    Write-Host "应用目录：$RepoRoot"
    Write-Host "监听地址：${HostIp}:${Port} | 真实 PID：$realPid"
    Write-Host "运行模式：$($readyStatus.mode) | 数据目录：$($readyStatus.data_dir)"

    if (-not $NoBrowser) {
        Open-DefaultBrowser $Url
    }
}

function Invoke-Status {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    $st = Get-V2Status
    if (-not $conns -and $null -eq $st) {
        Write-Host "FormAgent V2 未运行（端口 $Port 空闲）。"
        return
    }
    $listenStr = ($conns | ForEach-Object {
        $own = [int]$_.OwningProcess
        $tag = if (Test-IsV2UvicornProcess $own) { 'V2-verified' } else { 'UNVERIFIED' }
        "$($_.LocalAddress):$($_.LocalPort)/PID=$own($tag)"
    }) -join ', '
    $pidFileVal = if (Test-Path $PidFile) { (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim() } else { '无' }
    Write-Host "应用目录：$RepoRoot"
    Write-Host "监听状态：$listenStr | pidfile=$pidFileVal"
    if ($null -ne $st) {
        Write-Host "健康检查：HTTP 200 | mode=$($st.mode) | timezone=$($st.timezone) | data_dir=$($st.data_dir)"
    } else {
        Write-Host "健康检查：未响应 HTTP 200"
    }
}

# ==================== 【块 4】命令分发 ====================
switch ($Action) {
    'start'   { Invoke-Start }
    'stop'    { Invoke-Stop }
    'restart' { Invoke-Stop; Invoke-Start }
    'status'  { Invoke-Status }
}