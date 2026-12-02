param(
    [string]$PythonExe = "",
    [switch]$SkipManifest,
    [switch]$NoPause
)

$ErrorActionPreference = "Stop"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONIOENCODING = "utf-8"
$scriptExitCode = 0

try {
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$skillDir = Join-Path $root "skill\eplan-engineering"
$mcpPyDir = Join-Path $root "mcp\eplan-mcp\python"
$serverPy = Join-Path $mcpPyDir "mcp_server\server.py"
$localVenvPy = Join-Path $mcpPyDir ".venv\Scripts\python.exe"
$parentVenvPy = [System.IO.Path]::GetFullPath((Join-Path $root "..\..\python\.venv\Scripts\python.exe"))
$skillAppVenvPy = Join-Path $env:APPDATA "eplan-skill\.venv\Scripts\python.exe"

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

$pySourceNote = ""
if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    if (Test-HealthyMcpPython $localVenvPy) {
        $PythonExe = $localVenvPy
        $pySourceNote = "包内独立 .venv"
    } elseif (Test-HealthyMcpPython $parentVenvPy) {
        $PythonExe = $parentVenvPy
        $pySourceNote = "上层开发目录 .venv"
    } else {
        $cfgPy = Find-InstalledMcpPythonFromConfigs
        if (-not [string]::IsNullOrWhiteSpace($cfgPy)) {
            $PythonExe = $cfgPy
            $pySourceNote = "本机已有客户端配置中的完好 MCP 环境"
        } elseif (Test-Path $localVenvPy) {
            throw "检测到包内 .venv 依赖不完整（缺少 mcp/anyio），且未探测到其他完好环境。请重新双击运行 双击_1_一键安装环境.bat。"
        } else {
            throw "未找到完好的 MCP Python 环境。请先双击运行 双击_1_一键安装环境.bat（或通过 -PythonExe 指定）。"
        }
    }
    if ((Test-Path $localVenvPy) -and ($PythonExe -ne $localVenvPy)) {
        Write-Host "[提示] 检测到包内 .venv 依赖不完整，已自动改用$pySourceNote：$PythonExe" -ForegroundColor Yellow
    } else {
        Write-Host "使用 Python ($pySourceNote)：$PythonExe" -ForegroundColor Cyan
    }
} else {
    if (-not (Test-HealthyMcpPython $PythonExe)) {
        throw "指定的 Python 不存在或缺少 mcp/anyio 依赖：$PythonExe"
    }
}

$skillPy = if (Test-HealthyMcpPython $localVenvPy) { $localVenvPy } elseif (Test-Path $skillAppVenvPy) { $skillAppVenvPy } else { $PythonExe }

Write-Host "[1/6] 校验发布清单 manifest.json 与目录纯净度..." -ForegroundColor Cyan
if (-not $SkipManifest) {
    $relJson = & $skillPy -B (Join-Path $skillDir "scripts\inspect_release.py") --release-dir $root | ConvertFrom-Json
    if (-not $relJson.staticReleasePassed) {
        throw "manifest.json 静态校验失败：$($relJson.errors -join '; ')"
    }
    Write-Host "  -> staticReleasePassed = true（共 $($relJson.files.Count) 个文件哈希完全匹配）"
} else {
    Write-Host "  -> 已跳过 manifest 校验 (-SkipManifest)" -ForegroundColor Yellow
}

Write-Host "[2/6] 运行 Skill 单元测试与隐私/链接审计..." -ForegroundColor Cyan
Push-Location $skillDir
$oldPyPath = $env:PYTHONPATH
$env:PYTHONPATH = "."
try {
    $ErrorActionPreference = "Continue"
    $utOut = & $skillPy -B -m unittest discover -s tests 2>&1
    $utExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    $utOut | Select-Object -Last 6 | ForEach-Object { Write-Host "$_" }
    if ($utExit -ne 0) { throw "Skill 单元测试失败。" }
    $priv = & $skillPy -B scripts\privacy_audit.py --root . | ConvertFrom-Json
    if (-not $priv.passed) {
        throw "Skill 隐私/断链审计失败：$($priv.findings | ConvertTo-Json -Compress)"
    }
    Write-Host "  -> Skill 测试全过，privacyViolations=$($priv.privacyViolations), brokenLinks=$($priv.brokenLinks)"
}
finally {
    $ErrorActionPreference = "Stop"
    if ($null -eq $oldPyPath) { Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue } else { $env:PYTHONPATH = $oldPyPath }
    Pop-Location
}

Write-Host "[3/6] 校验 MCP tools.json 契约与 llm.md 一致性..." -ForegroundColor Cyan
Push-Location $mcpPyDir
try {
    $ErrorActionPreference = "Continue"
    $dumpOut = (& $PythonExe -B tools\dump_tools.py --check 2>&1) -join "`n"
    $dumpExit = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($dumpExit -ne 0) { throw "tools.json 校验失败：$dumpOut" }
    Write-Host "  -> $dumpOut"
}
finally {
    $ErrorActionPreference = "Stop"
    Pop-Location
}

Write-Host "[4/6] 校验 configs/ 全部客户端模板语法..." -ForegroundColor Cyan
$cfgDir = Join-Path $root "configs"
foreach ($jf in (Get-ChildItem $cfgDir -Filter "*.json")) {
    $null = Get-Content $jf.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
    Write-Host "  -> JSON 合法：$($jf.Name)"
}
$dshTxt = Get-Content (Join-Path $cfgDir "deepseek_harness_cordis.patch.yml") -Raw -Encoding UTF8
if (-not ($dshTxt.Contains("@deepseek-ai/dsh-mcp-client") -and $dshTxt.Contains("transport: stdio"))) {
    throw "deepseek_harness_cordis.patch.yml 关键字段缺失。"
}
Write-Host "  -> YAML 合法：deepseek_harness_cordis.patch.yml"

