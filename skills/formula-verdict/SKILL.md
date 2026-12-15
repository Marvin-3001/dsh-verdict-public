---
name: formula-verdict
description: Describe formulas, enumerate elemental compositions and judge candidates with this plugin's tools under an explicit execution tier — T1 formula_describe / formula_enumerate / verdict_preview / verdict_judge, T2 scripts in this plugin's own Python venv, T3 a missing package installed only after the user approves. Load before formula_* or verdict_*, or when turning a hit table or peak table into a verdict.
---

<!-- tier-preamble:begin -->
## 执行层级（三个插件共用同一份，逐字相同）

- **T1 保守**：只用插件工具，不写代码。派生数值（RSD、比值、聚类、峰面积）一律不做。
- **T2 就地**：用本插件自带 venv 写脚本；脚本与派生产物放工作区里新建的目录
  （如 `work/<批次>/`），不要放进 `output/`（那是插件产物的根）。
  不安装任何东西、不联网、不新建 venv。
- **T3 提权**：缺库时先说明包名/用途/落点，等用户批准；装到工作区的隔离目录，**绝不改进插件 venv**。

定层：用户点名就用；没说从 T1 开始。第一次遇到 T1 做不到的事，停下来问一句"按 T2 继续吗"。
只升不降。报告第一段写：层级、数据清单、调用序列（工具名 + 关键参数）。

升级到 T3 之前必须停：说明缺什么、为什么需要、装到哪；批准前不要重试 `pip`，也不要换包试探。
<!-- tier-preamble:end -->

## 本插件：公式与判定

本 skill 只约束本插件的工具；用户或项目另有约定时，以它们的为准。

**T1 能做**：`formula_describe` 描述公式 → `formula_enumerate` 枚举候选（**先给 `bounds`**，见下）→ `verdict_preview` 本地整形预览（不发请求）→ `verdict_judge` 交给配置的判定后端（System One 协议；默认托管 Jev，也可自建）判定。
**枚举前**：每次都传 `bounds`；小分子 ESI 先收紧到 C/H/N/O/P/S 并加 `requireIntegerRdbe`。默认元素集含 F/Cl/Na/Si，m/z 300 以上就可能撞 5,000,000，即使不撞也会给假候选。
**先定加合物**：默认 `[M+H]+` 只对质子化峰成立；同谱差 21.98 的峰对按 `[M+Na]+`；`[M]+`、`[M+NH4]+`、`[M+K]+`、`[M-H]-` 按需。二聚不在工具里，遇到时先换算中性质量并在报告里写清。
**候选闭集**：`formula_enumerate` 返回的候选要么全列（完整表见 CSV），要么在报告里写清筛除规则（例如排除 P/Si 的理由）；不得只留看起来合理的几条。
输入：mzML 或两列 `mz,intensity` CSV；候选表 CSV 需要 `name`、`formula` 两列。多列峰表不是两列峰表，先投影出 `mz,intensity` 再传。

**T2 环境**：解释器 = 本插件自带 venv（`<插件目录>/.venv/Scripts/python.exe`）。
找插件目录：`cordis_inspect_query(host, Config, listConfigs, {"name": "dsh-verdict"})` → 取 `entries[].id` → **仍用 `listConfigs`**，传 `{"entry": "<id>"}` → `packageDir`。
第一次只返回 `id/status`，不带 `packageDir`；`status: absent` 也要查第二次；**Config provider 没有 `getConfig`**。拿不到就停下来问用户，别用 checkout 路径代替。
可用库：numpy、pymzml、rdkit。

**产物**：`enumerations/*.csv`、`results/<run>.result.json`、报告。
判定必须原文保留 `verdict` / `confidence` / `reject_reason`，不得改写、不得提升确定性。

**不做**：结构鉴定；不产生候选（候选来自候选表或枚举）；不重算模型给的数字。
