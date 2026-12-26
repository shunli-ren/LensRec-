# 一键打包：PyInstaller 目录模式（体积可控、启动快、误报少）
# 用法：powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
param(
    [switch]$SkipInstall,
    [switch]$OneFile,
    [switch]$SkipModels
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "未找到 .venv，请先执行：py -3.11 -m venv .venv 并 pip install -r requirements.txt" -ForegroundColor Red
    exit 1
}

if (-not $SkipInstall) {
    Write-Host "安装/更新 PyInstaller ..." -ForegroundColor Cyan
    & $py -m pip install --upgrade pyinstaller
}

if (Test-Path (Join-Path $root "assets\app.ico")) {
    $iconArg = @("--icon", (Join-Path $root "assets\app.ico"))
} else {
    $iconArg = @()
}

$modeArg = if ($OneFile) { "--onefile" } else { "--onedir" }

# v1.7.1：PyAV 的 FFmpeg DLL 位于 site-packages\av.libs（与 av 包同级），
# 需要显式打包到包内 av.libs\，否则 exe 运行时导入 av / 音轨封装会失败。
$purelib = & $py -c "import sysconfig; print(sysconfig.get_paths()['purelib'])"
$avLibsDir = Join-Path $purelib "av.libs"
$avLibArgs = @()
if (Test-Path -LiteralPath $avLibsDir) {
    foreach ($f in Get-ChildItem -LiteralPath $avLibsDir -File) {
        $avLibArgs += @("--add-binary", "$($f.FullName);av.libs")
    }
    Write-Host "收集 PyAV 运行库 $($avLibArgs.Count / 2) 个 -> av.libs" -ForegroundColor Cyan
} else {
    Write-Host "警告：未找到 $avLibsDir，打包后录屏音频可能不可用" -ForegroundColor Yellow
}

$args = @(
    "-m", "PyInstaller",
    "--noconfirm", "--clean", "--windowed",
    "--name", "ScreenTranslator",
    $modeArg,
    "--collect-all", "rapidocr",
    "--collect-all", "onnxruntime",
    "--collect-all", "ctranslate2",
    "--collect-all", "sentencepiece",
    "--collect-all", "av",
    "--collect-all", "pyaudiowpatch",
    "--hidden-import", "winocr",
    "--hidden-import", "windows_capture",
    "--hidden-import", "pytesseract",
    "--exclude-module", "paddleocr",
    "--exclude-module", "paddle",
    "--exclude-module", "tkinter",
    "--distpath", "dist",
    "--workpath", "build",
    "--specpath", "build"
) + $avLibArgs + $iconArg + @("run.py")

Write-Host "开始打包 ..." -ForegroundColor Cyan
& $py @args
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$dist = Join-Path $root "dist\ScreenTranslator"
if (Test-Path $dist) {
    Copy-Item "config.example.json" $dist -Force
    Copy-Item "README.md" $dist -Force
    New-Item -ItemType Directory -Force -Path (Join-Path $dist "logs") | Out-Null
    Write-Host "打包完成：$dist\ScreenTranslator.exe" -ForegroundColor Green
} else {
    Write-Host "打包结束，请检查 dist 目录" -ForegroundColor Yellow
}

# 离线模型（NLLB 约 650MB + Argos 语对包）不打进 exe，随包复制到 exe 同级 models\
if (-not $SkipModels -and (Test-Path (Join-Path $root "models"))) {
    if ($OneFile) {
        $modelTarget = Join-Path $root "dist\models"
    } else {
        $modelTarget = Join-Path $dist "models"
    }
    Write-Host "同步离线模型到 $modelTarget（文件较多时需要几分钟）..." -ForegroundColor Cyan
    New-Item -ItemType Directory -Force -Path $modelTarget | Out-Null
    $robocopy = Join-Path $env:SystemRoot "System32\robocopy.exe"
    if (-not (Test-Path -LiteralPath $robocopy)) { $robocopy = "robocopy.exe" }
    & $robocopy (Join-Path $root "models") $modelTarget /E /XD packages .cache /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { Write-Host "模型复制失败（robocopy $LASTEXITCODE）" -ForegroundColor Red }
}
