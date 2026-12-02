---
name: eplan-engineering
description: "规划、执行和验收 EPLAN 电气工程。结合 A4/自定义标准制图、R01 Excel 工程资料门禁、Data Portal 精确查号与安全部件库合并规范，直接协同本机 eplan MCP Server 驱动 EPLAN Electric P8 (2.9.3 / 2025 / 2027) 完成隔离副本出图、C# API 脚本执行、独立回读、PDF 审图与发布验收。"
---

# EPLAN 工程工作流

先确定本次交付范围、目标 EPLAN 构建、现有图纸体系及可写副本。项目或企业已确认的覆盖规则（包括 A3/A4 图框、客户编号与页段标准）优先于本技能的参考规范。局部修订沿用现有项目的结构代号、页段、编号、图框和已批准部件。可从 [制图覆盖模板](templates/project-standard-overrides.example.json) 提取适用项。

| 任务 | 入口 | 判定依据 |
| --- | --- | --- |
| 约定图面、线号、布局和配线 | [A4 制图与配线](references/01-drawing-standards.md) | 已审批图纸或同功能样页、项目规则、负载与环境条件 |
| 收集和预检工程资料 | [R01 输入表](references/02-excel-intake-schema.md) | 正式记录、跨表引用闭合、原厂资料与采购型号 |
| 精确查号、选宏、增量入库 | [Data Portal 与部件库](references/03-dataportal-sync.md) | 精确型号与变体、真 2D、库和资源校验、备份 |
| 原生出图、审图和交付 | [原生工程与验收](references/04-native-workflow-and-qa.md) · [API 实战手册](references/05-eplan-api-playbook.md) | 宿主能力、代表回路、独立 API 回读和 PDF 视觉验收 |
| 驱动本地 EPLAN MCP 执行 | [EPLAN MCP 协同桥接](references/07-eplan-mcp-bridge.md) | `eplan_live_*`、`eplan_script_run`、隔离副本与回读验证 |

## 本机 EPLAN MCP 协同与环境约定

1. **专用 Python 解释器**：运行 `scripts/` 下所有工具时，统一使用 `%APPDATA%\eplan-skill\.venv\Scripts\python.exe`（PowerShell 用 `"$env:APPDATA\eplan-skill\.venv\Scripts\python.exe"`，已预装 `openpyxl` 与 `pymupdf`）。
2. **本机默认版本与 API 核实**：本机默认配置为 **EPLAN Electric P8 2027.0.3**（`.NET 8 / coreclr`、`.alk/.adb` 部件库，见 `%APPDATA%\eplan-skill\config.local.json`），与 [API 实战手册](references/05-eplan-api-playbook.md) 的实测基线完全一致，并原生支持 `.NET 8` 热编译可卸载 `eplan_script_run`；对不熟悉的 Action 或 API 签名，仍先通过 `eplan_action_describe` / `eplan_api_describe` 核实。
3. **统一经由 `eplan` MCP 在隔离副本执行**：不要另起炉灶编译独立 C# 宿主，也不要直接修改生产工程。实时建页、放符号、连线及跑 C# API 统一通过 `eplan` MCP 的 `eplan_scratch_project_create` + `eplan_live_*` / `eplan_script_run`（遵循 `compile_only` → `dry_run` → 隔离实跑）落地；走公共母线或大量布局前可先调 `eplan_script_run(script="corridor_inspect")` 摸清走廊坐标，改完断点后必调 `eplan_script_run(script="interruption_audit")` 校验成对闭环与页边安全边距（详见 [EPLAN MCP 协同桥接](references/07-eplan-mcp-bridge.md)）。

## 执行顺序

1. 从已批准样页或现有规则确定回路类型、输入字段、页段和期望交付。先用静态预检定位缺件。缺图、针脚或实物尺寸时，在缺口清单记下资料和受影响的页。
2. 用 R01 正式行和原厂资料核对订货号。门户查号报告留存精确候选、门户区和 2D 证据。多候选依照目标变体和已确认资料选择。
3. 在已获授权的库或工程副本中，按功能样页先完成代表回路。核查连接、真 2D、动态部件属性和 PDF，再扩展批次。按具体项目的负载和环境核定选型。
4. 独立回读原生对象、尺寸、连接与报表，再按交付范围检查 PDF 和存档。记录版本、输入、文件哈希、检查结果与待办。历史证据注明对应版本。

## 运行脚本与项目配置

使用 Python 3.10+。Excel 相关命令依赖 `openpyxl`，可用 `python -m pip install openpyxl` 安装。PDF 自动分析可使用 PyMuPDF。下表使用从技能根目录出发的脚本路径。在项目目录运行时，使用已安装脚本的完整路径，工作目录保持在本项目。按需把 [本地配置模板](config/eplan-skill.config.example.json) 另存为项目的 `.eplan-skill.local.json`。环境变量可覆盖配置字段，CLI 参数优先。未指定 Data Portal 区域时使用中国区 `cn`。查看 [配置优先级与本机同步](references/06-config-and-sync.md)。

| 脚本 | 示例 |
| --- | --- |
| [生成工程输入表](scripts/generate_intake_template.py) | `python scripts/generate_intake_template.py --output intake.xlsx` |
| [只读预检工程输入表](scripts/inspect_intake.py) | `python scripts/inspect_intake.py --workbook intake.xlsx --strict --output intake-report.json` |
| [公开精确查号](scripts/partscheck_match.py) | `python scripts/partscheck_match.py --model 6GK5008-0BA10-1AB2 --brand SIE --region global --check-2d` |
| [本机环境预检](scripts/preflight_env.py) | `python scripts/preflight_env.py --eplan-version auto` |
| [静态发布核验](scripts/inspect_release.py) | `python scripts/inspect_release.py --release-dir release --archive release.zip` |
| [开源分享前检查](scripts/privacy_audit.py) | `python scripts/privacy_audit.py --root .` |

公开查号脚本将查询所需的订货号和品牌发往所选区域的 Data Portal 公开接口。认证下载、写库、工程编辑、备份恢复和原生 API 操作依赖使用方已授权的宿主、正版许可和独立备份或目标副本。随附的环境与发布检查脚本提供静态证据。
