[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Apk,
    [ValidateSet('arm64','universal')][string]$Abi = 'arm64'
)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$sdk = $env:ANDROID_HOME
if ([string]::IsNullOrWhiteSpace($sdk)) { $sdk = $env:ANDROID_SDK_ROOT }
if ([string]::IsNullOrWhiteSpace($sdk)) { $sdk = Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
$tools = Join-Path $sdk 'build-tools\36.1.0'
$env:JAVA_HOME = 'C:\Program Files\Java\jdk-17.0.17'
$env:ANDROID_HOME = $sdk
$env:ANDROID_SDK_ROOT = $sdk
$runId = (Get-Date -Format 'yyyyMMdd-HHmmss-fff') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
$evidence = Join-Path $project ".local\evidence\$runId"
$reportPath = Join-Path $evidence 'verify-apk.json'
$checks = New-Object 'System.Collections.Generic.List[object]'
$report = [ordered]@{
    runId = $runId; apk = $Apk; sizeBytes = $null; sha256 = $null
    packageName = $null; minSdk = $null; targetSdk = $null; abiMode = $Abi; abis = @(); passed = $false
    checks = $checks; tools = [ordered]@{}
}

function Add-Check([string]$Name, [bool]$Passed, [string]$Detail = '') {
    $checks.Add([pscustomobject]@{ name = $Name; passed = $Passed; detail = $Detail })
}

function Invoke-ApkTool([string]$Name, [string]$Command, [string[]]$ToolArgs) {
    $result = [ordered]@{ path = $Command; exitCode = $null; stdout = ''; stderr = '' }
    if (!(Test-Path -LiteralPath $Command -PathType Leaf)) {
        $result.stderr = '找不到工具。'
    } else {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $records = @(& $Command @ToolArgs 2>&1)
            $result.exitCode = $LASTEXITCODE
            $result.stdout = ($records | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] }) -join [Environment]::NewLine
            $result.stderr = ($records | Where-Object { $_ -is [Management.Automation.ErrorRecord] }) -join [Environment]::NewLine
        } catch {
            $result.stderr = $_.Exception.Message
        } finally { $ErrorActionPreference = $previous }
    }
    $report.tools[$Name] = $result
    $detail = if ($null -eq $result.exitCode) { $result.stderr } else { "退出码 $($result.exitCode)" }
    Add-Check $Name ($null -ne $result.exitCode -and $result.exitCode -eq 0) $detail
    return $result.stdout
}

