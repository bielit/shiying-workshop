param([switch]$PrepareOnly, [switch]$ForceRepair)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Desktop = Split-Path -Parent $PSScriptRoot
$Project = Split-Path -Parent $Desktop
$Runtime = Join-Path $Desktop 'runtime'
$Venv = Join-Path $Runtime '.venv'
$Bin = Join-Path $Runtime 'bin'
$Portable = Join-Path $Runtime 'python'
$Cache = Join-Path $Desktop 'data\bootstrap-cache'
$Log = Join-Path $Desktop 'data\logs\bootstrap.log'
$Req = Join-Path $Desktop 'deps\requirements-win64.txt'
$Marker = Join-Path $Runtime 'prepared.json'
$Python = Join-Path $Venv 'Scripts\python.exe'
$PythonW = Join-Path $Venv 'Scripts\pythonw.exe'
$Ffmpeg = Join-Path $Bin 'ffmpeg.exe'
$Ffprobe = Join-Path $Bin 'ffprobe.exe'
$Form = $null
$Phase = '检查本机工具'
$Repair = $ForceRepair.IsPresent

function Log([string]$Text) {
    [IO.File]::AppendAllText($Log, ((Get-Date -Format s) + ' ' + $Text + [Environment]::NewLine))
}
function Invoke-Native([string]$Exe, [string[]]$ArgList, [switch]$LogOutput) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & $Exe @ArgList 2>&1
        $code = $LASTEXITCODE
        if ($LogOutput -and $code -ne 0 -and $out) {
            $tail = ($out | Select-Object -Last 8 | ForEach-Object { $_.ToString() }) -join ' | '
            Log ('命令返回 ' + $code + '：' + $tail)
        }
        return $code
    } finally {
        $ErrorActionPreference = $prev
    }
}
function Step([string]$Name) {
    $script:Phase = $Name
    Log $Name
    if ($PrepareOnly) { return }
    if (-not $script:Form) {
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        $script:Form = New-Object Windows.Forms.Form
        $script:Form.Text = '拾影工坊 · 准备本机工具'
        $script:Form.ClientSize = New-Object Drawing.Size(480, 154)
        $script:Form.StartPosition = 'CenterScreen'
        $script:Form.FormBorderStyle = 'FixedDialog'
        $script:Form.ControlBox = $false
        $script:Form.Font = New-Object Drawing.Font('Microsoft YaHei UI', 10)
        $script:Stage = New-Object Windows.Forms.Label
        $script:Stage.SetBounds(22, 22, 435, 68)
        $script:Form.Controls.Add($script:Stage)
        $script:Bar = New-Object Windows.Forms.ProgressBar
        $script:Bar.SetBounds(22, 95, 435, 17)
        $script:Bar.Style = 'Marquee'
        $script:Form.Controls.Add($script:Bar)
        $script:Form.Show()
    }
    $script:Stage.Text = '正在' + $Name + '……'
    $script:Form.Refresh()
    [Windows.Forms.Application]::DoEvents()
}
function Retry {
    if ($PrepareOnly) { return $false }
    Step $script:Phase
    $script:Stage.Text = $script:Phase + '未完成。请检查网络、代理或磁盘空间。'
    $script:Bar.Hide()
    $again = New-Object Windows.Forms.Button
    $again.Text = '重试'
    $again.DialogResult = 'Retry'
    $again.SetBounds(276, 100, 82, 32)
    $close = New-Object Windows.Forms.Button
    $close.Text = '关闭'
    $close.DialogResult = 'Cancel'
    $close.SetBounds(370, 100, 82, 32)
    $script:Form.Controls.Add($again)
    $script:Form.Controls.Add($close)
    $script:Form.AcceptButton = $again
    $script:Form.CancelButton = $close
    $script:Form.Hide()
    $answer = $script:Form.ShowDialog()
    $script:Form.Dispose()
    $script:Form = $null
    return $answer -eq [Windows.Forms.DialogResult]::Retry
}
function Python-Ready([string]$Path) {
    if (-not $Path -or -not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $answer = & $Path -c 'import sys,struct; print(int(sys.version_info[:2]==(3,12) and struct.calcsize(chr(80))==8))' 2>$null
        return $LASTEXITCODE -eq 0 -and $answer -eq '1'
    } finally { $ErrorActionPreference = $prev }
}
function Library-Ready {
    if (-not (Python-Ready $Python) -or -not (Test-Path -LiteralPath $PythonW -PathType Leaf)) { return $false }
    return (Invoke-Native $Python @('-c', 'from PySide6 import QtWidgets,QtNetwork; import yt_dlp,fastapi,uvicorn,qrcode,socks,httpx')) -eq 0
}
function Backup([string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        $resolved = [IO.Path]::GetFullPath($Path)
        if ($resolved -notin @($Venv, $Bin, $Portable)) { throw '备份路径无效' }
        $name = [IO.Path]::GetFileName($resolved) + '.backup-' + (Get-Date -Format 'yyyyMMdd-HHmmssfff') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 6)
        Rename-Item -LiteralPath $resolved -NewName $name
        Log ('已保留旧环境 ' + $name)
    }
}
function Get-Route([uri]$Uri) {
    foreach ($entry in ($env:NO_PROXY -split ',')) {
        $rule = $entry.Trim().TrimStart('.')
        if ($rule -and ($rule -eq '*' -or $Uri.Host -eq $rule -or $Uri.Host.EndsWith('.' + $rule))) { return $null }
    }
    $address = if ($Uri.Scheme -eq 'https') { $env:HTTPS_PROXY } else { $env:HTTP_PROXY }
    if (-not $address) { $address = $env:ALL_PROXY }
    if ($address) {
        if ($address -notmatch '://') { $address = 'http://' + $address }
        return [uri]$address
    }
    $proxy = [Net.WebRequest]::GetSystemWebProxy()
    $route = $proxy.GetProxy($Uri)
    if ($route -and $route.AbsoluteUri -ne $Uri.AbsoluteUri) { return $route }
    return $null
}
function Download([uri]$Url, [string]$Target) {
    $route = Get-Route $Url
    $oldHttps = $env:HTTPS_PROXY
    $oldAll = $env:ALL_PROXY
    try {
        $env:HTTPS_PROXY = if ($route) { $route.AbsoluteUri.TrimEnd('/') } else { $null }
        $env:ALL_PROXY = $null
        $code = Invoke-Native 'curl.exe' @('--silent', '--show-error', '--ssl-no-revoke', '--fail', '--location', '--max-redirs', '8', '--connect-timeout', '20', '--speed-limit', '20480', '--speed-time', '30', '--max-time', '300', '--output', $Target, $Url.AbsoluteUri) -LogOutput
        if ($code -ne 0) { throw '下载失败' }
    } finally {
        $env:HTTPS_PROXY = $oldHttps
        $env:ALL_PROXY = $oldAll
    }
}
function Archive([string]$Url) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $name = [guid]::NewGuid().ToString('N')
    $zip = Join-Path $Cache ($name + '.part')
    $unpacked = Join-Path $Cache ($name + '.unpacked')
    Download $Url $zip
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $unpacked)
    return $unpacked
}
function Find-Base {
    $paths = @('C:\Python312\python.exe') + @(Get-Command python.exe, python3.12.exe -All -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notlike '*\WindowsApps\*' } | ForEach-Object Source)
    foreach ($path in $paths) { if (Python-Ready $path) { return $path } }
    $exe = Join-Path $Portable 'tools\python.exe'
    if (Python-Ready $exe) { return $exe }
    Step '下载官方运行环境'
    $source = Archive 'https://api.nuget.org/v3-flatcontainer/python/3.12.10/python.3.12.10.nupkg'
    if (-not (Python-Ready (Join-Path $source 'tools\python.exe'))) { throw '官方运行环境校验失败' }
    Backup $Portable
    Move-Item -LiteralPath $source -Destination $Portable
    return $exe
}
function Media-Ready([string]$Encoder, [string]$Probe) {
    if (-not (Test-Path -LiteralPath $Encoder -PathType Leaf) -or -not (Test-Path -LiteralPath $Probe -PathType Leaf)) { return $false }
    if ((Invoke-Native $Encoder @('-version')) -ne 0) { return $false }
    if ((Invoke-Native $Probe @('-version')) -ne 0) { return $false }
    if ((Invoke-Native $Encoder @('-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=64x64:d=0.2', '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo', '-t', '0.2', '-c:v', 'libx264', '-c:a', 'aac', '-f', 'null', 'NUL')) -ne 0) { return $false }
    return (Invoke-Native $Encoder @('-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'anullsrc=r=44100:cl=stereo', '-t', '0.2', '-c:a', 'libmp3lame', '-f', 'null', 'NUL')) -eq 0
}
function Signature {
    $items = foreach ($path in @((Join-Path $Venv 'pyvenv.cfg'), $Python, $PythonW, $Ffmpeg, $Ffprobe, $Req)) {
        $file = Get-Item -LiteralPath $path -ErrorAction SilentlyContinue
        if (-not $file) { return '' }
        '{0}:{1}' -f $file.Length, $file.LastWriteTimeUtc.Ticks
    }
    return $items -join '|'
}
function Prepare {
    $record = $null
    if (-not $script:Repair -and (Test-Path -LiteralPath $Marker)) {
        try {
            $record = Get-Content -LiteralPath $Marker -Raw | ConvertFrom-Json
            if ((Signature) -eq $record.signature -and (Library-Ready)) {
                Log '隔离环境已就绪，跳过联网准备'
                return
            }
        } catch { Log '重新检查隔离环境' }
    }
    Step '检查隔离环境'
    if ($script:Repair) {
        Backup $Venv
        Backup $Bin
        $script:Repair = $false
    }
    if (-not (Python-Ready $Python) -or -not (Test-Path -LiteralPath $PythonW)) {
        $base = Find-Base
        Step '建立独立运行环境'
        Backup $Venv
        if ((Invoke-Native $base @('-m', 'venv', $Venv) -LogOutput) -ne 0) { throw '隔离环境建立失败' }
        $record = $null
    }
    $reqHash = (Get-FileHash -LiteralPath $Req -Algorithm SHA256).Hash
    if (-not (Library-Ready) -or -not $record -or $record.requirements -ne $reqHash) {
        Step '准备窗口和网络组件'
        $old = $env:HTTPS_PROXY
        try {
            $p = Get-Route ([uri]'https://pypi.org/simple/')
            if ($p) { $env:HTTPS_PROXY = $p.AbsoluteUri.TrimEnd('/') }
            if ((Invoke-Native $Python @('-m', 'pip', '--disable-pip-version-check', 'install', '--no-input', '--retries', '2', '--timeout', '30', '--cache-dir', (Join-Path $Cache 'pip'), '-r', $Req) -LogOutput) -ne 0 -or -not (Library-Ready)) { throw '窗口组件准备失败' }
            if ((Invoke-Native $Python @('-m', 'pip', 'check') -LogOutput) -ne 0) { throw '组件版本不兼容' }
        } finally { $env:HTTPS_PROXY = $old }
    }
    if (-not (Media-Ready $Ffmpeg $Ffprobe)) {
        Step '准备媒体转换工具'
        $ready = $null
        $urls = New-Object System.Collections.Generic.List[string]
        $urls.Add('https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip')
        $urls.Add('https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip')
        try {
            $rel = Invoke-RestMethod -Uri 'https://api.github.com/repos/GyanD/codexffmpeg/releases/latest' -Headers @{ 'User-Agent' = 'ShiyingWorkshop/1.0' } -TimeoutSec 15 -ErrorAction Stop
            $asset = $rel.assets | Where-Object { $_.name -like '*essentials_build.zip' } | Select-Object -First 1
            if ($asset -and $asset.browser_download_url) { $urls.Add([string]$asset.browser_download_url) }
        } catch {}
        foreach ($url in $urls) {
            try {
                Log ('尝试获取媒体工具：' + $url)
                $source = Archive $url
                $encoder = Get-ChildItem -LiteralPath $source -Filter ffmpeg.exe -File -Recurse | Select-Object -First 1
                $probe = Get-ChildItem -LiteralPath $source -Filter ffprobe.exe -File -Recurse | Select-Object -First 1
                if ($encoder -and $probe -and (Media-Ready $encoder.FullName $probe.FullName)) {
                    $stage = Join-Path $Cache ([guid]::NewGuid().ToString('N') + '.bin')
                    [IO.Directory]::CreateDirectory($stage) | Out-Null
                    Copy-Item -LiteralPath @($encoder.FullName, $probe.FullName) -Destination $stage
                    $ready = $stage
                    break
                }
            } catch { Log ('该下载来源不可用：' + $_.Exception.Message) }
        }
        if (-not $ready) { throw '媒体转换工具准备失败' }
        Backup $Bin
        Move-Item -LiteralPath $ready -Destination $Bin
    }
    $record = @{signature=(Signature); requirements=$reqHash}
    [IO.File]::WriteAllText($Marker, ($record | ConvertTo-Json -Compress))
    Log '本机工具已准备好'
}
$mutex = $null
$owned = $false
try {
    foreach ($dir in @($Runtime, $Cache, (Split-Path -Parent $Log))) { [IO.Directory]::CreateDirectory($dir) | Out-Null }
    $sha = [Security.Cryptography.SHA256]::Create()
    $key = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Desktop.ToLowerInvariant())))
    $sha.Dispose()
    $mutex = New-Object Threading.Mutex($false, ('Local\ShiyingBootstrap-' + $key))
    try { $owned = $mutex.WaitOne([TimeSpan]::FromSeconds(30)) }
    catch [Threading.AbandonedMutexException] { $owned = $true }
    if (-not $owned) { throw '已有准备程序正在工作' }
    do {
        try {
            Prepare
            if ($Form) { $Form.Dispose(); $Form = $null }
            if (-not $PrepareOnly) {
                Start-Process -FilePath $PythonW -ArgumentList '-E','-s','-B','-m','desktop.app.main' -WorkingDirectory $Project -WindowStyle Hidden
            }
            exit 0
        } catch {
            Log ('准备失败：' + $Phase + '，错误类型 ' + $_.Exception.GetType().Name)
            if (-not (Retry)) { exit 1 }
        }
    } while ($true)
} catch {
    if (Test-Path -LiteralPath (Split-Path -Parent $Log)) { Log '无法获取准备程序的运行权限' }
    if (-not $PrepareOnly) {
        Add-Type -AssemblyName System.Windows.Forms
        [Windows.Forms.MessageBox]::Show('无法准备本机工具。请确认项目可以写入，或稍后重新双击打开。', '拾影工坊') | Out-Null
    }
    exit 1
} finally {
    if ($owned) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
