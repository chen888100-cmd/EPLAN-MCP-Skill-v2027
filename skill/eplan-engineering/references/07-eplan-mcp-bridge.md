# 与本机 EPLAN MCP Server 协同操作桥接手册

本文件将 `eplan-engineering` 的**工程规范、R01 资料门禁、Data Portal 查号与 API 避坑经验**，与本机已接入的 **`eplan` MCP Server**（实时控制本地 EPLAN Electric P8、在线脚本宿主与隔离副本管理）打通，实现从资料预检到原生工程交付的完整闭环。

---

## 一、 分工边界与本机默认环境

| 能力层 | 负责主体 | 核心职责 |
| :--- | :--- | :--- |
| **大脑与门禁** | `eplan-engineering` 技能 | 制图与配线标准、15 表 R01 Excel 校验、中国区 (`cn`) 批量精确查号与真 2D 证据、库安全合并规范、API 实测避坑字典、发布包 SHA256 核验 |
| **手脚与执行** | 本机 `eplan` MCP Server | 连接并驱动本地运行中的 EPLAN Electric P8、隔离副本 (`scratch`) 管理、只读探查、实时建页/放符号/插入宏/路由连线、动态执行 C# API、电气检查、报表更新与 PDF 导出 |

### 本机已验证环境参数
- **专用 Python 3.12 解释器**（已安装 `openpyxl`、`pymupdf`，规避系统 WindowsApps 占位符）：
  `%APPDATA%\eplan-skill\.venv\Scripts\python.exe`（PowerShell 用 `"$env:APPDATA\eplan-skill\.venv\Scripts\python.exe"`）
- **全局用户配置文件**（`configSourceKind: "user"`）：
  `%APPDATA%\eplan-skill\config.local.json`
- **本机 EPLAN 安装版本**：**EPLAN Electric P8 2027.0.3**（`.NET 8 / coreclr`、`.alk/.adb` 部件库），Platform/Variant Bin、主数据目录及 `.alk` 部件库路径已在上述用户配置中指定，可随时运行 `scripts/preflight_env.py` 查看实测路径。

> **2027.0.3 基线对齐说明**：[API 实战手册](05-eplan-api-playbook.md) 的实测证据即基于 **EPLAN Electric P8 2027.0.3**，可原生运行 `.NET 8` 可卸载 `eplan_script_run`（先调 `eplan_script_hello` 核实宿主与 API 许可状态）及 2027 专属工具（如端子短接片回读 `eplan_live_read_terminal_jumpers`）。对不确定的 Action 参数或 API 成员，仍通过 `eplan_action_catalog` / `eplan_action_describe` 与 `eplan_api_types` / `eplan_api_describe` 核实，切勿凭记忆猜参数。

---

## 二、 五阶段协同映射表（Skill 阶段 → 推荐工具组合）

### 阶段 0：环境体检与连接建立
1. **静态体检**：运行本技能的 `scripts/preflight_env.py`（使用 `.venv\Scripts\python.exe`），确认 EPLAN 路径、主数据目录、符号库、`.alk/.adb` 部件库与 Python 依赖正常。
2. **连接 EPLAN MCP**：
   - 调用 `eplan_status`、`eplan_versions`；
   - 若未连接，直接调用 `eplan_connect(version="2027")`（在 2027 上 `eplan_servers` 返回空列表属常见现象，不影响 `eplan_connect` 自动回落探测本地监听端口；必要时先 `eplan_app_launch`）；
   - 调用 `eplan_script_hello` 确认 `.NET 8` 脚本宿主及 API 许可状态；如遇到超时或卡顿，优先调用 `eplan_list_dialogs` 检查是否有模态弹窗阻塞。

### 阶段 1：样页探查与 R01 工程资料门禁
1. **Excel 工程输入门禁**：
   - 使用 `scripts/generate_intake_template.py` 生成标准 R01 输入表；
   - 填入正式资料后，使用 `scripts/inspect_intake.py --strict` 检查跨表引用闭合与正式记录门禁。
2. **原生样页只读探查**（通过 `eplan` MCP，**不修改原工程**）：
   - `eplan_live_query_pages` / `eplan_live_query_functions` / `eplan_live_read_page`：获取现网工程结构代号、页段划分、页类型、坐标与器件属性排列；
   - `eplan_live_symbol_catalog` / `eplan_list_layers`：核对本机 `IEC_symbol`、`SPECIAL` 符号库及图层命名；
   - 高阶只读检查脚本：`eplan_script_run(script="project_info" | "page_inspect" | "symbol_library_inspect" | "layer_table")`。