Write-Host "[5/6] 真实拉起 server.py 执行 Stdio JSON-RPC 2.0 握手与工具列表验证..." -ForegroundColor Cyan
$pyStdioProbe = @'
import json
import os
import subprocess
import sys
import threading

server_py = sys.argv[1]
mcp_py_dir = sys.argv[2]

env = os.environ.copy()
env["PYTHONDONTWRITEBYTECODE"] = "1"
env["PYTHONIOENCODING"] = "utf-8"
env["PYTHONUNBUFFERED"] = "1"
env["EPLAN_MCP_EXTENSIONS"] = ""
env["EPLAN_MCP_ENABLE_TOOLS"] = "all"

proc = subprocess.Popen(
    [sys.executable, "-B", server_py],
    cwd=mcp_py_dir,
    env=env,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    encoding="utf-8",
)

timed_out = False
def _kill():
    global timed_out
    timed_out = True
    try:
        proc.kill()
    except Exception:
        pass

timer = threading.Timer(20.0, _kill)
timer.start()

def rpc(obj, expect_reply=True):
    line = json.dumps(obj, ensure_ascii=False)
    proc.stdin.write(line + "\n")
    proc.stdin.flush()
    if not expect_reply:
        return None
    while True:
        resp_line = proc.stdout.readline()
        if not resp_line:
            err_tail = proc.stderr.read()
            raise RuntimeError(f"MCP 服务无响应 ({obj.get('method')}): {err_tail}")
        stripped = resp_line.strip()
        if not stripped.startswith("{"):
            raise RuntimeError(f"检测到 stdout 非法杂讯（JSON-RPC 污染）: {stripped!r}")
        parsed = json.loads(stripped)
        if parsed.get("jsonrpc") != "2.0":
            raise RuntimeError(f"stdout 返回非 JSON-RPC 2.0 报文: {stripped!r}")
        if "method" in parsed and "id" not in parsed:
            # Skip async log notifications if any
            continue
        return parsed

try:
    init = rpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "eplan-release-selftest", "version": "2027.1.0"},
        },
    })
    res = init.get("result") or {}
    info = res.get("serverInfo") or {}
    if not info.get("name"):
        raise RuntimeError(f"initialize 返回异常: {init}")
    if not res.get("instructions"):
        raise RuntimeError("initialize 缺少内置 instructions")
    if not res.get("capabilities"):
        raise RuntimeError("initialize 缺少 capabilities")
    print(f"  -> initialize 成功：server={info['name']}, protocol={res.get('protocolVersion')}")

    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)

    ping = rpc({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    if "result" not in ping:
        raise RuntimeError(f"ping 失败: {ping}")

    tools_resp = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tools = (tools_resp.get("result") or {}).get("tools") or []
    print(f"  -> tools/list 成功：已发布 {len(tools)} 个工具")
    if len(tools) != 288:
        raise RuntimeError(f"预期 288 个工具，实际为 {len(tools)}")
    names = {t.get("name") for t in tools}
    for req in (
        "eplan_status", "eplan_connect", "eplan_script_list", "eplan_script_run",
        "eplan_live_render_page", "eplan_live_objects_read", "eplan_generate_connections",
    ):
        if req not in names:
            raise RuntimeError(f"缺少核心工具：{req}")

    sc = rpc({
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "eplan_script_list", "arguments": {}},
    })
    sc_res = sc.get("result") or {}
    if sc_res.get("isError"):
        raise RuntimeError(f"eplan_script_list 调用报错: {sc_res}")
    sc_text = "\n".join(c.get("text", "") for c in (sc_res.get("content") or []))
    for s in ("interruption_audit", "corridor_inspect"):
        if s not in sc_text:
            raise RuntimeError(f"eplan_script_list 缺少新固化脚本：{s}")
    print("  -> eplan_script_list 实测已加载：interruption_audit, corridor_inspect")

    proc.stdin.close()
    rc = proc.wait(timeout=5)
    leftover = proc.stdout.read()
    if leftover and leftover.strip():
        raise RuntimeError(f"退出后检测到 stdout 残留杂讯：{leftover!r}")
    if rc != 0:
        err_tail = proc.stderr.read()
        raise RuntimeError(f"MCP 进程异常退出 ({rc}): {err_tail}")
finally:
    timer.cancel()
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=3)
    if timed_out:
        raise RuntimeError("Stdio 握手校验超时（20s）")
'@
$pyStdioProbe | & $PythonExe -B - "$serverPy" "$mcpPyDir"
if ($LASTEXITCODE -ne 0) {
    throw "Stdio JSON-RPC 2.0 握手验证失败。"
}

Write-Host "[6/6] 探测本机 EPLAN 安装路径..." -ForegroundColor Cyan
$foundEplan = @()
foreach ($p in @("D:\eplan\Platform", "C:\Program Files\EPLAN\Platform", "D:\EPLAN\Platform")) {
    if (Test-Path $p) { $foundEplan += $p }
}
if ($foundEplan.Count -gt 0) {
    Write-Host "  -> 探测到本机 EPLAN Platform：$($foundEplan -join ', ')"
} else {
    Write-Host "  -> 未在常见路径发现 EPLAN Platform（如安装在其他盘符，请在配置中设置 EPLAN_PLATFORM_ROOT）" -ForegroundColor Yellow
}

Write-Host "ALL_SELF_TESTS_PASSED" -ForegroundColor Green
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
