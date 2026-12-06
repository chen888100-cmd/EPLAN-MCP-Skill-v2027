param(
    [string]$EplanPlatformRoot = "",
    [string]$PythonExe = "",
    [ValidateSet("full", "discovery")]
    [string]$Mode = "full",
    [switch]$SaveToFile,
    [ValidateSet("", "workbuddy", "codebuddy", "dsh", "agents", "antigravity", "all")]
    [string]$InstallSkill = "",
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$scriptExitCode = 0

try {
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$serverPy = Join-Path $root "mcp\eplan-mcp\python\mcp_server\server.py"
$skillSrc = Join-Path $root "skill\eplan-engineering"
$localVenvPy = Join-Path $root "mcp\eplan-mcp\python\.venv\Scripts\python.exe"
$parentVenvPy = [System.IO.Path]::GetFullPath((Join-Path $root "..\..\python\.venv\Scripts\python.exe"))

if (-not (Test-Path $serverPy)) {
    throw "未找到 server.py：$serverPy"
}

function Test-HealthyMcpPython([string]$PyPath) {
    if ([string]::IsNullOrWhiteSpace($PyPath) -or -not (Test-Path $PyPath)) { return $false }
    $prevErr = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $PyPath -B -c "import mcp, anyio" 2>$null
        return ($LASTEXITCODE -eq 0)
    }
    finally {
        $ErrorActionPreference = $prevErr
    }
}

function Find-InstalledMcpPythonFromConfigs {
    $cfgFiles = @(
        (Join-Path $env:USERPROFILE ".gemini\config\mcp_config.json"),
        (Join-Path $env:USERPROFILE ".workbuddy\mcp.json"),
        (Join-Path $env:USERPROFILE ".codebuddy\mcp.json"),
        (Join-Path $env:USERPROFILE ".cursor\mcp.json")
    )
    foreach ($cf in $cfgFiles) {
        if (-not (Test-Path $cf)) { continue }
        try {
            $obj = Get-Content $cf -Raw -Encoding UTF8 | ConvertFrom-Json
            $cmd = $obj.mcpServers.eplan.command
            if (-not [string]::IsNullOrWhiteSpace($cmd) -and (Test-HealthyMcpPython $cmd)) {
                return $cmd
            }
        } catch {}
    }
    return ""
}

if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    if (Test-HealthyMcpPython $localVenvPy) {
        $PythonExe = $localVenvPy
    } elseif (Test-HealthyMcpPython $parentVenvPy) {
        $PythonExe = $parentVenvPy
    } else {
        $cfgPy = Find-InstalledMcpPythonFromConfigs
        if (-not [string]::IsNullOrWhiteSpace($cfgPy)) {
            $PythonExe = $cfgPy
        } else {
            $PythonExe = $localVenvPy
        }
    }
}

if ([string]::IsNullOrWhiteSpace($EplanPlatformRoot)) {
    if (-not [string]::IsNullOrWhiteSpace($env:EPLAN_PLATFORM_ROOT) -and (Test-Path $env:EPLAN_PLATFORM_ROOT)) {
        $EplanPlatformRoot = $env:EPLAN_PLATFORM_ROOT
    } else {
        $platCandidates = @(
            "D:\eplan\Platform",
            "C:\Program Files\EPLAN\Platform",
            "D:\EPLAN\Platform",
            "E:\EPLAN\Platform"
        )
        foreach ($c in $platCandidates) {
            if (Test-Path $c) { $EplanPlatformRoot = $c; break }
        }
        if ([string]::IsNullOrWhiteSpace($EplanPlatformRoot)) {
            $EplanPlatformRoot = "C:\Program Files\EPLAN\Platform"
        }
    }
}

$envFull = [ordered]@{
    EPLAN_PLATFORM_ROOT = $EplanPlatformRoot
    PYTHONIOENCODING    = "utf-8"
    PYTHONUNBUFFERED    = "1"
}
if ($Mode -eq "discovery") {
    $envFull["MCP_MODE"] = "discovery"
}

$envDiscovery = [ordered]@{
    EPLAN_PLATFORM_ROOT = $EplanPlatformRoot
    MCP_MODE            = "discovery"
    PYTHONIOENCODING    = "utf-8"
    PYTHONUNBUFFERED    = "1"
}

$stdFullJson = ([ordered]@{
    mcpServers = [ordered]@{
        eplan = [ordered]@{
            command = $PythonExe
            args    = @($serverPy)
            env     = $envFull
        }
    }
}) | ConvertTo-Json -Depth 10

$stdDiscJson = ([ordered]@{
    mcpServers = [ordered]@{
        eplan = [ordered]@{
            command = $PythonExe
            args    = @($serverPy)
            env     = $envDiscovery
        }
    }
}) | ConvertTo-Json -Depth 10

$vscodeJson = ([ordered]@{
    servers = [ordered]@{
        eplan = [ordered]@{
            type    = "stdio"
            command = $PythonExe
            args    = @($serverPy)
            env     = $envDiscovery
        }
    }
}) | ConvertTo-Json -Depth 10