### 阶段 2：Data Portal 查号与部件库安全同步
1. **批量 R01 表格查号与真 2D 核验**：
   - 优先使用 `scripts/partscheck_match.py --check-2d`（`%APPDATA%\eplan-skill\config.local.json` 默认配置 `portalRegion: "global"`，与 `eplan_dataportal_api_*` 一致且当前网络可稳定直连；如需在可达 `dataportal.eplan.com.cn` 的网络下查询中国区，可显式加 `--region cn`）。
2. **交互式国际区检索与变体细节查询**（无需打开 EPLAN）：
   - 使用 `eplan_dataportal_api_find_parts`、`eplan_dataportal_api_search_parts`、`eplan_dataportal_api_get_part`、`eplan_dataportal_api_catalog`。
3. **本机部件库查询与写前安全铁律**：
   - 查询现有库：`eplan_parts_db_query`、`eplan_parts_db_count`、`eplan_parts_db_get_part`；
   - **任何写库（`eplan_parts_db_create` / `update` / `eplan_partsmanagement_import`）前，必须先用 `eplan_backup_masterdata` 做原生 `.zw6` 备份**，并遵循 [Data Portal 与部件库规范](03-dataportal-sync.md) 的 `PartNr + Variant` 精确键规则；
   - 使用 `eplan_dataportal_add_to_download_list` 时，若返回 `userAction` 或 `dataportal_window_open`，必须交由用户本人在 EPLAN 界面完成下载并关闭窗口，严禁尝试自动化点击弹窗。

### 阶段 3：隔离副本、代表回路与原生出图
1. **强制隔离写入**：
   - **严禁直接在用户生产工程上试画**；写操作前必须先调用 `eplan_scratch_project_create` 创建隔离副本，并用 `eplan_live_set_target_project` 锁定目标。
2. **先跑通代表回路，再批量复制**：
   - 常规建页、放符号、插宏、自动路由连线、电缆与端子定义，优先调用 MCP 原生工具：
     `eplan_live_create_page`、`eplan_live_place_symbol`、`eplan_live_insert_macro`、`eplan_live_connect_pins_routed`、`eplan_live_place_cable_definition`、`eplan_live_assign_cable_connections`、`eplan_live_place_terminal`、`eplan_live_batch`。
3. **高阶 API 场景直接走 `eplan_script_run`（替代自建 C# 独立宿主）**：
   - 遇到 [API 实战手册](05-eplan-api-playbook.md) 中的高级逻辑（例如 `SPECIAL:COST / TST / TS / CABDL` 束线融合画法、`STRANDCONNECTOR_DESIGNATION` `19072` 双端一致、`FUNC_ARTICLE_PARTNR` `20100[1]` 动态显示等）时，**直接通过 `eplan_script_run` 在线执行 C# 代码**，不需要单独搭建 `.NET` 编译工程；
   - 严格遵守三步执行纪律：`compile_only=true`（编译检查） → `dry_run=true`（空跑核验） → 在 `scratch` 副本中正式执行。

### 阶段 4：独立回读、电气检查、PDF 视觉审图与发布归档
1. **更新连接与自动报表**：
   - `eplan_generate_connections`、`eplan_generate_cables`、`eplan_update_reports`。
2. **独立模型回读与电气检查**：
   - `eplan_live_read_connections`、`eplan_live_read_terminals`、`eplan_live_read_terminal_jumpers`、`eplan_live_verify_page`；
   - `eplan_check_project` + `eplan_live_read_check_messages` 检查电气错误与警告。
3. **PDF 导出与视觉/跳转验收**：
   - 使用 `eplan_live_render_page` 或 `eplan_export_pdf_pages` / `eplan_export_pdf_project` 输出图纸；
   - 结合 `eplan_pdf_inspect` 与 `read_file` 实际打开成图/PDF 页面进行人工级视觉复核（对齐、遮挡、文字截断、线号清晰度、黑白可读性）；
   - 如需分析 PDF 文本或跳转链接，也可调用 `.venv\Scripts\python.exe` 中的 `pymupdf`。
4. **交付备份与静态核验**：
   - `eplan_backup_project` 生成原生项目备份；
   - 若打包交付，使用 `scripts/inspect_release.py` 校验 SHA256 清单，使用 `scripts/privacy_audit.py` 做敏感信息审查。

---

## 三、 高频避坑铁律与提速工作流（EPLAN 2027 实测固化）

### 1. 原理图拓扑与防串电 / 防断链检查清单

1. **面对面引脚严禁同行直放行内 `BP#4`**：
   - 相邻设备（如多台变频器 `RA/RC` 对右侧 `MI1/COM`）在同一 Y 坐标面对面排列时，直接放入行内水平断点 `BP#4` 无法阻断 EPLAN 水平自动连线，极易导致相邻台间串电短路；
   - **正确做法**：必须先在引脚外侧放置 90° 转角（`SPECIAL/CO#0` 右+下 或 `SPECIAL/CO#1` 右+上），利用转角另一侧无引脚做物理隔断，再上下引出断点或接入公共母线。