try {
    $file = Get-Item -LiteralPath $Apk -ErrorAction SilentlyContinue
    $exists = $null -ne $file -and !$file.PSIsContainer
    Add-Check 'APK 文件存在' $exists
    if ($exists) {
        $Apk = $file.FullName
        $report.apk = $Apk
        $report.sizeBytes = $file.Length
        $report.sha256 = (Get-FileHash -LiteralPath $Apk -Algorithm SHA256).Hash.ToLowerInvariant()
        $null = Invoke-ApkTool '签名验证' (Join-Path $tools 'apksigner.bat') @('verify','--verbose','--print-certs',$Apk)
        $badging = Invoke-ApkTool '读取 APK 信息' (Join-Path $tools 'aapt.exe') @('dump','badging',$Apk)
        $null = Invoke-ApkTool 'ZIP 对齐检查' (Join-Path $tools 'zipalign.exe') @('-c','-P','16','-v','4',$Apk)

        $analyzer = Join-Path $sdk 'cmdline-tools\latest\bin\apkanalyzer.bat'
        if (!(Test-Path -LiteralPath $analyzer -PathType Leaf)) {
            $found = Get-ChildItem -LiteralPath (Join-Path $sdk 'cmdline-tools') -Directory -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTimeUtc -Descending | ForEach-Object {
                    $candidate = Join-Path $_.FullName 'bin\apkanalyzer.bat'
                    if (Test-Path -LiteralPath $candidate -PathType Leaf) { $candidate }
                } | Select-Object -First 1
            if ($found) { $analyzer = $found }
        }
        $manifestText = Invoke-ApkTool '读取合并清单' $analyzer @('manifest','print',$Apk)
        $abis = @('arm64-v8a')
        if ($Abi -eq 'universal') { $abis += @('armeabi-v7a','x86_64','x86') }
        $report.packageName = [regex]::Match($badging, "(?m)^package: name='([^']+)'").Groups[1].Value
        $report.minSdk = [regex]::Match($badging, "(?m)^sdkVersion:'([0-9]+)'").Groups[1].Value
        $report.targetSdk = [regex]::Match($badging, "(?m)^targetSdkVersion:'([0-9]+)'").Groups[1].Value
        $abiLine = [regex]::Match($badging, '(?m)^native-code:[^\r\n]*').Value
        $report.abis = @([regex]::Matches($abiLine, "'([^']+)'") | ForEach-Object { $_.Groups[1].Value })
        Add-Check '应用包名' ($report.packageName -in @('cn.shiying.workshop','cn.shiying.workshop.debug')) $report.packageName
        Add-Check '最低 Android API 29' ($report.minSdk -eq '29') $report.minSdk
        Add-Check '目标 Android API 36' ($report.targetSdk -eq '36') $report.targetSdk
        $exactAbis = $report.abis.Count -eq $abis.Count -and @(Compare-Object $abis $report.abis).Count -eq 0
        Add-Check "ABI 范围（$Abi）" $exactAbis ($report.abis -join ', ')

        try {
            [xml]$manifest = $manifestText
            $ns = New-Object System.Xml.XmlNamespaceManager($manifest.NameTable)
            $ns.AddNamespace('a','http://schemas.android.com/apk/res/android')
            $native = $manifest.SelectSingleNode('/manifest/application/@a:extractNativeLibs', $ns)
            Add-Check '安装时提取原生库' ($null -ne $native -and $native.Value -eq 'true')
            $share = $manifest.SelectSingleNode("/manifest/application/activity/intent-filter[action[@a:name='android.intent.action.SEND'] and category[@a:name='android.intent.category.DEFAULT'] and data[@a:mimeType='text/plain']]", $ns)
            Add-Check 'ACTION_SEND 文本分享入口' ($null -ne $share)
            $service = @($manifest.SelectNodes('/manifest/application/service/@a:name', $ns) |
                Where-Object { $_.Value -match '(^|\.)MediaTaskService$' })
            Add-Check 'MediaTaskService 已注册' ($service.Count -eq 1)
        } catch { Add-Check '解析合并清单' $false $_.Exception.Message }

        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [IO.Compression.ZipFile]::OpenRead($Apk)
        try {
            $zipAbis = @($zip.Entries | ForEach-Object {
                if ($_.FullName -match '^lib/([^/]+)/[^/]+') { $Matches[1] }
            } | Sort-Object -Unique)
            $exactZipAbis = $zipAbis.Count -eq $abis.Count -and @(Compare-Object $abis $zipAbis).Count -eq 0
            Add-Check 'ZIP 原生库 ABI 范围' $exactZipAbis ($zipAbis -join ', ')
            $entries = @(
                foreach ($abiName in $abis) {
                    foreach ($lib in @('libpython.so','libffmpeg.so','libffprobe.so','libpython.zip.so','libffmpeg.zip.so')) {
                        "lib/$abiName/$lib"
                    }
                }
                'assets/shiying_shared/contracts/presets.v1.json'
                'assets/shiying_shared/engine/worker.py'
                'assets/shiying_shared/wheels/yt_dlp.whl'
            )
            foreach ($name in $entries) {
                $entry = $zip.GetEntry($name)
                Add-Check $name ($null -ne $entry -and $entry.Length -gt 0)
            }
        } finally { $zip.Dispose() }
    }
} catch {
    Add-Check '验包执行' $false $_.Exception.Message
} finally {
    $failed = @($checks | Where-Object { !$_.passed })
    $report.passed = $failed.Count -eq 0
    New-Item -ItemType Directory -Path $evidence -Force | Out-Null
    $report | ConvertTo-Json -Depth 8 | Out-File -LiteralPath $reportPath -Encoding UTF8
    if ($report.sha256) {
        Write-Host "文件大小：$($report.sizeBytes) 字节"
        Write-Host "SHA-256：$($report.sha256)"
    }
    foreach ($item in $failed) { Write-Host "未通过：$($item.name) $($item.detail)" }
    Write-Host "验包：$($checks.Count - $failed.Count)/$($checks.Count) 项通过"
    Write-Host "报告：$reportPath"
}
if (!$report.passed) { exit 1 }
exit 0
