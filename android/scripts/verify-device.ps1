[CmdletBinding()]
param([Parameter(Mandatory = $true)][string]$Apk, [string]$Serial)

$ErrorActionPreference = 'Stop'
$sdk = $env:ANDROID_HOME
if ([string]::IsNullOrWhiteSpace($sdk)) { $sdk = $env:ANDROID_SDK_ROOT }
if ([string]::IsNullOrWhiteSpace($sdk)) { $sdk = Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
$adb = Join-Path $sdk 'platform-tools\adb.exe'
if (!(Test-Path -LiteralPath $adb -PathType Leaf)) {
    $adbCommand = Get-Command 'adb.exe' -CommandType Application -ErrorAction SilentlyContinue
    if ($adbCommand) { $adb = $adbCommand[0].Source }
}

function Run-Native([string]$Command, [string[]]$ToolArgs, [string]$Step) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = @(& $Command @ToolArgs 2>&1)
        $code = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previous }
    $lines = @($output | ForEach-Object { [string]$_ })
    if ($code -ne 0 -or ($lines -join [Environment]::NewLine) -match '(?im)^(?:Error(?:\s+type|\s*:)|Failure\s*\[|Exception\b)') {
        throw "$Step 失败（退出码 $code）：$($lines -join ' ')"
    }
    return $lines
}

function Show-ManualInstall([string]$Path) {
    Write-Host '可用数据线把 APK 传到手机的「下载」文件夹，在手机的文件管理器中点开安装。'
    Write-Host '如果系统询问，按手机提示允许文件管理器安装此应用。'
    Write-Host "APK：$Path"
}

try {
    $file = Get-Item -LiteralPath $Apk
    if ($file.PSIsContainer) { throw '请指定一个 APK 文件。' }
    if (!(Test-Path -LiteralPath $adb -PathType Leaf)) {
        Show-ManualInstall $file.FullName
        throw "找不到 ADB：$adb"
    }
    $devices = @(Run-Native $adb @('devices','-l') '查找安卓设备' | ForEach-Object {
        if ($_ -match '^(\S+)\s+device(?:\s|$)' -and $Matches[1] -notmatch '^emulator-') { $Matches[1] }
    })
    if ($Serial) {
        if ($Serial -notin $devices) { throw '指定真机未连接，或尚未授权 USB 调试。' }
    } elseif ($devices.Count -eq 0) {
        Write-Host '没有检测到已授权的安卓真机，跳过自动安装。'
        Show-ManualInstall $file.FullName
        exit 0
    } elseif ($devices.Count -gt 1) {
        throw ('检测到多部真机，请用 -Serial 指定其中一部：' + ($devices -join ', '))
    } else { $Serial = $devices[0] }

    $buildTools = Join-Path $sdk 'build-tools'
    $aapt = Join-Path $buildTools '36.1.0\aapt.exe'
    if (!(Test-Path -LiteralPath $aapt -PathType Leaf)) {
        $aapt = Get-ChildItem -LiteralPath $buildTools -Directory -ErrorAction SilentlyContinue |
            Where-Object {
                $_.Name -match '^\d+(?:\.\d+){1,3}(?:-.+)?$' -and
                    (Test-Path -LiteralPath (Join-Path $_.FullName 'aapt.exe') -PathType Leaf)
            } |
            Sort-Object -Property @{ Expression = { [version](($_.Name -split '-', 2)[0]) }; Descending = $true },
                @{ Expression = { $_.Name -notmatch '-' }; Descending = $true } |
            Select-Object -First 1 |
            ForEach-Object { Join-Path $_.FullName 'aapt.exe' }
    }
    if (!$aapt) { throw "在 Android SDK 中找不到 aapt.exe：$buildTools" }
    $badging = (Run-Native $aapt @('dump','badging',$file.FullName) '读取 APK 包名') -join [Environment]::NewLine
    $package = [regex]::Match($badging, "(?m)^package: name='(cn\.shiying\.workshop(?:\.debug)?)'").Groups[1].Value
    if (!$package) { throw '这不是拾影工坊的 APK。' }
    $device = @('-s',$Serial)
    $install = @(Run-Native $adb ($device + @('install','-r',$file.FullName)) '安装 APK')
    if (!($install | Where-Object { $_ -match '^\s*Success\s*$' })) { throw 'ADB 没有确认安装成功。' }
    Write-Host '安装成功。'
    Run-Native $adb ($device + @('shell','am','start','-W','-n',"$package/cn.shiying.workshop.MainActivity")) '启动主界面' |
        ForEach-Object { Write-Host $_ }
    $pageSize = (Run-Native $adb ($device + @('shell','getconf','PAGE_SIZE')) '查询内存页大小') -join ', '
    $abi = (Run-Native $adb ($device + @('shell','getprop','ro.product.cpu.abilist')) '查询设备 ABI') -join ', '
    if ($pageSize -notmatch '^\s*[0-9]+\s*$' -or [string]::IsNullOrWhiteSpace($abi)) { throw '设备未返回有效的页大小或 ABI。' }
    Write-Host "设备内存页：$pageSize 字节"
    Write-Host "支持的 ABI：$abi"
    exit 0
} catch {
    Write-Host "真机检查失败：$($_.Exception.Message)"
    exit 1
}
