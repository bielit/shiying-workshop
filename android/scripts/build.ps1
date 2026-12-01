[CmdletBinding()]
param(
    [ValidateSet('Debug','Release')][string]$Variant = 'Debug',
    [ValidateSet('arm64','universal')][string]$Abi = 'arm64',
    [switch]$Offline,
    [switch]$RerunTasks
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Invoke-NativeTool([string]$File, [string[]]$ArgsList) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $File @ArgsList 2>&1 | Out-Host
        return $LASTEXITCODE
    } finally { $ErrorActionPreference = $prev }
}
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$workspace = (Resolve-Path -LiteralPath (Join-Path $project '..')).Path
$local = Join-Path $project '.local'
$vendor = Join-Path $local 'vendor'
$keys = Join-Path $local 'keys'
$env:JAVA_HOME = 'C:\Program Files\Java\jdk-17.0.17'
$sdk = $env:ANDROID_HOME
if ([string]::IsNullOrWhiteSpace($sdk)) { $sdk = $env:ANDROID_SDK_ROOT }
if ([string]::IsNullOrWhiteSpace($sdk)) { $sdk = Join-Path $env:LOCALAPPDATA 'Android\Sdk' }
$env:ANDROID_HOME = $sdk
$env:ANDROID_SDK_ROOT = $env:ANDROID_HOME
$env:GRADLE_USER_HOME = Join-Path $local 'gradle-home'
$env:ANDROID_USER_HOME = Join-Path $local 'android-home'
$env:PATH = (Join-Path $env:JAVA_HOME 'bin') + ';' + $env:PATH
foreach ($path in @((Join-Path $env:JAVA_HOME 'bin\java.exe'),
    (Join-Path $env:ANDROID_HOME 'platforms\android-36\android.jar'),
    (Join-Path $env:ANDROID_HOME 'build-tools\36.1.0\aapt.exe'))) {
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "缺少本机工具：$path" }
}
foreach ($path in @($local, $vendor, $keys, $env:GRADLE_USER_HOME, $env:ANDROID_USER_HOME)) {
    New-Item -ItemType Directory -Path $path -Force | Out-Null
}
[IO.File]::WriteAllText((Join-Path $project 'local.properties'),
    ('sdk.dir=' + $env:ANDROID_HOME.Replace('\','/') + [Environment]::NewLine))

function Find-BuildProxy {
    foreach ($item in @($env:HTTPS_PROXY, $env:HTTP_PROXY, $env:ALL_PROXY)) {
        if ([string]::IsNullOrWhiteSpace($item)) { continue }
        $uri = $null
        $value = if ($item -match '://') { $item } else { 'http://' + $item }
        if ([Uri]::TryCreate($value, [UriKind]::Absolute, [ref]$uri) -and $uri.Host -and
                $uri.Port -gt 0 -and $uri.Scheme -match '^(?:https?|socks5h?)$') { return $uri }
    }
    try {
        $source = [Uri]'https://services.gradle.org/distributions/gradle-8.11.1-bin.zip'
        $result = [Net.WebRequest]::GetSystemWebProxy().GetProxy($source)
        if ($result -and $result -ne $source -and $result.Port -gt 0) { return $result }
    } catch { Write-Verbose '系统代理暂时无法读取。' }
    return $null
}

$trustArgs = @('-Djavax.net.ssl.trustStoreType=Windows-ROOT')
$proxyArgs = @()
if (!$Offline) {
    $proxyUrl = Find-BuildProxy
    if ($null -ne $proxyUrl) {
        $env:HTTPS_PROXY = $proxyUrl.AbsoluteUri.TrimEnd('/')
        $env:HTTP_PROXY = $env:HTTPS_PROXY
        $env:PIP_PROXY = $env:HTTPS_PROXY
        $proxyHost = $proxyUrl.DnsSafeHost
        if ($proxyHost -match '[\s"]') { throw '系统代理地址格式无效。' }
        $proxyPort = $proxyUrl.Port
        if ($proxyUrl.Scheme -match '^socks') {
            $proxyArgs = @("-DsocksProxyHost=$proxyHost", "-DsocksProxyPort=$proxyPort")
        } else {
            $proxyArgs = @("-Dhttp.proxyHost=$proxyHost", "-Dhttp.proxyPort=$proxyPort",
                "-Dhttps.proxyHost=$proxyHost", "-Dhttps.proxyPort=$proxyPort")
        }
        Write-Host '依赖下载会使用检测到的代理。'
    }
}
$env:GRADLE_OPTS = (@($env:GRADLE_OPTS) + $trustArgs + $proxyArgs | Where-Object { $_ }) -join ' '

$wrapperFiles = @('gradlew', 'gradlew.bat', 'gradle/wrapper/gradle-wrapper.jar')
$wrapperSha = '2db75c40782f5e8ba1fc278a5574bab070adccb2d21ca5a6e5ed840888448046'
foreach ($name in $wrapperFiles) {
    $path = Join-Path $project $name
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) {
        if ($Offline) { throw "离线模式缺少 $name，请先联网准备。" }
        $temporary = Join-Path $vendor ([IO.Path]::GetFileName($name) + '.download')
        $code = Invoke-NativeTool 'curl.exe' @('--ssl-no-revoke', '--fail', '--silent', '--show-error', '--location', '--connect-timeout', '20', '--retry', '2', '--output', $temporary, "https://raw.githubusercontent.com/gradle/gradle/v8.11.1/$name")
        if ($code -ne 0) { throw "下载 Gradle Wrapper 文件失败：$name" }
        if ($name.EndsWith('.jar') -and (Get-FileHash -LiteralPath $temporary -Algorithm SHA256).Hash -ne $wrapperSha) {
            throw 'Gradle Wrapper JAR 的 SHA-256 与固定版本不一致。'
        }
        Copy-Item -LiteralPath $temporary -Destination $path
    }
    if ($name.EndsWith('.jar') -and (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $wrapperSha) {
        throw '本地 Gradle Wrapper JAR 校验失败，请检查来源。'
    }
}

$wheel = Join-Path $vendor 'yt_dlp.whl'
if (!(Test-Path -LiteralPath $wheel -PathType Leaf)) {
    $available = @(Get-ChildItem -LiteralPath $vendor -Filter 'yt_dlp-*-py3-none-any.whl' -File |
        Sort-Object LastWriteTimeUtc -Descending)
    if (!$available.Count) {
        if ($Offline) { throw '离线模式缺少 yt_dlp.whl，请先联网准备。' }
        $python = Join-Path $workspace 'desktop\runtime\.venv\Scripts\python.exe'
        if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw "找不到电脑端 Python：$python" }
        $code = Invoke-NativeTool $python @('-m', 'pip', '--disable-pip-version-check', 'download', '--only-binary=:all:', '--no-deps', '--dest', $vendor, 'yt-dlp')
        if ($code -ne 0) { throw '取得内置解析器失败，请检查(PyPI)连接。' }
        $available = @(Get-ChildItem -LiteralPath $vendor -Filter 'yt_dlp-*-py3-none-any.whl' -File |
            Sort-Object LastWriteTimeUtc -Descending)
    }
    if (!$available.Count) { throw '没有找到纯 Python 版的解析器安装包。' }
    Copy-Item -LiteralPath $available[0].FullName -Destination $wheel
}

function New-SigningPassword {
    $bytes = New-Object byte[] 30
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return [Convert]::ToBase64String($bytes)
}

if ($Variant -eq 'Release') {
    $store = Join-Path $keys 'shiying-release.jks'
    $props = Join-Path $keys 'release-signing.properties'
    $external = $env:SHIYING_STORE_FILE -and $env:SHIYING_STORE_PASSWORD -and
        $env:SHIYING_KEY_ALIAS -and $env:SHIYING_KEY_PASSWORD
    $gradleSigning = [Environment]::GetEnvironmentVariable('ORG_GRADLE_PROJECT_shiying.storeFile', 'Process')
    if (!$external -and !$gradleSigning -and !(Test-Path -LiteralPath $props)) {
        if (Test-Path -LiteralPath $store) { throw '已有本地发布密钥，但缺少签名配置。请恢复原有签名属性。' }
        $env:SHIYING_NEW_STORE_PASSWORD = New-SigningPassword
        $env:SHIYING_NEW_KEY_PASSWORD = New-SigningPassword
        try {
            $keytool = Join-Path $env:JAVA_HOME 'bin\keytool.exe'
            $code = Invoke-NativeTool $keytool @('-genkeypair', '-keystore', $store, '-storetype', 'JKS', '-keyalg', 'RSA', '-keysize', '3072', '-validity', '10950', '-alias', 'shiying-release', '-dname', 'CN=Shiying Workshop', '-storepass:env', 'SHIYING_NEW_STORE_PASSWORD', '-keypass:env', 'SHIYING_NEW_KEY_PASSWORD')
            if ($code -ne 0) { throw '生成本地发布签名失败。' }
            $lines = @('storeFile=.local/keys/shiying-release.jks', 'keyAlias=shiying-release',
                "storePassword=$env:SHIYING_NEW_STORE_PASSWORD", "keyPassword=$env:SHIYING_NEW_KEY_PASSWORD")
            [IO.File]::WriteAllLines($props, $lines)
        } finally {
            [Environment]::SetEnvironmentVariable('SHIYING_NEW_STORE_PASSWORD', $null, 'Process')
            [Environment]::SetEnvironmentVariable('SHIYING_NEW_KEY_PASSWORD', $null, 'Process')
        }
    }
}

$flags = @('--no-daemon', ":app:assemble$Variant", "-Pshiying.abiMode=$Abi") + $trustArgs + $proxyArgs
if ($Offline) { $flags += '--offline' }
if ($RerunTasks) { $flags += '--rerun-tasks' }
Push-Location $project
try {
    $code = Invoke-NativeTool (Join-Path $project 'gradlew.bat') $flags
    if ($code -ne 0) { throw "$Variant 构建失败，见上方日志。" }
} finally { Pop-Location }
$name = $Variant.ToLowerInvariant()
$apk = Join-Path $project "app\build\outputs\apk\$name\app-$name.apk"
if (!(Test-Path -LiteralPath $apk -PathType Leaf)) { throw "没有生成可安装的 APK：$apk" }
if ($Variant -eq 'Release') {
    $code = Invoke-NativeTool (Join-Path $env:ANDROID_HOME 'build-tools\36.1.0\apksigner.bat') @('verify', $apk)
    if ($code -ne 0) { throw '发布包签名未通过校验。' }
}
Write-Host "APK：$apk"
Write-Host ('SHA-256：' + (Get-FileHash -LiteralPath $apk -Algorithm SHA256).Hash.ToLowerInvariant())