$tomlPy = $PythonExe.Replace("\", "\\")
$tomlSrv = $serverPy.Replace("\", "\\")
$tomlPlat = $EplanPlatformRoot.Replace("\", "\\")
$codexToml = @"
[mcp_servers.eplan]
command = "$tomlPy"
args = ["$tomlSrv"]

[mcp_servers.eplan.env]
EPLAN_PLATFORM_ROOT = "$tomlPlat"
MCP_MODE = "$Mode"
PYTHONIOENCODING = "utf-8"
PYTHONUNBUFFERED = "1"
"@

$dshYml = @"
# 粘贴到 %USERPROFILE%\.dsh\profiles\<你的profile名称>\cordis.patch.yml
# 技能请放到 %USERPROFILE%\.dsh\skills\eplan-engineering 或 %USERPROFILE%\.agents\skills\eplan-engineering
- insert:
    - id: mcp-eplan
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: eplan
        transport: stdio
        command: '$PythonExe'
        args:
          - '$serverPy'
        env:
          EPLAN_PLATFORM_ROOT: '$EplanPlatformRoot'
          MCP_MODE: $Mode
          PYTHONIOENCODING: utf-8
          PYTHONUNBUFFERED: '1'
"@

Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host "  EPLAN-MCP-Skill v2027.2.0 配置已生成（未自动改写全局配置）" -ForegroundColor Cyan
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host "发布包目录        : $root"
Write-Host "MCP Python 路径   : $PythonExe (存在: $(Test-Path $PythonExe))"
Write-Host "server.py 路径    : $serverPy"
Write-Host "Skill 技能路径    : $skillSrc"
Write-Host "EPLAN Platform    : $EplanPlatformRoot (存在: $(Test-Path $EplanPlatformRoot))"
Write-Host "当前生成模式      : $Mode"
if (-not (Test-Path $localVenvPy)) {
    Write-Host "提示：包内隔离 .venv 尚未创建；发给新电脑后请先运行 .\一键安装环境.ps1" -ForegroundColor Yellow
}
Write-Host ""
Write-Host "--- [1] 通用配置 (Antigravity / Claude Desktop / Cursor / Cherry Studio / Windsurf) ---" -ForegroundColor Yellow
Write-Host $stdFullJson
Write-Host ""
Write-Host "--- [2] 国产客户端推荐精简模式 (WorkBuddy 腾讯 / CodeBuddy / Trae, 省 Token) ---" -ForegroundColor Yellow
Write-Host "MCP 配置路径 : %USERPROFILE%\.workbuddy\mcp.json  (或 %USERPROFILE%\.codebuddy\mcp.json)"
Write-Host "Skill 目录   : %USERPROFILE%\.workbuddy\skills\eplan-engineering"
Write-Host $stdDiscJson
Write-Host ""
Write-Host "--- [3] DeepSeek Harness (dsh) 配置 (cordis.patch.yml) ---" -ForegroundColor Yellow
Write-Host "MCP 配置路径 : %USERPROFILE%\.dsh\profiles\<name>\cordis.patch.yml"
Write-Host "Skill 目录   : %USERPROFILE%\.dsh\skills\eplan-engineering  (或 %USERPROFILE%\.agents\skills\eplan-engineering)"
Write-Host $dshYml
Write-Host ""
Write-Host "--- [4] VS Code 配置 (.vscode/mcp.json) ---" -ForegroundColor Yellow
Write-Host $vscodeJson
Write-Host ""
Write-Host "--- [5] Claude Code CLI 一键命令 ---" -ForegroundColor Yellow
Write-Host "claude mcp add eplan -e EPLAN_PLATFORM_ROOT=`"$EplanPlatformRoot`" -e MCP_MODE=`"$Mode`" -e PYTHONIOENCODING=utf-8 -e PYTHONUNBUFFERED=1 -- `"$PythonExe`" `"$serverPy`""
Write-Host ""
Write-Host "--- [6] OpenAI Codex CLI/App (~/.codex/config.toml) ---" -ForegroundColor Yellow
Write-Host $codexToml

if ($SaveToFile) {
    $genDir = Join-Path $root "generated_configs"
    New-Item -ItemType Directory -Force $genDir | Out-Null
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText((Join-Path $genDir "mcp_config_full.json"), $stdFullJson, $utf8NoBom)
    [System.IO.File]::WriteAllText((Join-Path $genDir "workbuddy_mcp.json"), $stdDiscJson, $utf8NoBom)
    [System.IO.File]::WriteAllText((Join-Path $genDir "deepseek_harness_cordis.patch.yml"), $dshYml + "`n", $utf8NoBom)
    [System.IO.File]::WriteAllText((Join-Path $genDir "vscode_mcp.json"), $vscodeJson, $utf8NoBom)
    [System.IO.File]::WriteAllText((Join-Path $genDir "codex_config.toml"), $codexToml, $utf8NoBom)
    Write-Host ""
    Write-Host "已写入文件到：$genDir" -ForegroundColor Green
}

if (-not [string]::IsNullOrWhiteSpace($InstallSkill)) {
    $targets = @()
    if ($InstallSkill -eq "workbuddy" -or $InstallSkill -eq "all") { $targets += (Join-Path $env:USERPROFILE ".workbuddy\skills\eplan-engineering") }
    if ($InstallSkill -eq "codebuddy" -or $InstallSkill -eq "all") { $targets += (Join-Path $env:USERPROFILE ".codebuddy\skills\eplan-engineering") }
    if ($InstallSkill -eq "dsh"       -or $InstallSkill -eq "all") { $targets += (Join-Path $env:USERPROFILE ".dsh\skills\eplan-engineering") }
    if ($InstallSkill -eq "agents"    -or $InstallSkill -eq "all") { $targets += (Join-Path $env:USERPROFILE ".agents\skills\eplan-engineering") }
    if ($InstallSkill -eq "antigravity" -or $InstallSkill -eq "all") { $targets += (Join-Path $env:USERPROFILE ".gemini\config\skills\eplan-engineering") }

    foreach ($dst in $targets) {
        New-Item -ItemType Directory -Force (Split-Path -Parent $dst) | Out-Null
        if (Test-Path $dst) { Remove-Item $dst -Recurse -Force }
        Copy-Item $skillSrc $dst -Recurse -Force
        Get-ChildItem $dst -Directory -Filter "__pycache__" -Recurse -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
        Write-Host "已安装 Skill 到：$dst" -ForegroundColor Green
    }
}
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
