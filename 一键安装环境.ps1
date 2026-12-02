param(
    [string]$PythonExe = "",
    [switch]$MirrorOnly,
    [switch]$SkipSkillDeps,
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$scriptExitCode = 0

function Invoke-PipWithFallback([string]$PyExe, [string[]]$PackagesArgs, [bool]$SkipOfficial) {
    $sources = @()
    if (-not $SkipOfficial) {
        $sources += @{ Name = "官方 PyPI"; Args = @("--retries", "2", "--timeout", "15") }
    }
    $sources += @{ Name = "阿里云 PyPI 镜像"; Args = @("-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com", "--retries", "2", "--timeout", "15") }
    $sources += @{ Name = "清华 PyPI 镜像"; Args = @("-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn", "--retries", "2", "--timeout", "15") }

    $prevErr = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        foreach ($src in $sources) {
            Write-Host "  -> 尝试使用 $($src.Name) 安装..." -ForegroundColor Cyan
            & $PyExe -m pip install @PackagesArgs @($src.Args) 2>&1 | ForEach-Object { Write-Host "$_" }
            if ($LASTEXITCODE -eq 0) {
                return $true
            }
            Write-Host "  -> $($src.Name) 安装失败（退出码 $LASTEXITCODE），自动切换下一个源..." -ForegroundColor Yellow
        }
        return $false
    }
    finally {
        $ErrorActionPreference = $prevErr
    }
}

try {
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$mcpPyDir = Join-Path $root "mcp\eplan-mcp\python"
$venvDir = Join-Path $mcpPyDir ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
$reqFile = Join-Path $mcpPyDir "mcp_server\requirements.txt"

if (-not (Test-Path $reqFile)) {
    throw "未找到 requirements.txt：$reqFile"
}

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $candidates = @()
    foreach ($cmdName in @("python", "python3", "py")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -notmatch "WindowsApps\\python") {
            $candidates += $cmd.Source
        }
    }
    $uvRoot = Join-Path $env:APPDATA "uv\python"
    if (Test-Path $uvRoot) {
        $candidates += (Get-ChildItem $uvRoot -Filter "python.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) {
            $verOut = & $c -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null
            if ($verOut -match "^3\.(\d+)$" -and [int]$matches[1] -ge 10) {
                $PythonExe = $c
                break
            }
        }
    }
}

if ([string]::IsNullOrWhiteSpace($PythonExe) -or -not (Test-Path $PythonExe)) {
    throw "未找到可用的 Python 3.10+ 解释器。请先安装 Python 3.10~3.12 并通过 -PythonExe 指定路径。"
}

Write-Host "使用基础 Python : $PythonExe" -ForegroundColor Cyan
if (-not (Test-Path $venvPy)) {
    Write-Host "正在创建隔离虚拟环境：$venvDir ..." -ForegroundColor Yellow
    & $PythonExe -m venv $venvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
        throw "创建 .venv 失败。"
    }
} else {
    Write-Host "复用已有虚拟环境：$venvPy" -ForegroundColor Green
}

Write-Host "正在安装 EPLAN MCP 依赖 ($reqFile)..." -ForegroundColor Yellow
if (-not (Invoke-PipWithFallback $venvPy @("-r", $reqFile) ([bool]$MirrorOnly))) {
    throw "所有 PyPI 源均安装失败，请检查网络连接或代理设置后重试。"
}

if (-not $SkipSkillDeps) {
    Write-Host "正在安装 Skill 工具依赖 (openpyxl, pymupdf)..." -ForegroundColor Yellow
    if (-not (Invoke-PipWithFallback $venvPy @("openpyxl", "pymupdf") ([bool]$MirrorOnly))) {
        throw "Skill 依赖安装失败。"
    }
}

Write-Host "正在验证核心模块可导入性 (mcp / anyio / pythonnet)..." -ForegroundColor Cyan
& $venvPy -B -c "import mcp, anyio, clr; print('VENV_IMPORTS_OK')"
if ($LASTEXITCODE -ne 0) {
    throw "虚拟环境依赖校验失败（核心模块导入异常）。"
}

Write-Host ""
Write-Host "环境安装完成！" -ForegroundColor Green
Write-Host "MCP Python : $venvPy"
Write-Host "下一步请双击：双击_2_自检测试.bat（或运行 .\自检测试.ps1）"
}
catch {
    Write-Host ""
    Write-Host "[执行失败] $($_.Exception.Message)" -ForegroundColor Red
    $scriptExitCode = 1
}
finally {
    if (-not $NoPause -and -not [Console]::IsInputRedirected) {
        Write-Host ""
        Read-Host "按回车键关闭窗口" | Out-Null
    }
}
exit $scriptExitCode
