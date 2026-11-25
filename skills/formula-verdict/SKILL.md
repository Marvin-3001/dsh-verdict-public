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

**T1 能做**：`formula_describe` 描述公式 → `formula_enumerate` 枚举候选（**先给 `bounds`**，默认元素集在高质量处会撞访问预算）→ `verdict_preview` 免费预览 → `verdict_judge` 付费判定（**先问用户**）。
输入：mzML 或两列 `mz,intensity` CSV；候选表 CSV 需要 `name`、`formula` 两列。多列峰表不是两列峰表，先投影出 `mz,intensity` 再传。

**T2 环境**：解释器 = 本插件自带 venv（`<插件目录>/.venv/Scripts/python.exe`）。
找插件目录：`cordis_inspect_query(host, Config, listConfigs, {"name": "dsh-verdict"})` → 取目录里那条 `id` → 再查 `{entry: id}` → `packageDir`。
可用库：numpy、pymzml、rdkit。

**产物**：`enumerations/*.csv`、`results/<run>.result.json`、报告。
判定必须原文保留 `verdict` / `confidence` / `reject_reason`，不得改写、不得提升确定性。

**不做**：结构鉴定；不产生候选（候选来自候选表或枚举）；不重算模型给的数字。
