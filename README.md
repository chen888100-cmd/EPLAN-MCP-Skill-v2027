# EPLAN-MCP-Skill-v2027

基于 **FastMCP (`mcp>=1.30.0`) + `pythonnet` (`coreclr` / `.NET Framework 4.8.1`) + EPLAN 官方 Remote Client gRPC API + Roslyn 进程内热编译** 的 EPLAN Electric P8 自动化控制服务与工程 Skill 一体化发布包。

> 兼容 **EPLAN Electric P8 2027（.NET 8 `coreclr`）** 与 **EPLAN 2026（.NET Framework 4.8.1）**，完整支持 `Stdio` 与 `streamable-http` 双传输模式，共发布 **282 / 288 MCP 工具** 与 **27 个内置 Roslyn C# 脚本**。
>
> 🙏 **致谢上游开源项目**：本仓库在 **[Canary-ECAD/eplan-mcp](https://github.com/Canary-ECAD/eplan-mcp)**（作者：[Christian D. Lopez](https://github.com/Canary-ECAD)，文档：[covaga.dev](https://covaga.dev)）与 **[SuperWater925/eplan-engineering-skill](https://github.com/SuperWater925/eplan-engineering-skill)**（`eplan-engineering` Skill v2.6.0）基础上完成整合与协同升级，特此向原作者及全体贡献者致谢！

---

## 核心性能与架构升级（实测对比）

| 优化指标 | 优化前基线 | 优化后实测 | 提速 / 改善 |
| :--- | :--- | :--- | :--- |
| **动态 C# 脚本（50 次连续唯一编译+运行+卸载）** | `1836.71 ms` | **`176.74 ms`**（压测均值 **`104.42 ms`**） | **10.4x ~ 17.6x** |
| **内联脚本首次执行 / 热缓存重复执行** | `1949.77 ms` / `447.92 ms` | **`179.32 ms`** / **`103.56 ~ 109.55 ms`** | **10.9x** / **4.1x ~ 4.3x** |
| **高频只读查询 `eplan_live_query_pages`** | `135.19 ms` | **`13.28 ms`**（热态 5x 均值） | **~10.2x** |
| **读整页图元 `eplan_live_read_page`** | `156.86 ms` | **`17.41 ms`**（JSON 体积 `-52.6%`） | **~9.0x** |
| **批量查对象属性 `eplan_live_objects_read`** | `169.07 ms` | **`20.05 ms`** | **~8.4x** |
| **读逻辑连线 `eplan_live_read_connections`** | `194.60 ms` | **`37.59 ms`** | **~5.2x** |
| **`.NET 8` ALC 卸载率 & 句柄增长（50/120 轮压测）** | `0/50` 同步卸载，句柄 `+78` | **`100%`（`60/60`）**，残留 `collectible=0`，句柄 **`0 ~ +2`** | **彻底根除假阴性与句柄泄漏** |

### 主要技术改进
1. **三层全链路提速**
   - **连接与并发层**：`EplanRemoteClient` 长连接健康复用与自动重连；单线程持久化 CLR Worker 串行调度消除 GIL/STA 冲突与并发 `EplanBusy`（32 路并发 HTTP `878.6 ms` 全通）。
   - **Roslyn 宿主与编译缓存**：`ReferenceSet` 进程级 `MetadataReference` 缓存与预热、Helper `SyntaxTree` 缓存、真 O(1) LRU 编译镜像缓存（256 上限）、常驻 `[DeclareAction("EplanMcp_BootstrapRun_v1")]` 动作消除每次 `ExecuteScript` 编译开销；`.NET 8` 固定隔离脚本程序集名消除 EPLAN `AssemblyLoad` 重复扫描。
   - **DataModel 查询与 JSON 瘦身**：常驻纯 C# 5 查询调度器 `EplanMcp_LiveDispatch_v1` + `limit` 达标早停 + `PageName` 单次缓存 + 紧凑 JSON 默认输出（响应体积减少最高 **52.6%**）。
2. **安全与事务防锁死加固**
   - **Roslyn AST 严格沙箱（`SafetyAnalyzer.cs`）**：默认阻止 `System.Net*`、`InteropServices`、`Reflection.Emit`、`Microsoft.Win32`、磁盘 IO 类、危险反射调用、`unsafe` 指针及 `extern`/`DllImport`。
   - **事务自动回滚（`ITransactionalRunSession`）**：在 `CloseUndo()` 前严格执行 `UndoStep.DoUndo(false)`，脚本异常时自动回滚修改并安全释放 `LockingStep` / `ProjectManager` 锁。
   - **通信与路径白名单**：`streamable-http` 非回环绑定强制校验 `MCP_AUTH_TOKEN`（恒定时间 Bearer/X-MCP-Token 校验），导入/导出/脚本路径校验防路径穿越与 UNC 外连。

---

## 快速使用（Windows 10/11 + EPLAN 2026/2027）

> 详细图文与多客户端接入说明见 [使用说明.md](使用说明.md)。

1. **安装环境**：双击 `双击_1_一键安装环境.bat`（或运行 `.\一键安装环境.ps1`）。
2. **6 步全量自检**：双击 `双击_2_自检测试.bat`（或运行 `.\自检测试.ps1`），通过即输出 `ALL_SELF_TESTS_PASSED`。
3. **生成客户端配置**：双击 `双击_3_一键生成配置.bat`（支持 Antigravity、Cursor、Trae、Cherry Studio、VS Code、Codex、WorkBuddy、DeepSeek Harness）。
4. **开启 EPLAN 远程访问**：打开 EPLAN 确认已启用 Remote Client 远程访问，重启 AI 客户端即可使用。

---

## 上游致谢与开源许可 (Credits & Licenses)

本项目站在以下优秀开源项目的肩膀上，谨向原作者与社区贡献者致以诚挚感谢：

| 组件 | 上游来源 / 原作者 | 开源协议 | 说明 |
| :--- | :--- | :--- | :--- |
| **`eplan-mcp` 核心服务端与 .NET 宿主** | [Canary-ECAD/eplan-mcp](https://github.com/Canary-ECAD/eplan-mcp) · **Christian D. Lopez**（文档：[covaga.dev](https://covaga.dev)） | MIT License | 提供三层架构设计（FastMCP + pythonnet + Remote Client gRPC + Roslyn C# 宿主）与工具生态；关联上游生态：[eplan-cloudflare-rags](https://github.com/Canary-ECAD/eplan-cloudflare-rags)、[eplan-scripting-skill](https://github.com/Canary-ECAD/eplan-scripting-skill) |
| **`eplan-engineering` 工程技能包（已同步至 v2.6.0）** | **[SuperWater925/eplan-engineering-skill](https://github.com/SuperWater925/eplan-engineering-skill)**（`SuperWater925` & `Contributors`，详见 [skill/eplan-engineering/LICENSE](skill/eplan-engineering/LICENSE)） | MIT License | 提供严格缺件/缺宏零静默降级门禁（`resolve_parts.py`）、R05 默认全生命周期通用构造器（`/1`–`/999`）、免 C# 蓝图总编排（`build-project-dsl`）、瘦身 `SKILL.md`、旧图 PDF 提取与交付门禁、原生 CLI 与中国区 Data Portal 桥接 |
| **本仓库优化与整合发布** | `chen888100-cmd` | MIT License | 在上游基础上完成连接复用/并发队列、Roslyn 沙箱加固、`UndoStep` 自动回滚、`BootstrapRun`/`LiveDispatch` 常驻加速、`.NET 8` ALC 卸载修复、紧凑 JSON 传输、多客户端一键安装与 6 步自检脚本整合 |

- 仓库完整保留上游声明文件：[mcp/eplan-mcp/LICENSE](mcp/eplan-mcp/LICENSE)、[skill/eplan-engineering/LICENSE](skill/eplan-engineering/LICENSE) 与根目录 [LICENSE](LICENSE)。
