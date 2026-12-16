# dsh-verdict

`dsh-verdict` 为 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 提供候选集
判定工具：对已有候选集逐项判定，并生成可复现的判定档案。默认使用
[TypeSafe](https://docs.typesafe.ai) 的 Jev 服务；插件依赖后端的 `POST /v1/systemone`
协议，也可通过 `.env` 指向自行部署的兼容实现（如
[laya](https://github.com/NandhaKishorM/laya)）。

判定依据是插件预先计算的质量误差、RDBE 与理论同位素包络；模型仅判断这些量在给定条件下
是否可接受。候选来自用户提供的候选表，或根据母离子 m/z 枚举得到的元素组成，
**不由大语言模型生成**。同一化学计算内核还提供 `formula_*` 确定性工具，仅执行计算，不进行判定。

## 环境要求

- **Windows**：当前验证平台。
- **DeepSeek Harness**：DSH 0.2.0-rc.2 及以上。
- **Python 3.11+**：RDKit 为必需依赖；`typesafe-sdk` 与 `pymzML` 为可选依赖。缺少
  `typesafe-sdk` 时退回标准库 HTTP，缺少 `pymzML` 时仅支持峰表 CSV。
- **判定后端**：默认连接 TypeSafe Jev，需要网络与 API key，并可能产生费用；也可配置兼容
  的自建服务。

## 安装

下载或克隆本仓库，并在 DSH 插件面板中将仓库目录添加为本地插件。

Python 依赖安装在本仓库目录的 `.venv` 中。在仓库根目录执行：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

API key 不应写入仓库或 profile，仅用于当前配置的判定后端。以下两种配置方式任选其一：

- **环境变量**：`$env:SYSTEMONE_API_KEY = "<key>"`。DSH 进程也必须能读取该变量，因此应在启动 DSH 的 shell、shell 启动脚本或系统环境变量中设置。
- **`.env` 文件**：执行 `Copy-Item .env.example .env`，并按照 `.env.example` 中的说明填写。

## 工具

| 工具 | 功能 |
|---|---|
| `verdict_doctor` | 诊断运行环境：检查 API key、SDK、RDKit、输出目录可写性与质量精度，并可选地探测后端可达性。仅报告结果，不修改设置 |
| `verdict_preview` | 仅编排请求，不发送、不写入文件；返回将发送的 state 与 questions |
| `verdict_judge` | 执行完整判定流程：整理请求、调用后端、按质量误差排序、保存判定档案并生成报告 |
| `verdict_report` | 从已有的判定档案重新生成报告，不调用后端，也不重新判定 |
| `formula_describe` | 对一个或一批化学式执行确定性计算：Hill 式、各组分的组成、电荷、单同位素质量、平均质量、RDBE 与理论同位素包络 |
| `formula_enumerate` | 根据观测 m/z 与质量精度枚举候选元素组成，给出质量误差、RDBE 与理论同位素包络，并报告实际搜索范围 |

## 配置

配置定义在包内的 `cordis.patch.yml` 中。在 profile 的 `cordis.patch.yml` 中使用
`- id: verdict` 覆盖时，**会整体替换该条目的 `config`**，因此仍需使用的键必须全部写出。

| 键 | 说明 |
|---|---|
| `pythonPath` | Python 解释器路径。默认使用本仓库的 `.venv`；未找到时回退到 `PATH` 中的 `python` |
| `precisionPpm` | 当前部署的质量精度（ppm）。由母离子枚举候选时必填；未设置时枚举拒绝运行。单位分辨率数据不应设置此值 |
| `outputDir` | 输出根目录，默认是调用会话工作区的 `output/dsh-verdict` |

其余配置项（`apiKeyEnv`、`envFile`、`model`、`maxPeaks`、`maxCandidatesPerRequest`、
`maxCandidatesTotal`、`requestTimeoutMs`、`graceMs`）见 `cordis.patch.yml` 中的注释；
设置文件中的 `SYSTEMONE_*` 键见 `.env.example`；两个入口共用参数的说明见各工具的参数定义。

> [!WARNING]
> 判定会将样品派生文本（谱摘要、候选名称与分子式）发送至当前配置的后端，数据是否离开本机取决于所配置的判定后端及其部署方式，默认的 TypeSafe为云端服务。
> 模型输出的是候选判定，不是化合物身份鉴定。

## 许可

本仓库代码采用 MIT 许可证（见 [LICENSE](LICENSE)）。
