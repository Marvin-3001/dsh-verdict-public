# dsh-gate

把一个**已存在的候选集**交给 [TypeSafe](https://docs.typesafe.ai) 的 Jev 模型逐个判定，产出可复现的
判定档案 —— 作为工具提供给 [DeepSeek Harness](https://github.com/deepseek-ai)。

它回答的是谱图分析里通常被跳过的一步：**这个候选该不该信**。判断依据不是模型自己的印象，而是本插件
先算好的数字（质量误差、RDBE、理论同位素包络）；Jev 只判断这些已算好的值在给定情境下是否可接受。

候选有两个来源，且都必须可复现：

- **一个候选表**（CSV，格式见 [使用](#使用)）—— 通常是谱库检索的命中结果；
- **从母离子 m/z 枚举出的元素组成** —— 由本插件计算，适用于没有库命中的情形。

候选绝不会由语言模型产生。设计理由、契约与测试策略见《dsh-gate 设计与实现说明》—— 该文档
**不在本插件仓库内**，位于工作区 `docs/dsh-gate/dsh-gate-设计与实现说明.md`。

## 提供的工具

| 工具 | 作用 | 触网 | 需要 key |
|---|---|---|---|
| `gate_check` | 只体检：key、SDK、端点可达性、输出目录可写性、是否配了质量精度。**从不修复任何设置**。可达性用一次未认证请求探测（不带凭据），`probeEndpoint=false` 可关闭 | 仅此一次探测（可关） | 否 |
| `gate_prepare` | **只整形，不发送、不落盘**：产出 `gate_judge` 会发出的 state 与 questions，以及 token 预算。它**接受但忽略** `outputDir`（只有 `gate_judge` 会把 run 存档） | **否** | **否** |
| `gate_judge` | 主流程：整形 → 调用 Jev → 排序 → 落盘档案 → 渲染报告 | 是 | 是 |
| `gate_read` | 只重读一份已有档案并重新渲染报告（不调用 API、不重新判定） | 否 | 否 |

建议从 `gate_prepare` 开始：它不花钱、不触网、不需要 key，并把整形结果（算了哪些数字、生成了
哪些问题、用了多少预算）完整显示出来。

## 准备清单

| # | 需要什么 | 谁提供 |
|---|---|---|
| 1 | **TypeSafe API key** | 在 [console.typesafe.ai](https://console.typesafe.ai) 申请。没有 key 时除 `gate_judge` 外全部可用 |
| 2 | **Python 3.11+** | 你的环境。只读峰表 CSV 时无需任何第三方包 |
| 3 | **DeepSeek Harness**（`dsh`）以及一个 profile | 你的环境 |
| 4 | 可选：`typesafe-sdk` | 写在 `requirements.txt` 里，按 §2 装。**不装也能用，功能等价** —— 插件退回官方文档化的 HTTP 端点，只用标准库 |
| 5 | 可选：`pymzML` | 同样写在 `requirements.txt` 里。只有直接读 **mzML** 才需要，峰表 CSV 路径零依赖 |

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

再把 `dsh-gate` 加进该 profile `package.json` 的 `dsh.profile.bundles`：

```json
"dsh": { "profile": { "bundles": [ "...", "dsh-gate" ] } }
```

两步都需要：只做前者，依赖链接正确但插件不会被加载；只做后者，`dsh` 启动会报
`cannot resolve profile bundle "dsh-gate"`。**新增 bundle 需要重启 `dsh web` 才生效。**

安装后可先验证组合，不必重启：

```powershell
dsh --profile <profile> --dump-config | Select-String -Pattern 'id: gate' -Context 0,12
```

### 2. Python 环境

依赖版本写在本仓库的 `requirements.txt` 里，它是本插件 `.venv` 在 CPython 3.11.9 / Windows 上
`python -m pip freeze` 的**原样输出**。

**本仓库不含安装脚本：`requirements.txt` 就是全部依赖声明，下面两条命令即全部步骤。**
依赖装在**本仓库目录下的 `.venv`**，因为那正是插件默认去找的解释器（见 §4）。

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

非 Windows 平台：

```bash
python3 -m venv .venv
.venv/bin/python3 -m pip install -r requirements.txt
```

**一律写成 `<解释器> -m pip`，不要用 `.venv\Scripts\pip.exe`，也不要用 `activate`。**
解释器本体按自身所在目录向上找 `pyvenv.cfg`，环境被移动过也照常工作；而 `pip.exe` 与
`activate.bat` 把创建时的绝对路径写死在文件里，环境一旦移动就会失效，且 `pip.exe` 是
**静默失败**（`exit 1`、无任何输出）。

清单里的 `typesafe-sdk` 与 `pymzml` 对插件都是**可选**的——缺包时插件分别退回 HTTP 端点、
或只支持峰表 CSV——但 pip 对 `-r` 是**整体解析**：清单里任一包找不到候选，整条命令都会失败。
"只想装 SDK"就自己挑行装，不要指望 `-r` 装一半。

正因为 `-r` 是整体解析，**退出码不能告诉你"哪部分可用"**，装完请逐个探测：

```powershell
& .\.venv\Scripts\python.exe -c "import typesafe_sdk; print('sdk ok')"
& .\.venv\Scripts\python.exe -c "import pymzml; print('pymzml ok')"
```

任一个报 `ModuleNotFoundError` 插件都仍然可用（分别退回 HTTP 端点、或只支持峰表 CSV），
`gate_check` 也会相应报 warn 而不是 fail。

离线机器用预下载的 wheels：

```powershell
python -m pip download -r requirements.txt -d .\scratch\wheelhouse
& .\.venv\Scripts\python.exe -m pip install --no-index --find-links .\scratch\wheelhouse -r requirements.txt
```

`--no-index` 下 pip 不查索引，只从该目录解析；目录里缺任一版本，整条命令同样会失败。

### 3. 配置 API key

key 不进仓库、不进 profile、不进 bundle patch。两种方式按优先级任选：

**环境变量**（推荐，设置时不落盘）

```powershell
$env:TYPESAFE_API_KEY = "<key>"
```

要让 `dsh web` 也读到它，需在 shell 启动脚本或系统级环境变量中设置。

**`.env` 文件**（已被 `.gitignore` 排除）

```powershell
Copy-Item .env.example .env
```

按 `.env.example` 的说明填写。查找顺序是**进程环境变量优先，其次 `.env`**。

可选覆盖：`TYPESAFE_MODEL` 固定模型版本，`TYPESAFE_BASE_URL` 指向代理或自建网关。

配置完成后运行 `gate_check`。它只报告，不修改任何设置；没有 key 时会说明只有 `gate_judge`
会失败，其余三个工具照常工作。它自己的四个参数（含关闭那次可达性探测的 `probeEndpoint`）见
[参数](#参数)。

### 4. 在 profile 里配置本机路径

bundle 层只提供与机器无关的默认值，每台机器不同的值写在 profile 的 `cordis.patch.yml`：

```yaml
- id: gate
  config:
    pythonPath: <本仓库目录>/.venv/Scripts/python.exe
    precisionPpm: 3          # 仅精确质量数据；单位分辨率数据请勿设置
```

**patch 会整块替换该行的 `config`**：未列出的键不会回落到 bundle 层，而是回落到插件内编译的
默认值。因此应把 bundle 层提供的键一并重述，完整清单见 `cordis.patch.yml`。

| 键 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | 本仓库下的 `.venv`，找不到则退回 PATH 上的 `python` | 装有 SDK 的解释器；**显式给出且路径不存在时装配期直接报错**。自动探测只认本仓库下的 `.venv`（Windows 取 `Scripts/python.exe`，其他平台取 `bin/python3` 或 `bin/python`），都没有才退回 PATH，并记一条说明这条回退的诊断日志 |
| `apiKeyEnv` | `TYPESAFE_API_KEY` | 环境变量**名**，不是 key 本身 |
| `model` | `jev-latest` | 固定版本 ID 更稳定，见"已知限制" |
| `precisionPpm` | 未设 | 该部署的质量精度。**未设时枚举源拒绝运行** |
| `requestTimeoutMs` | `60000` | 单次 Jev 调用上限，毫秒 |
| `maxPeaks` | `20` | state 中的峰数上限 |
| `maxCandidatesPerRequest` | `10` | 单次请求打包的候选数 |
| `maxCandidatesTotal` | `40` | 候选集总上限，超出即截断并在报告中写明 |
| `outputDir` | 调用会话工作区的 `output/dsh-gate`；调用不属于任何会话时不发送该键 | 产物根目录（本插件自己的那一层）。取值顺序与无会话时的行为见[参数](#参数) |
| `graceMs` | `5000` | worker 进程树终止宽限，毫秒 |
| `autoTuneEnv` | `false` | 仅声明意图，未实现：插件不修改你的环境 |

**`precisionPpm` 是前提条件，不是调优项。** 单位分辨率数据（m/z 200 处约 ±0.5 Da）无法约束元素
组成，枚举会产出一个看似完整、实则无意义的候选集，因此插件在未设置该值时拒绝枚举，而不是给出
虚假的完整性。

## 使用

### 输入格式

`source` 接受两种文件，均按**内容**识别，不看扩展名：

| 类型 | 要求 |
|---|---|
| **峰表 CSV** | 首行表头为 `mz,intensity`（也接受 `abundance` 或 `i`），每行一个峰。一份文件即一张谱 |
| **mzML** | 标准 mzML。一份文件是整个 run，因此必须用 `retentionTimeMin` 指定要读的谱；读它需要 `pymzML` |

`hitTable` 接受一个候选表 CSV，列名如下（多余的列会被忽略）：

```
rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,retention_index
1,900,850,50.00,"Example compound",000-00-0,C6H6,78,mainlib,1,100
```

其中 `name` 与 `formula` 为必需列：`formula` 用于计算精确质量、RDBE 与理论同位素包络，缺失时该
候选仍会被保留并标注，但算不出这几项。`probability`、`match`、`reverse_match`、`retention_index`
等列会原样进入 state 供模型参考。

### 命令

```
gate_check

# 先看整形结果（不花钱、不触网）
gate_prepare  source=<峰表 CSV 或 mzML>  hitTable=<候选表 CSV>  precursorMz=300.1234

# 判定，候选来自候选表
gate_judge    source=<峰表 CSV 或 mzML>  hitTable=<候选表 CSV>  precursorMz=300.1234  precisionPpm=3

# 判定，候选从母离子枚举
gate_judge    source=<峰表 CSV>  precursorMz=300.1234  precisionPpm=3

# 重读历史结果
gate_read     resultPath=<...>/output/dsh-gate/results/<run>.result.json
```

### 参数

下表是 `gate_prepare` 与 `gate_judge` **共用**的一组参数（同一份 schema，所以预演接受的正是判定
接受的；两个工具的参数面不会漂移）。其中只有 `source` 是必需的，其余都可省略：

| 参数 | 说明 |
|---|---|
| `source` | **必需。** 输入文件路径：mzML，或 `mz,intensity` 两列的峰表 CSV。按**文件内容**识别，不看扩展名 |
| `hitTable` | 候选来源 A：候选表 CSV。省略则运行候选来源 B（枚举） |
| `precisionPpm` | 质量精度，ppm。枚举源必需；只用 `hitTable` 时可选（不设则不算质量误差、不问质量问题） |
| `precursorMz` | 母离子 m/z，用于计算质量误差。**不从峰表推断**：分子离子无法从峰表可靠识别，错误的参考质量会让一个未被测量的证据驱动一次拒绝 |
| `adduct` | `precursorMz` 对应哪个离子，默认 `[M+H]+`。质量误差只按这**一个**加合物计算并记录；枚举源则固定只枚举 `[M+H]+` |
| `enumerateCandidates` | 强制（`true`）或禁止（`false`）枚举源。默认只在未提供 `hitTable` 时运行 |
| `requireIntegerRdbe` | 只保留 RDBE 为整数的枚举候选（闭壳中性分子）。自由基离子应关闭 |
| `retentionTimeMin` `msLevel` `mode` `windowMin` `mergeTolerance` | mzML 选谱参数；`nearest` / `apex` / `window` 三种模式的含义见参数说明 |
| `maxPeaks` `maxCandidatesTotal` | 预算控制，覆盖配置表里的同名键 |
| `model` | 本次调用用的模型 ID，覆盖配置表的 `model`；响应里回报的版本才是写进档案的那个 |
| `outputDir` | 产物根目录。**`gate_judge` 与 `gate_read` 用它**；**`gate_prepare` 接受但忽略它**（见下）。相对路径按会话工作区解析；取值顺序见下 |

`gate_judge` 另有 `maxCandidatesPerRequest`（单次请求打包的候选数，默认取配置表里的值）；
`gate_read` 的参数是上面表里的 `outputDir`，加上它自己的 `resultPath`（必需）与 `runId`。

`outputDir` 的取值顺序是：**本次调用传入的参数 → 配置里 pin 的值 → 会话工作区的
`output/dsh-gate`**。**没有会话**（例如直接驱动 worker）时这三档都取不到，插件就不发 `outputDir`：
此时 `gate_judge` 由 Python 侧落到 worker 自己的工作目录，`gate_read` 干脆不写报告文件（markdown
仍然照常在返回值里）。正常在会话里调用不会走到这一档。

`gate_check` 的参数自成一套（它只体检、不整形）：

| 参数 | 说明 |
|---|---|
| `precisionPpm` | 只针对本次检查的质量精度，覆盖配置表里的值 |
| `outputDir` | 换一个目录去试写（默认探调用会话工作区的 `output/dsh-gate`） |
| `probeEndpoint` | `false` 则跳过那次未认证可达性探测，整个检查不触网 |
| `model` | 本次检查回报的模型 ID，覆盖配置表里的值 |

**`gate_prepare` 的 `outputDir` 是"接受但忽略"，不是"不需要传"。** 它为了与 `gate_judge` 共用
同一份 schema 而保留这个参数，传进去不会报错、也不会写任何文件——预演落盘的工具是 `gate_judge`
（见"产物"）。想要一份能留证的整形结果，就跑 `gate_judge`，之后可用 `gate_read` 重出报告。

行为约定：

- **没有候选就不判定。** 既未提供 `hitTable`、又无法从母离子枚举时，插件报错，不凭空产生候选。
- **候选集截断会写进报告。** 超出 `maxCandidatesTotal` 时按质量误差由近到远保留，丢弃数量写入
  快照与报告。
- **候选数超出 `maxCandidatesPerRequest` 时分多次请求。** 每次请求携带同一份谱，每个候选恰好
  被问一次。
- **完整峰表不进入 state。** 数千峰的谱远超请求预算；state 只放最强的 N 个峰并归一化到基峰，
  同时说明峰的总数。
- **同位素证据只在可站得住时给出。** 观测包络只能在**前体离子**（MS1 / EI）上测：它从峰表中母离子
  m/z 处的那个峰测量（容差 0.02 Da），且该峰必须达到基峰的 1%。达不到就不给读数、不问同位素问题，
  并在警告中说明原因与实测百分比。**MS2 及更高（产物离子谱）一律不给同位素读数**——那里的每个峰
  都是带自己元素组成的碎片，与前体的同位素包络相比是范畴错误，会对每个候选都产生不匹配；文件没写
  级数而峰形又像产物离子谱时，只附一条提示（`caveat`）要你显式传 `msLevel=2`，不替你做判断。
  EI 数据通常没有母离子峰，此时判定依赖质量误差与谱图本身。

### 产物

默认落在调用会话工作区的 `output/dsh-gate/` 下，按 run 编号命名。
统一布局下**没有多出来的一层插件名**：`outputDir` 就是下面这张表的根。要在 profile 里固定它时，
**写到插件这一层**（`<某个目录>/output/dsh-gate`）。

| 产物 | 路径（相对 `output/dsh-gate/`） | 作用 |
|---|---|---|
| state 原文 | `states/<run>-p1.state.json` | 解释与复现判定结果的唯一依据 |
| 实际发出的 questions | `questions/<run>-p1.questions.json` | 同上 |
| 结构化判定结果 | `results/<run>.result.json` | 报告的渲染来源 |
| 原始响应（含模型版本） | `raw/<run>.response.json` | 确认 `confidence` 出自哪个模型版本 |
| 报告 | `reports/<run>.report.md` | 人 / agent 可读 |
| 参数快照 | `logs/<run>.snapshot.json` | 精度、上限、加合物、候选来源、分片数、截断数 |

清单一律**逐片**列出：state 与 questions 是按请求分片写的，单次请求的 run 也带 `-p1`，
多分片时另有 `-p2`、`-p3`。报告 §7 与工具返回的 `paths` 用的就是这些文件名，
逐片留证、照着取文件都能对上。

报告顶部有一段固定位置的行为约束声明，其内容是对读者（通常是 agent）的约束：

> `verdict`、`confidence`、`reject_reason` 三个字段必须原文保留，不得改写、不得合并、不得提升
> 确定性。`unjudged` 必须原样说明为"未判定"。引用候选时必须一并说明其 `source`。
> 报告中不会出现候选集之外的化合物身份。

判定表按 `|mass_error_ppm|` 升序排列，不是按 `confidence`：后者是模型对自己判断的确定程度，
不是候选为真的概率。

## 已知限制

- **无二级质谱的 MS1 数据给不出识别。** 高分辨 MS1 谱能枚举出一组候选，判定也可能保留其中几个而
  **没有赢家**：它把可能性收敛成一个列表，不给出身份。识别需要 MS2 或库命中。
- **库命中这条路是有效的。** 一份按分子式合并过的候选表会被判定收敛到少数几个，其余多以
  `mass_out_of_tolerance` 被拒绝。
- **EI 数据没有同位素证据。** 单同位素峰无法从峰表识别（基峰常为碎片），因此不测量、不提问；
  此时判定依赖质量误差与谱图本身。
- **Jev 只接受文本，且请求有 token 上限。** 上游的约束是单次请求 64k，其中 `state` 加最长单个
  问题不超过 32k；本插件把这条预算**守在 30000**（`shaping.STATE_BUDGET_TOKENS`），超限即拒绝
  发送并报出 `budget_tokens`，而不是发出一个必然被 API 拒绝的请求。原始质谱无法直接进入请求，
  必须先整形：这是本插件所有"只回传有界摘要"约定的来源。
- **不做绘图与图谱识别。** 与"仅文本输入"不兼容。
- **不替代任何确定性环节。** 文件格式识别、单位换算、谱图读取的正确性由产生这些文件的工具负责。
- **不验证候选表本身是否正确。** 本插件判断的是给定谱图与给定候选的相容性；如果产生候选表的检索
  用了错误的档位（例如用高分辨 MS/MS 档检索标称质量 EI 谱），候选表本身就不成立，而本插件无从
  得知这一点 —— 那属于产生候选表的那一步。
- **不读厂商原始数据**（`.d`、`.raw`）。图像、PDF、自由文本一律声明式拒绝并说明它是什么 ——
  部分解析会产出一张并非仪器实测的谱图，而下游无从分辨。
- **候选表中没有分子式的行会被保留并标注。** 此类候选算不出精确质量、RDBE 与理论同位素；丢弃它
  等于在不说明的情况下缩小候选集。
- **枚举源的候选集偏宽。** 元素上下限默认宽松，会出现化学上不太可能的组成。这是刻意的取舍：
  过紧会静默丢掉真解。需要收窄可修改 `chemistry.DEFAULT_BOUNDS`。
- **模型别名会漂移。** `jev-latest` 随新版本移动，同一批数据在不同时间可能得到不同判定。按某个
  版本调过阈值后应固定版本 ID；每次响应的 `model` 字段都会写入档案。
- **判定指令与选项标签使用英文。** 官方说明英文准确率最高，CJK 可用但不等同；中文化合物名只作为
  数据字段出现。

## 开发与测试

```powershell
# Python：判定层、整形层、数字层、候选来源、失败契约（239 项）
& .\.venv\Scripts\python.exe -m unittest discover -s tests/python -p "test_*.py" -t .

# Node：插件层，使用注入的 spawn 与桩 bridge，不启动 Python、不触网（27 项）
node tests/node/plugin.test.mjs
```

需要 API key 的验收不在测试套件内（有费用且依赖模型版本），运行方式：

```powershell
$env:DSH_GATE_SAMPLE = '<峰表 CSV 或 mzML>'
cd python
python -m gate_bridge.acceptance
```

它执行四项检查：**注入控制**、**精度扰动曲线**（1/3/10/30/50 ppm 下的判定与 confidence）、
**单变量归因**、**重复性**。`node tests/acceptance.mjs` 是同一实现的转发入口；在受限沙箱中
Node 无法以管道方式启动子进程，此时应使用上面的 Python 入口。

**修改插件代码后，当前会话中已在运行的 Python worker 仍会执行旧代码**，需清理该进程或重启
`dsh web`。

## 许可与合规

本仓库代码以 MIT 许可发布（见 [LICENSE](LICENSE)）。

- 不要提交 `.env`、API key 或任何判定档案：档案包含实测谱图与候选名称。`.gitignore` 已排除
  `.env`、`.venv/`、`node_modules/`、`scratch/`。
- 本插件不包含任何 NIST 文件或由库导出的数据；候选来自使用者在自己的环境中生成的候选表。
- 判定会把样品派生文本（谱摘要、候选名称与分子式）发往 TypeSafe API。是否允许取决于使用者的
  数据合规要求。
