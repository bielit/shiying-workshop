param(
    [string]$Version,
    [ValidateSet('both', 'lite', 'full')] [string]$Flavor = 'both'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Desktop = Split-Path -Parent $PSScriptRoot
$Project = Split-Path -Parent $Desktop
$VersionFile = Join-Path $Project 'version.json'
$Product = Get-Content -LiteralPath $VersionFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($Product.version -isnot [string] -or $Product.version -notmatch '\A[0-9]+\.[0-9]+\.[0-9]+\z' -or
    $Product.versionCode -isnot [int] -or $Product.versionCode -lt 1) {
    throw 'version.json 中的 version 或 versionCode 无效。'
}
if ($PSBoundParameters.ContainsKey('Version') -and $Version -cne $Product.version) {
    throw '-Version 必须与 version.json 中的 version 一致。'
}
$Version = $Product.version
$Local = Join-Path $Desktop '.local'
$Venv = Join-Path $Local 'pack-venv'
$Build = Join-Path $Local 'build-win'
$Dist = Join-Path $Local 'dist'
$RuntimeBin = Join-Path $Desktop 'runtime\bin'
$SourcePython = Join-Path $Desktop 'runtime\.venv\Scripts\python.exe'
$Python = Join-Path $Venv 'Scripts\python.exe'
$Name = '直存'
$Launcher = '启动无界面引擎.cmd'
$Flavors = if ($Flavor -eq 'both') { @('lite', 'full') } else { @($Flavor) }
$Stage = Join-Path $Build ([guid]::NewGuid().ToString('N'))
$Output = Join-Path $Stage $Name
$Internal = Join-Path $Output '_internal'
$TorrentWheel = 'libtorrent-2.1.3-cp312-cp312-win_amd64.whl'
$TorrentSource = Join-Path $Local "cache\$TorrentWheel"
$TorrentDirectory = Join-Path $Internal 'extensions\torrent'
$TorrentBundled = Join-Path $TorrentDirectory $TorrentWheel

function Assert-TorrentWheel([string]$File) {
    $wheel = Get-Item -LiteralPath $File -Force
    if ($wheel.PSIsContainer -or ($wheel.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $wheel.Length -ne 5002426 -or (Get-FileHash -LiteralPath $File -Algorithm SHA256).Hash -ne
        '9cb8cbf4dc96b9570908d3db606bd2d50cd951b9568e7b7c0fb95e13734929e9') {
        throw '磁力离线包校验失败，请检查缓存中的文件。'
    }
}

function Assert-TorrentPackage([string]$Edition) {
    $items = @(Get-ChildItem -LiteralPath $Output -Recurse -Force)
    $unexpected = @($items | Where-Object {
        ($_.Name -match 'libtorrent' -or $_.FullName.StartsWith($TorrentDirectory + '\', [StringComparison]::OrdinalIgnoreCase)) -and
        ($Edition -eq 'lite' -or $_.FullName -ne $TorrentBundled)
    })
    if ($unexpected.Count) { throw "发行包包含意外的磁力文件：$($unexpected[0].Name)" }
    if ($Edition -eq 'lite') {
        if (@($items | Where-Object { $_.Extension -eq '.pyd' -and $_.FullName -notin $RuntimeExtensions }).Count) {
            throw '精简版包含额外的 .pyd 文件。'
        }
    } else {
        Assert-TorrentWheel $TorrentBundled
        if (-not (Get-Item -LiteralPath $TorrentBundled).IsReadOnly) {
            throw '完整版的磁力离线包必须为只读。'
        }
    }
}

function Invoke-Python([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Python 命令执行失败，退出码 $LASTEXITCODE。" }
}

function Assert-EssentialsFfmpeg([string]$Bin) {
    foreach ($tool in @('ffmpeg.exe', 'ffprobe.exe')) {
        $exe = Join-Path $Bin $tool
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
            throw "缺少转码工具：$exe。请先执行 desktop\scripts\bootstrap.ps1。"
        }
        $versionInfo = @(& $exe -version)
        if ($LASTEXITCODE -ne 0) { throw "$tool 无法正常运行。" }
        Write-Host $versionInfo[0]
    }
}

function Assert-Package([string]$Folder) {
    $allowed = @("$Name.exe", '_internal', $Launcher, '使用指南.txt', 'LICENSE')
    $top = @(Get-ChildItem -LiteralPath $Folder -Force)
    if ($top.Count -ne $allowed.Count -or @($top | Where-Object Name -notin $allowed).Count) {
        throw '压缩包顶层包含意外内容。'
    }
    $pending = New-Object 'Collections.Generic.Stack[string]'
    $pending.Push($Folder)
    while ($pending.Count) {
        foreach ($item in (Get-ChildItem -LiteralPath ($pending.Pop()) -Force)) {
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                $item.Name -match '^(data|secrets|downloads|__pycache__|[.]git|[.]env(?:[.].*)?)$|cookies|queue[.]sqlite3|[.](jks|keystore|log|dpapi|sqlite3?|db|pfx|p12)$') {
                throw "压缩包包含运行数据、私有文件或重解析点：$($item.Name)"
            }
            if ($item.PSIsContainer) { $pending.Push($item.FullName) }
        }
    }
}

function Remove-ExtraQtFiles([string]$Qt) {
    $dlls = @('Qt6Core.dll', 'Qt6Gui.dll', 'Qt6Widgets.dll', 'Qt6Svg.dll', 'Qt6Network.dll')
    $plugins = @('platforms', 'styles', 'imageformats', 'iconengines')
    $remove = @(Get-ChildItem -LiteralPath $Qt -Filter 'Qt6*.dll' -File |
        Where-Object Name -notin $dlls)
    $remove += @(Get-ChildItem -LiteralPath $Qt -Filter opengl32sw.dll -File)
    $pluginRoot = Join-Path $Qt 'plugins'
    $remove += @(Get-ChildItem -LiteralPath $pluginRoot -Directory | Where-Object Name -notin $plugins)
    $remove += @(Get-ChildItem -LiteralPath (Join-Path $pluginRoot 'platforms') -File |
        Where-Object Name -notin @('qwindows.dll', 'qoffscreen.dll'))
    $remove += @(Get-ChildItem -LiteralPath (Join-Path $pluginRoot 'imageformats') -Filter qpdf.dll -File)
    $translations = Join-Path $Qt 'translations'
    if (Test-Path -LiteralPath $translations) {
        $remove += @(Get-ChildItem -LiteralPath $translations -File | Where-Object Name -ne 'qtbase_zh_CN.qm')
    }
    $prefix = (Resolve-Path -LiteralPath $Qt).ProviderPath + '\'
    foreach ($item in $remove) {
        if (-not $item.FullName.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -or
            ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Qt 裁剪路径超出当次构建目录。'
        }
        Remove-Item -LiteralPath $item.FullName -Recurse -Force
    }
}

[IO.Directory]::CreateDirectory($Stage) | Out-Null
[IO.Directory]::CreateDirectory($Dist) | Out-Null
$OldConfig = $env:PYINSTALLER_CONFIG_DIR
$OldTemp = $env:TEMP
$OldTmp = $env:TMP
$env:PYINSTALLER_CONFIG_DIR = Join-Path $Build 'pyinstaller-cache'
$env:TEMP = Join-Path $Stage 'temp'
$env:TMP = $env:TEMP
[IO.Directory]::CreateDirectory($env:TEMP) | Out-Null

Push-Location -LiteralPath $Project
try {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        $base = if (Test-Path -LiteralPath $SourcePython -PathType Leaf) {
            $SourcePython
        } else {
            (Get-Command python.exe -ErrorAction Stop).Source
        }
        Invoke-Python $base @('-I', '-B', '-m', 'venv', $Venv)
    }
    Invoke-Python $Python @('-I', '-B', '-c', 'import sys, struct; sys.exit(not (sys.version_info[:2] == (3, 12) and struct.calcsize(chr(80)) == 8))')
    if ($Flavors -contains 'full') {
        Assert-TorrentWheel $TorrentSource
        Assert-EssentialsFfmpeg $RuntimeBin
    }

    $pip = @('-I', '-B', '-m', 'pip', '--disable-pip-version-check', 'install', '--no-input',
        '--retries', '2', '--timeout', '30', '--only-binary=:all:', '--cache-dir',
        (Join-Path $Build 'pip-cache'), '-r', (Join-Path $Desktop 'deps\requirements-win64.txt'),
        'pyinstaller>=6.14,<7', 'socksio>=1,<2', 'tzdata')
    Invoke-Python $Python $pip
    Invoke-Python $Python @('-I', '-B', '-m', 'pip', 'check')

    $icon = Join-Path $Desktop 'app\ui\app_icon.ico'
    $buildArgs = @('-I', '-B', '-m', 'PyInstaller.utils.cliutils.makespec', '--onedir', '--noconsole', '--noupx',
        '--name', $Name, '--icon', $icon, '--paths', $Project,
        '--specpath', $Stage,
        '--add-data', "$VersionFile;.",
        '--add-data', "$(Join-Path $Desktop 'app\ui\theme.qss');desktop/app/ui",
        '--add-data', "$(Join-Path $Desktop 'app\ui\theme_dark.qss');desktop/app/ui",
        '--add-data', "$icon;desktop/app/ui",
        '--collect-data', 'certifi', '--collect-data', 'tzdata')
    foreach ($asset in @('app_icon.png', 'tray_light.png', 'tray_dark.png')) {
        $buildArgs += @('--add-data', "$(Join-Path $Desktop "app\ui\$asset");desktop/app/ui")
    }
    foreach ($asset in @('index.html', 'admin.css', 'admin.js', 'logo.png', 'favicon.png')) {
        $buildArgs += @('--add-data', "$(Join-Path $Desktop "app\web_admin\$asset");desktop/app/web_admin")
    }
    foreach ($contract in @('manifest.json', 'presets.v1.json', 'errors.zh-CN.json',
            'events.v1.schema.json', 'job.v1.schema.json', 'lan-v1.openapi.json')) {
        $buildArgs += @('--add-data', "$(Join-Path $Project "shared\contracts\$contract");shared/contracts")
    }
    foreach ($package in @('shared.engine', 'yt_dlp.extractor', 'uvicorn', 'desktop.app.automation',
            'desktop.app.lan', 'desktop.app.platform_win')) {
        $buildArgs += @('--collect-submodules', $package)
    }
    foreach ($module in @('anyio._backends._asyncio', 'httpx', 'socksio',
            'fastapi', 'starlette', 'pydantic', 'uvicorn.logging', 'uvicorn.loops.auto',
            'uvicorn.protocols.http.auto', 'uvicorn.lifespan.on', 'desktop.app.service', 'desktop.app.daemon',
            'desktop.app.engine_client', 'desktop.app.platform_runtime', 'PySide6.QtSvg',
            'desktop.app.torrent_manager', 'desktop.app.torrent_policy', 'desktop.app.torrent_publish',
            'desktop.app.torrent_runtime', 'desktop.app.torrent_schema', 'desktop.app.torrent_tools',
            'desktop.app.torrent_worker', 'desktop.app.ui.torrent_dialogs')) {
        $buildArgs += @('--hidden-import', $module)
    }
    foreach ($module in @(
        'QtWebEngineCore', 'QtWebEngineWidgets', 'QtWebEngineQuick', 'QtWebChannel',
        'Qt3DAnimation', 'Qt3DCore', 'Qt3DExtras', 'Qt3DInput', 'Qt3DLogic', 'Qt3DRender',
        'QtQuick', 'QtQuickControls2', 'QtQuickWidgets', 'QtQuick3D', 'QtQml',
        'QtMultimedia', 'QtMultimediaWidgets', 'QtCharts', 'QtDataVisualization',
        'QtGraphs', 'QtGraphsWidgets', 'QtPdf', 'QtPdfWidgets', 'QtBluetooth', 'QtSensors',
        'QtPositioning', 'QtLocation', 'QtSerialPort', 'QtSql', 'QtTest', 'QtDesigner', 'QtHelp',
        'QtOpenGL', 'QtOpenGLWidgets', 'QtScxml', 'QtStateMachine', 'QtVirtualKeyboard',
        'QtTextToSpeech', 'QtRemoteObjects', 'QtNfc', 'QtSpatialAudio', 'QtWebSockets')) {
        $buildArgs += @('--exclude-module', "PySide6.$module")
    }
    $buildArgs += @('--exclude-module', 'libtorrent')
    # FastAPI imports the OpenTelemetry API at startup.
    foreach ($module in @('tkinter', 'unittest', 'PIL', 'Pillow', 'setuptools', 'pkg_resources')) {
        $buildArgs += @('--exclude-module', $module)
    }
    $buildArgs += (Join-Path $Desktop 'app\main.py')
    Invoke-Python $Python $buildArgs

    # PyInstaller's automatic Qt hook imports QtCore before main.py. Configure Qt in the GUI path only.
    $spec = Join-Path $Stage "$Name.spec"
    $specText = [IO.File]::ReadAllText($spec)
    $scriptList = '    a.scripts,'
    if ([regex]::Matches($specText, [regex]::Escape($scriptList)).Count -ne 1) {
        throw 'PyInstaller spec 格式发生变化，无法保证 worker 无 Qt 启动。'
    }
    $specText = $specText.Replace($scriptList, "    [script for script in a.scripts if script[0] != 'pyi_rth_pyside6'],")
    [IO.File]::WriteAllText($spec, $specText, (New-Object Text.UTF8Encoding($false)))
    Invoke-Python $Python @('-I', '-B', '-m', 'PyInstaller', '--distpath', $Stage,
        '--workpath', (Join-Path $Stage 'work'), $spec)

    $Qt = Join-Path $Internal 'PySide6'
    Remove-ExtraQtFiles $Qt
    foreach ($asset in @('QtSvg.pyd', 'Qt6Svg.dll')) {
        if (-not (Test-Path -LiteralPath (Join-Path $Qt $asset) -PathType Leaf)) {
            throw "Qt 矢量图标运行组件缺失：$asset"
        }
    }
    Copy-Item -LiteralPath @((Join-Path $PSScriptRoot $Launcher), (Join-Path $Project '使用指南.txt'),
        (Join-Path $Project 'LICENSE')) -Destination $Output
    $compress = @'
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

folder, archive = map(Path, sys.argv[1:3])
root = sys.argv[3]
with ZipFile(archive, 'w', compression=ZIP_DEFLATED, compresslevel=9) as target:
    target.writestr(root + '/', b'')
    for file in sorted(folder.rglob('*')):
        if file.is_file():
            target.write(file, root + '/' + file.relative_to(folder).as_posix())
            if file.parent == folder / '_internal' / 'extensions' / 'torrent':
                target.filelist[-1].external_attr |= 1  # DOS read-only flag
'@
    # The frozen application needs its own Python and Qt native modules in both editions.
    $RuntimeExtensions = @(Get-ChildItem -LiteralPath $Internal -Recurse -Force -File -Filter '*.pyd' |
        Select-Object -ExpandProperty FullName)
    $BinOut = Join-Path $Internal 'bin'
    $ToolNames = @('ffmpeg.exe', 'ffprobe.exe')
    foreach ($edition in $Flavors) {
        if ($edition -eq 'full') {
            [IO.Directory]::CreateDirectory($TorrentDirectory) | Out-Null
            Copy-Item -LiteralPath $TorrentSource -Destination $TorrentBundled
            (Get-Item -LiteralPath $TorrentBundled).IsReadOnly = $true
            [IO.Directory]::CreateDirectory($BinOut) | Out-Null
            foreach ($tool in $ToolNames) {
                Copy-Item -LiteralPath (Join-Path $RuntimeBin $tool) -Destination $BinOut
            }
        }
        foreach ($tool in $ToolNames) {
            $present = Test-Path -LiteralPath (Join-Path $BinOut $tool) -PathType Leaf
            if ($present -ne ($edition -eq 'full')) { throw "发行包中的工具清单不正确：$edition / $tool" }
        }
        Assert-Package $Output
        Assert-TorrentPackage $edition
        $ArchiveName = "Zhicun-v$Version-$edition.zip"
        $Archive = Join-Path $Dist $ArchiveName
        $ZipTemp = Join-Path $Dist (".$ArchiveName." + [guid]::NewGuid().ToString('N') + '.tmp')
        try {
            Invoke-Python $Python @('-I', '-B', '-c', $compress, $Output, $ZipTemp, "$Name-v$Version")
            if ([IO.File]::Exists($Archive)) {
                [IO.File]::Replace($ZipTemp, $Archive, [NullString]::Value)
            } else {
                [IO.File]::Move($ZipTemp, $Archive)
            }
        } finally {
            if (Test-Path -LiteralPath $ZipTemp -PathType Leaf) { Remove-Item -LiteralPath $ZipTemp -Force }
        }
        Get-Item -LiteralPath $Archive | Select-Object FullName, Length
        Get-FileHash -LiteralPath $Archive -Algorithm SHA256
    }
} finally {
    Pop-Location
    $env:PYINSTALLER_CONFIG_DIR = $OldConfig
    $env:TEMP = $OldTemp
    $env:TMP = $OldTmp
}