2. **非星形中断点（`IsStarSource = false`）必须偶数成对闭环**：
   - 非星形同名中断点在 EPLAN 中按页/列顺序执行 **1:1 成对配对**；若全项目同名断点总数为奇数（例如跨多页后某汇总页只进不出），最后一个断点会**静默落单**（属性 `24300` 为空且电气脱链）；
   - **正确做法**：中继页采用“左进 + 右出”双断点维持偶数配对，或在主干源头使用星形源；每次 `eplan_generate_connections` 后，必跑只读审计脚本：
     `eplan_script_run(script="interruption_audit")`（可加 `args={"name": "<潜力名>"}`），确认 `passed == true`（零奇数非星形组、零落单断点、零越界边距）。
3. **页边断点安全边距规范（防止关联参考被图框裁切）**：
   - 在 A3 `420mm` 宽图框下，右向断点 `BP#0` 若贴近 `x = 407.52` 放置，页边跨页参考文字会被右框线截断；建议统一约束在 `x <= 395`（对齐 `393.52`）；
   - 左向断点 `BP#4` 需预留足够左边距（在左侧空白区建议 `x >= 30`，或确保 `x >= 16` 且左侧列宽足够容纳 `页.列` 文本）。
4. **拉通公共母线前先做走廊坐标摸底**：
   - 批量布线或平移避让文本前，先调用一次只读脚本：
     `eplan_script_run(script="corridor_inspect", args={"pages": ["/1", "/2"], "y_max": 145})`
     一次取回目标走廊内的断点、符号、文本与线段坐标，直接避让电缆规格、斜杠与设备文字，避免反复出图返工。

### 2. EPLAN 2027 脚本一次编过与工具参数速查

| 场景 | 正确写法 / 实测基线 | 常见误区（直接报编译或校验错） |
| :--- | :--- | :--- |
| **`eplan_script_run` 完整类入口** | `public static object Run(ScriptContext ctx)`，复用 `EplanMcp.Eplan`（`Pages`、`Functions`、`PropertyReader`、`Safe`） | 写成 `Run(Project project)` 运行时报 `InvalidOperationException` |
| **取符号名称** | `sr.SymbolVariant?.Parent?.Name` 与 `sr.SymbolVariant?.VariantNr` | 访问 `sr.SymbolName` / `sr.Name`（`CS1061`） |
| **取放置子属性与文本** | `placement.PropertyPlacements`（类型 `Eplan.EplApi.DataModel.Graphics.PropertyPlacement`）；`TextBase.GetDisplayString()` | 访问 `ip.SubPlacements` 或直接按 `pl is Text` 强读 `Contents` |
| **读中断点关联参考** | `PropertyReader.Read(ip, 24300)`（主参考）/ `24301`（带斜杠） | 访问 `ip.Properties.FUNC_CROSSREFERENCE` 或 `.FUNC_TEXT_CROSSREFERENCE` |
| **检查电气连线与图形** | `eplan_live_read_connections` 或 `Lines.InArea` | 访问 `SymbolVariant.Connections` / `.Graphics` |
| **渲染导出单页 PNG** | `eplan_live_render_page(page="/1", output_dir="...", image_width=2000)` | 误传 `output_path` / `width`（未命中参数或退回默认目录） |
| **条件读取原生对象** | `eplan_live_objects_read(kind="function"\|"connection"\|"page"\|"macrobox", ...)` | 漏传必填参数 `kind` |
| **PowerShell 内联 Python** | 使用 `@' ... '@ \| & python -`（here-string 管道）或独立 `.py` 文件 | 在 `python -c "...{...}..."` 直接写花括号触发 PowerShell `ScriptBlock` 解析错 |

### 3. 提速实战建议

1. **优先复用内置只读审计与走廊脚本**：探查页面走廊与校验断点链路时，优先使用 `corridor_inspect` 与 `interruption_audit`，一次返回结构化 JSON，替代多轮临时 C# 探针编译。
2. **写入修改合并为单次脚本**：若需在隔离副本外通过本地宿主执行多页批量改图，尽量将“清理旧节点 + 放置母线/断点 + 平移避让文本”合并入单次脚本与单个 `LockingStep`，减少 `.NET 8 coreclr` 进程冷启动开销。
3. **写前双预检省掉二次重渲**：放断点前先核对偶数配对与 `BP#0 <= 395` / `BP#4 >= 30` 边距，再用 `eplan_generate_connections` + `interruption_audit` 校验通过后一次出图并 `read_file` 目视确认。
