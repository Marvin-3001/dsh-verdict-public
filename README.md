# dsh-verdict

把一个**已存在的候选集**交给 [TypeSafe](https://docs.typesafe.ai) 的 Jev 模型逐个判定，产出可复现的
判定档案 —— 作为工具提供给 [DeepSeek Harness](https://github.com/deepseek-ai)。

它回答的是谱图分析里通常被跳过的一步：**这个候选该不该信**。判断依据不是模型自己的印象，而是本插件
先算好的数字（质量误差、RDBE、理论同位素包络）；Jev 只判断这些已算好的值在给定情境下是否可接受。

同一个化学内核还提供**两族工具**：`verdict_*` 是判定链（会改变结论），`formula_*` 是确定性事实
（只算，不判定）。后者不需要 key、不触网、不调模型：

- **正向** `formula_describe`：一个式子（或一批式子）→ 组成、单同位素质量、平均质量、净电荷、RDBE、理论同位素；
- **反向** `formula_enumerate`：一个观测 m/z 加一个质量精度 → 可能的元素组成、每个组成的质量误差与同位素。

它们与判定路径用的是同一份常量与同一组函数，所以这里报出的质量就是候选被判定时用的质量。

候选有两个来源，且都必须可复现：

- **一个候选表**（CSV，列名见[支持哪些输入](#支持哪些输入)）—— 通常是谱库检索的命中结果；
- **从母离子 m/z 枚举出的元素组成** —— 由本插件计算，适用于没有库命中的情形。

候选绝不会由语言模型产生。

## 提供的工具

| 工具 | 作用 | 触网 | 需要 key |
|---|---|---|---|
| `verdict_doctor` | **排障体检**：key、SDK、化学工具箱（RDKit）、输出目录可写性、是否配了质量精度；可达性用一次未认证请求探测（`probeEndpoint=false` 可关）。**从不修复任何设置**。**调用失败时用它，不是每次必跑** | 仅此一次探测（可关） | 否 |
| `verdict_preview` | **免费入口**：只整形，不发送、不落盘；产出 `verdict_judge` 会发出的 state 与 questions，以及 token 预算。它**接受但忽略** `outputDir`（只有 `verdict_judge` 会把 run 存档） | **否** | **否** |
| `verdict_judge` | **付费**主流程：整形 → 调用 Jev → 排序 → 落盘档案 → 渲染报告。先跑 `verdict_preview` 看它要发什么 | 是 | 是 |
| `verdict_report` | 只重读一份已有档案并重新渲染报告（不调用 API、不重新判定） | 否 | 否 |
| `formula_describe` | 式子（可批量，上限 20）→ Hill 式、逐组分组成、净电荷、中性/离子单同位素质量（按 IUPAC 取最丰同位素）、平均质量、RDBE（不可定义时缺席并说明）、理论同位素包络（M+1/M+2 的绝对概率与相对 M+0 的比值，以及更轻同位素产生的 M−2/M，如 Fe） | 否 | 否 |
| `formula_enumerate` | 观测 m/z + 质量精度（+ 加合物、元素范围）→ 候选组成、质量误差、RDBE、理论同位素，并报出实际搜索的范围与各过滤器的计数 | 否 | 否 |

推荐路径：先跑 `verdict_preview`（免费、不触网）看整形；要算质量或组成用 `formula_describe` /
`formula_enumerate`（也免费）。`verdict_judge` 会真发请求、可能计费；`verdict_doctor` 只在调用失败时用。

## 正向与反向入口

`formula_describe` 的参数是 `formula`（一个）**或** `formulas`（一批，上限 20），外加可选的 `adduct`：

```text
formula_describe formula=C9H8O4
formula_describe formulas=["C2H6O.H2O","[C13H26NO2]+","Ca(OH)2","Tc"]
formula_describe formula=C2H6O adduct=[M+H]+
```

- 元素表来自 RDKit：`Ca(OH)2` 能解析并给出 `CaH2O2`；`Tc`（没有天然同位素）按名拒绝。括号、多组分、
  电荷都认。
- 式子里的电荷是**离子的净电荷**；给了 `adduct` 就按加合物算 `ionMass`，而式子自身不得再带电荷——
  两处都给且矛盾会报 `ADDUCT_ON_CHARGED_FORMULA`，不会替调用方选一个。
- 批次里一个式子被拒不会影响其它式子，顶层 `status` 取最差的那个；摘要表（含 `findings`、M+1/M+2）
  落 `<outputDir>/formulas/<时间戳>-<ns>.csv`。**完整同位素包络（含 M−2）在结果的 `isotopeEnvelope`
  里**，不在 CSV 中。
- RDBE 只在有定义的元素集上计算（C、H、N、O、S、P、Si 与卤素）；含金属的式子**不猜**，返回缺席并
  写明原因。P 按三价计，这条约定写在结果的 `rdbeConvention` 里。

`formula_enumerate` 的参数是 `precursorMz`（必需）、`precisionPpm`（缺省用部署配置）、`adduct`（缺省
`[M+H]+`）、`bounds`、`requireIntegerRdbe`、`limit`（默认 20）与 `outputDir`：

```text
formula_enumerate precursorMz=300.1234 precisionPpm=5 bounds={"C":[1,40],"H":[0,80],"N":[0,8],"O":[0,12],"P":[0,2],"S":[0,2],"F":[0,0],"Cl":[0,0],"Br":[0,0],"I":[0,0],"Si":[0,0],"Na":[0,0]}
```

- `bounds` 是**叠加**在内置范围上的：没提到的元素保持默认，`[0,0]` 才是排除。所以想只搜
  CHNOPS，必须把卤素、Si、Na 显式写成 `[0,0]`（上例就是）；只写六个元素会让其余元素保持默认，
  5 ppm、338 Da 这个量级通常会耗尽预算并拒绝。范围会原样记进 `derivation`，因为一个过窄的范围
  会静默删掉真实组成。
- 搜索有访问预算：搜不完就拒绝并说明"这是没搜完，不是没有组成"；预算由元素范围决定，不是容差。
- 组成里含 RDBE 不可定义的元素时，该组成仍然列出、`rdbe` 缺席——工具给出的是"范围内有哪些组成"，
  不是通过可信性过滤的候选集。判定路径的默认相反：它把这类组成丢掉并计数。
- 候选表（M+1/M+2、`rdbe_unsupported`）落 `<outputDir>/enumerations/<时间戳>-<ns>.csv`；
  **候选的完整包络（含 M−2）目前只有 `formula_describe` 提供**，见"已知限制"。

## 准备清单

| # | 需要什么 | 谁提供 |
|---|---|---|
| 1 | **TypeSafe API key** | 在 [console.typesafe.ai](https://console.typesafe.ai) 申请。没有 key 时除 `verdict_judge` 外全部可用 |
| 2 | **Python 3.11+** | 你的环境 |
| 3 | **RDKit（必需）** | 在 `requirements.txt` 里。周期表、同位素质量/丰度与原子量都来自它；缺了它 `verdict_doctor` 报 fail，化学入口报 `TOOLKIT_UNAVAILABLE`，不会退回一份手写表 |
| 4 | **DeepSeek Harness**（`dsh`）以及一个 profile | 你的环境 |
| 5 | 可选：`typesafe-sdk`、`pymzML` | 都写在 `requirements.txt` 里。不装 SDK 就退回官方文档化的 HTTP 端点（只用标准库）；不装 `pymzML` 就只支持峰表 CSV |

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

再把 `dsh-verdict` 加进该 profile `package.json` 的 `dsh.profile.bundles`：

```json
"dsh": { "profile": { "bundles": [ "...", "dsh-verdict" ] } }
```

两步都需要：只做前者，依赖链接正确但插件不会被加载；只做后者，`dsh` 启动会报
`cannot resolve profile bundle "dsh-verdict"`。**新增 bundle 需要重启 `dsh web` 才生效。**

安装后可先验证组合，不必重启：

```powershell
dsh --profile <profile> --dump-config | Select-String -Pattern 'id: verdict' -Context 0,12
```

本插件**不发布到 npm，只以 git 仓库分发**（`package.json` 里是 `"private": true`）：
clone 这个仓库，按上面的命令把它 `add` 进 profile 即可。

### 2. Python 环境

`requirements.txt` 是本插件的全部依赖声明。依赖装在**本仓库目录下的 `.venv`**，因为那正是插件
默认去找的解释器（见 §4）。

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

非 Windows 平台：

```bash
python3 -m venv .venv
.venv/bin/python3 -m pip install -r requirements.txt
```

清单里 `typesafe-sdk` 与 `pymzML` 都是**可选**的：缺 SDK 退回官方文档化的 HTTP 端点，缺 `pymzML`
只支持峰表 CSV。但 pip 对 `-r` 是**整体解析**，清单里任一包找不到候选、整条命令都会失败。

装完逐个确认：

```powershell
& .\.venv\Scripts\python.exe -c "import typesafe_sdk; print('sdk ok')"
& .\.venv\Scripts\python.exe -c "import pymzml; print('pymzml ok')"
```

任一个报 `ModuleNotFoundError` 插件仍可用（分别退回 HTTP 端点、或只支持峰表 CSV），`verdict_doctor`
会相应报 warn 而不是 fail。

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

按 `.env.example` 的说明填写。查找顺序（两侧一致，从高到低）：

**工具参数 > 进程环境变量 > `.env` > profile 的配置 / 插件内编译默认值**

其中 `.env` 里出现的键**不会被 profile 的值盖住**——这正是"改一个文件就换后端"的依据。
`SYSTEMONE_*` 是正式键名；旧写法 `TYPESAFE_MODEL` / `TYPESAFE_BASE_URL` / `TYPESAFE_API_KEY`
仍然会被读取，不必立刻改。

配置完成后运行 `verdict_doctor`。它只报告，不修改任何设置；没有 key 时会说明只有 `verdict_judge`
会失败，其余五个工具照常工作。报告里的 `model_source` / `base_url_source` / `api_key_source`
三个字段会写明每个值是**从哪一层**来的——切换后先看这三个字段，不要只看自己设没设。

**切换判定后端（托管 Jev ↔ 自建 Jev 兼容服务）**：见下文
[切换判定后端](#切换判定后端托管-jev--自建-system-one-服务)。

### 4. 在 profile 里配置本机路径

bundle 层只提供与机器无关的默认值，每台机器不同的值写在 profile 的 `cordis.patch.yml`：

```yaml
- id: verdict
  config:
    pythonPath: <本仓库目录>/.venv/Scripts/python.exe
    precisionPpm: 3          # 仅精确质量数据；单位分辨率数据请勿设置
```

**patch 会整块替换该行的 `config`**：未列出的键不会回落到 bundle 层，而是回落到插件内编译的
默认值。因此应把 bundle 层提供的键一并重述，完整清单见 `cordis.patch.yml`。

| 键 | 默认 | 说明 |
|---|---|---|
| `pythonPath` | 本仓库下的 `.venv`，找不到则退回 PATH 上的 `python` | 装有 SDK 的解释器；**显式给出且路径不存在时装配期直接报错**。自动探测只认本仓库下的 `.venv`（Windows 取 `Scripts/python.exe`，其他平台取 `bin/python3` 或 `bin/python`），都没有才退回 PATH，并记一条诊断日志 |
| `apiKeyEnv` | `SYSTEMONE_API_KEY` | 环境变量**名**，不是 key 本身。它的旧写法 `TYPESAFE_API_KEY` 仍是回退名 |
| `envFile` | 本仓库下的 `.env` | 要读的设置文件路径。只在想用非默认文件时设置 |
| `model` | 未设 | 固定版本 ID 更稳定，见"已知限制"。**设置文件里写了 `SYSTEMONE_MODEL` 时此项不再生效**（文件优先） |
| `precisionPpm` | 未设 | 该部署的质量精度。**未设时枚举源拒绝运行** |
| `requestTimeoutMs` | `60000` | 整次判定的上限，毫秒；设置文件里的 `SYSTEMONE_RUN_TIMEOUT_MS` 优先 |
| `maxPeaks` | `20` | state 中的峰数上限；设置文件里的 `SYSTEMONE_MAX_PEAKS` 优先 |
| `maxCandidatesPerRequest` | `10` | 单次请求打包的候选数；设置文件里的 `SYSTEMONE_MAX_CANDIDATES_PER_REQUEST` 优先 |
| `maxCandidatesTotal` | `40` | 候选集总上限，超出即截断并在报告中写明；设置文件里的 `SYSTEMONE_MAX_CANDIDATES_TOTAL` 优先 |
| `outputDir` | 调用会话工作区的 `output/dsh-verdict`；调用不属于任何会话时不发送该键 | 产物根目录（本插件自己的那一层） |
| `graceMs` | `5000` | worker 进程树终止宽限，毫秒 |
| `autoTuneEnv` | `false` | 仅声明意图，未实现：插件不修改你的环境 |

**`precisionPpm` 是前提条件，不是调优项。** 单位分辨率数据（m/z 200 处约 ±0.5 Da）无法约束元素
组成，枚举会产出一个看似完整、实则无意义的候选集，因此插件在未设置该值时拒绝枚举，而不是给出
虚假的完整性。

## 切换判定后端（托管 Jev ↔ 自建 System One 服务）

本插件只要求后端说 **`POST /v1/systemone`** 这条协议（根级 `model`/`answers`/`usage`，每条
answer 带 `type` 与 `choice`/`noul`/`score`）。托管 Jev 与自建的
[laya](https://github.com/NandhaKishorM/laya) `laya-serve` 都满足它，因此换后端**只需要换一个
文件**：

```powershell
# dsh-verdict/.env.jev  —— 托管
#   SYSTEMONE_BASE_URL=https://api.typesafe.ai
#   SYSTEMONE_MODEL=jev-latest
#   SYSTEMONE_API_KEY=<托管 key>
#   SYSTEMONE_TIMEOUT_MS=60000
#   SYSTEMONE_RUN_TIMEOUT_MS=600000
#   SYSTEMONE_MAX_CANDIDATES_PER_REQUEST=10
# dsh-verdict/.env.laya —— 自建（示例端口 8181）
#   SYSTEMONE_BASE_URL=http://127.0.0.1:8181
#   SYSTEMONE_MODEL=english
#   SYSTEMONE_API_KEY=<与该服务启动时的 LAYA_API_KEY 逐字一致>
#   SYSTEMONE_TIMEOUT_MS=300000
#   SYSTEMONE_RUN_TIMEOUT_MS=1800000
#   SYSTEMONE_MAX_CANDIDATES_PER_REQUEST=3

Copy-Item .env.laya .env      # 切到自建
Copy-Item .env.jev  .env      # 切回托管
```

`.env` 与所有 `.env.*` 都在 `.gitignore` 里，所以两份文件都不会进版本库，切换也不会在
`git status` 里留下任何痕迹。**profile 一行都不用改**（设置文件优先于 profile）。

改完 `.env` 后：`base_url` / `model` / key 三项在**下一次工具调用**就生效（worker 每次调用现起），
只有 `SYSTEMONE_RUN_TIMEOUT_MS` 这类 Node 侧的上限要**重启 DSH** 才生效。

自建后端第一次接入前，按顺序验三件事，**不要只看"我设了变量"**：

1. `verdict_doctor` —— `base_url` / `model` 已翻转，且 `model_source` / `base_url_source` 指到你期待的层；
2. `verdict_preview <样本>` —— 不联网，确认问题数与候选数合预期（每候选 3 个问题，加上 2 个全局问题）；
3. `verdict_judge <样本>` —— 档案 `result.json` 里的 `model` 是**后端自报**的名字；同时该后端自己的
   日志里出现一条 `POST /v1/systemone`。



## 支持哪些输入

`source` 接受两种文件，均按**内容**识别，不看扩展名：

| 类型 | 要求 |
|---|---|
| **峰表 CSV** | 首行表头为 `mz,intensity`（也接受 `abundance` 或 `i`），每行一个峰。一份文件即一张谱 |
| **mzML** | 标准 mzML。一份文件是整个 run，因此必须用 `retentionTimeMin` 指定要读的谱；读它需要 `pymzML`。读的是文件里记录的峰表，**不做质心化**：profile 数据请在转换时做 peak picking |

`hitTable` 接受一个候选表 CSV，列名如下（多余的列会被忽略）：

```
rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,retention_index
1,900,850,50.00,"Example compound",000-00-0,C6H6,78,mainlib,1,100
```

其中 `name` 与 `formula` 为必需列：`formula` 用于计算精确质量、RDBE 与理论同位素包络，缺失时该
候选仍会被保留并标注，但算不出这几项。`probability`、`match`、`reverse_match`、`retention_index`
等列会原样进入 state 供模型参考。

## 使用

### 命令

```
verdict_doctor

# 先看整形结果（不花钱、不触网）
verdict_preview  source=<峰表 CSV 或 mzML>  hitTable=<候选表 CSV>  precursorMz=300.1234

# 判定，候选来自候选表
verdict_judge    source=<峰表 CSV 或 mzML>  hitTable=<候选表 CSV>  precursorMz=300.1234  precisionPpm=3

# 判定，候选从母离子枚举
verdict_judge    source=<峰表 CSV>  precursorMz=300.1234  precisionPpm=3
```

重读一份已有档案用 `verdict_report resultPath=<...>/output/dsh-verdict/results/<run>.result.json`。

### 参数

下表是 `verdict_preview` 与 `verdict_judge` **共用**的一组参数（同一份 schema，两个工具的参数面不会
漂移）。其中只有 `source` 是必需的，其余都可省略：

| 参数 | 说明 |
|---|---|
| `source` | **必需。** 输入文件路径：mzML，或 `mz,intensity` 两列的峰表 CSV。按**文件内容**识别，不看扩展名 |
| `hitTable` | 候选来源 A：候选表 CSV。省略则运行候选来源 B（枚举） |
| `precisionPpm` | 质量精度，ppm。枚举源必需；只用 `hitTable` 时可选（不设则不算质量误差、不问质量问题） |
| `precursorMz` | 母离子 m/z，用于计算质量误差。**不从峰表推断**：分子离子无法从峰表可靠识别，错误的参考质量会让一个未被测量的证据驱动一次拒绝 |
| `adduct` | `precursorMz` 对应哪个离子，默认 `[M+H]+`；可取 `[M]+`、`[M+H]+`、`[M+Na]+`、`[M+NH4]+`、`[M+K]+`、`[M-H]-`。质量误差只按这**一个**加合物计算并记录。**两个候选来源都跟它走**：枚举源按它把母离子换算成中性质量，所以换加合物 = 换一整套候选 |
| `enumerateCandidates` | 强制（`true`）或禁止（`false`）枚举源。默认只在未提供 `hitTable` 时运行 |
| `requireIntegerRdbe` | 只保留 RDBE 为整数的枚举候选（闭壳中性分子）。自由基离子应关闭 |
| `bounds` | 枚举源的元素范围，`{"C": [1, 40], "H": [0, 80], …}`，值是两整数数组。**叠加**在内置范围上：漏写的元素保持默认，`[0, 0]` 表示排除该元素。枚举撞访问预算时**要靠它收窄**——成本由元素个数与范围决定、**不由容差决定**。它是"这个样品里可能有什么元素"的陈述，不是调参项：范围过窄会**静默丢掉真解**。实际使用的范围会写进 state 与参数快照 |
| `retentionTimeMin` `readMsLevel` `mode` `windowMin` `mergeTolerance` | mzML 选谱参数；`nearest` / `apex` / `window` 三种模式的含义见参数说明 |
| `maxPeaks` `maxCandidatesTotal` | 预算控制，覆盖配置表里的同名键 |
| `model` | 本次调用用的模型 ID，覆盖配置表的 `model`；响应里回报的版本才是写进档案的那个 |
| `outputDir` | 产物根目录。**`verdict_judge`、`verdict_report`、`formula_describe`（批量时）与 `formula_enumerate` 用它**；**`verdict_preview` 接受但忽略它**（见下）。相对路径按会话工作区解析 |

`verdict_judge` 另有 `maxCandidatesPerRequest`（单次请求打包的候选数，默认取配置表里的值）；
`verdict_report` 的参数是上面表里的 `outputDir`，加上它自己的 `resultPath`（必需）与 `runId`。

`outputDir` 的取值顺序是：**本次调用传入的参数 → 配置里 pin 的值 → 会话工作区的
`output/dsh-verdict`**。**没有会话**（例如直接驱动 worker）时三档都取不到，插件就不发 `outputDir`：
此时 `verdict_judge` 落到 worker 自己的工作目录，`verdict_report` 不写报告文件（markdown 仍在返回值里）。

`verdict_doctor` 的参数自成一套（它只体检、不整形）：

| 参数 | 说明 |
|---|---|
| `precisionPpm` | 只针对本次检查的质量精度，覆盖配置表里的值 |
| `outputDir` | 换一个目录去试写（默认探调用会话工作区的 `output/dsh-verdict`） |
| `probeEndpoint` | `false` 则跳过那次未认证可达性探测，整个检查不触网 |
| `model` | 本次检查回报的模型 ID，覆盖配置表里的值 |

**可达 ≠ 可判定。** 可达性那一项的 `facts` 记着这次探测的 `httpStatus`、所经代理（凭据已抹去）与本部署真正会用的传输（`transport`）。451（地区/策略拒绝）与 407（代理要凭据）判 `fail`；404 与 5xx 判 `warn`；2xx 与 401/403 判 `ok`（401/403 说明网络是通的，key 的问题是同一份报告里的另一项）。探针固定走标准库，而装了 SDK 的部署发判定走 SDK —— 两者不是同一条路径，`facts.transport` 就是用来标明这一点的。

**`verdict_preview` 的 `outputDir` 是"接受但忽略"，不是"不需要传"。** 它为了与 `verdict_judge` 共用
同一份 schema 而保留这个参数，传进去不会报错、也不会写任何文件 —— 预演落盘的工具是 `verdict_judge`。

### 行为约定

- **没有候选就不判定。** 既未提供 `hitTable`、又无法从母离子枚举时，插件报错，不凭空产生候选。
- **候选集截断会写进报告。** 超出 `maxCandidatesTotal` 时按质量误差由近到远保留，丢弃数量写入
  快照与报告。
- **候选数超出 `maxCandidatesPerRequest` 时分多次请求。** 每次请求携带同一份谱，每个候选恰好
  被问一次。
- **完整峰表不进入 state。** 数千峰的谱远超请求预算；state 只放最强的 N 个峰并归一化到基峰，
  同时说明峰的总数。
- **归约同时声明自己省掉了什么。** state 的 `spectrum.evidence_dependencies` 对每一条可测证据写明
  它依据的原始项（`raw_ref`），以及该项**是否在展示的峰里**（`in_reduced_view`）。同位素读数锚在
  母离子峰上，而该峰只要达到基峰 1% 就算可用——在一张稠密谱里它可能落在第 N 名之后；此时
  `in_reduced_view` 为 `false`，并附一条 `caveat` 说明这个读数**无法仅凭这份 state 复算**。
  这样，一个被引用的数字不会看起来像凭空来的；"展示了几个峰"与"引用的依据在不在其中"是两件事。
- **同位素证据只在可站得住时给出。** 观测包络只能在**前体离子**（MS1 / EI）上测：它从峰表中母离子
  m/z 处的那个峰测量（容差 0.02 Da），且该峰必须达到基峰的 1%。达不到就不给读数、不问同位素问题，
  并在警告中说明原因与实测百分比。**MS2 及更高（产物离子谱）一律不给同位素读数**——那里的每个峰
  都是带自己元素组成的碎片，与前体的同位素包络相比是范畴错误，会对每个候选都产生不匹配；文件没写
  级数而峰形又像产物离子谱时，只附一条提示（`caveat`）要你显式传 `readMsLevel=2`，不替你做判断。
  EI 数据通常没有母离子峰，此时判定依赖质量误差与谱图本身。

## 产物

默认落在调用会话工作区的 `output/dsh-verdict/` 下，按 run 编号命名。`outputDir` 就是下面这张表的根，
插件不会再往下加一层自己的名字；要在 profile 里固定它时，写到插件这一层（`<某个目录>/output/dsh-verdict`）。

| 产物 | 路径（相对 `output/dsh-verdict/`） | 作用 |
|---|---|---|
| state 原文 | `states/<run>-p1.state.json` | 解释与复现判定结果的唯一依据 |
| 实际发出的 questions | `questions/<run>-p1.questions.json` | 同上 |
| 结构化判定结果 | `results/<run>.result.json` | 报告的渲染来源 |
| 原始响应（含模型版本） | `raw/<run>.response.json` | 确认 `confidence` 出自哪个模型版本 |
| 报告 | `reports/<run>.report.md` | 人 / agent 可读 |
| 参数快照 | `logs/<run>.snapshot.json` | 精度、上限、加合物、候选来源、分片数、截断数 |

清单一律**逐片**列出：state 与 questions 按请求分片，单次请求的 run 也带 `-p1`，多分片时另有
`-p2`、`-p3`。报告 §7 与工具返回的 `paths` 用的就是这些文件名。

判定表按 `|mass_error_ppm|` 升序排列，不是按 `confidence`：后者是模型对自己判断的确定程度，
不是候选为真的概率。

报告顶部有一段固定位置的行为约束声明，其内容是对读者（通常是 agent）的约束：

> `verdict`、`confidence`、`reject_reason` 三个字段必须原文保留，不得改写、不得合并、不得提升
> 确定性。`unjudged` 必须原样说明为"未判定"。引用候选时必须一并说明其 `source`。
> 报告中不会出现候选集之外的化合物身份。

报告**章节标题中英对照、正文中文**；发给模型的判定指令与选项标签用英文（官方说明英文准确率
最高），中文化合物名只作为数据字段出现。

## 已知限制

- **元素覆盖由 RDKit 的周期表决定，不是手写表。** 84 个元素有天然同位素；`Tc`、`Pm` 及更后的元素没有稳定同位素，会被**按名字拒绝**（"no isotope data"），不是按语法错误拒绝。**单同位素按 IUPAC 取最丰同位素**（不是最轻），包络因此支持负位移（M−1、M−2，例如 54Fe）。**枚举的默认范围仍是 12 个有机元素**（C、H、N、O、P、S、F、Cl、Br、I、Si、Na）：把金属放进枚举会把候选集灌满，所以 `bounds` 只能在这 12 个里叠加；式子工具与判定层的质量/同位素则对全部 84 个元素可用。
- **RDBE 只在有定义的元素集上计算。** C、H、N、O、S、P、Si 与卤素有值；含金属的式子返回缺席
  并写明原因，**不猜**。P 按三价计（`rdbeConvention` 会写出来）；判定路径的枚举默认把这类
  "RDBE 不可定义"的组成丢掉并计数，工具路径则列出、值缺席。
- **判定层的同位素证据只有 M+1/M+2。** `formula_describe` 的 `isotopeEnvelope` 会列出负位移（例如 Fe 的
  M−2），但 state 的 `isotope_theory`、观测端读数、问句，以及 `formula_enumerate` 的候选都仍只有 +1/+2；
  含金属的候选因此只能靠质量误差与谱图，不能用 M−2 比值。扩到 M−2 需要同时改 state 契约、观测读数、
  问句与枚举候选的形状，是另一次改动。
- **无二级质谱的 MS1 数据给不出识别。** 高分辨 MS1 谱能枚举出一组候选，判定也可能保留其中几个而
  **没有赢家**：它把可能性收敛成一个列表，不给出身份。识别需要 MS2 或库命中。
- **库命中这条路是有效的。** 一份按分子式合并过的候选表会被判定收敛到少数几个，其余多以
  `mass_out_of_tolerance` 被拒绝。
- **EI 数据没有同位素证据。** 单同位素峰无法从峰表识别（基峰常为碎片），因此不测量、不提问；
  此时判定依赖质量误差与谱图本身。
- **同位素比值只在线性范围内定量，而采集文件不记录线性范围。** M+0 是全谱最强峰时，检测器饱和会
  压低 M+0、抬高 M+1/M+0——这与"M+1 窗口里多了一个碎片峰"在峰表上无法区分。插件把这一点声明为
  `linearity: not_available`（每次运行都写进 state 与报告），并在同位素警告里同时列出两种可能，
  同时给出 M+0 的原始计数。它**不检测、也不修正**饱和：要确认只能回到采集端（稀释 / 降低进样量，
  或用弱加合物做内控）。
- **Jev 只接受文本，且请求有 token 上限。** 上游约束是单次请求 64k，其中 `state` 加最长单个问题
  不超过 32k；本插件把这条预算**守在 30000**（`shaping.STATE_BUDGET_TOKENS`），超限即拒绝发送并
  报出 `budget_tokens`，而不是发出一个必然被 API 拒绝的请求。原始质谱必须先整形才能进入请求 ——
  这是本插件所有"只回传有界摘要"约定的来源。
- **不做绘图与图谱识别。** 与"仅文本输入"不兼容。
- **不替代任何确定性环节。** 文件格式识别、单位换算、谱图读取的正确性由产生这些文件的工具负责。
- **不验证候选表本身是否正确。** 本插件判断的是给定谱图与给定候选的相容性；产生候选表的那一步若
  用错了档位（例如用高分辨 MS/MS 档检索标称质量 EI 谱），候选表本身就不成立，而本插件无从得知。
- **不读厂商原始数据**（`.d`、`.raw`）。图像、PDF、自由文本一律声明式拒绝并说明它是什么 ——
  部分解析会产出一张并非仪器实测的谱图，而下游无从分辨。
- **候选表中没有分子式的行会被保留并标注。** 此类候选算不出精确质量、RDBE 与理论同位素；丢弃它
  等于在不说明的情况下缩小候选集。
- **枚举源的候选集偏宽。** 元素上下限默认宽松，会出现化学上不太可能的组成。这是刻意的取舍：
  过紧会静默丢掉真解。默认范围只够枚举较小的分子——访问预算按"走过的部分组成"计，中性质量
  超过 **≈253 Da** 就会拒答（默认
  12 元素、5×10⁶ 预算、5 ppm）。更大的目标因此要用 `bounds` 按样品实际可能含有的元素
  收窄，而不是抬预算。枚举成功时，**窗口内有多少组成、RDBE 筛掉了多少、实际用了什么范围**都写进
  state 的 `candidate_set_derivation`、参数快照与报告——候选列表是过滤后的集合，不是窗口的全部。
- **元素遍历顺序只影响成本，不影响候选集。** 枚举按单同位素质量降序访问元素（重原子在前），
  同一窗口、同一预算下比旧的 C/H 在前顺序少走约 2.7–3.1 倍节点；候选的精确质量按分子式重算，
  与遍历顺序无关。快照的 `enumeration.element_order` 记录本次用的顺序，`combinations_visited`
  要与它一起读。
- **"没枚举完"与"没有组成"是两个结果。** 撞预算返回 `BUDGET_EXCEEDED`，含义是**什么都没建立**；
  窗口里确实没有组成才返回 `NO_CANDIDATES`。前者不要读成后者。
- **模型别名会漂移。** `jev-latest` 随新版本移动，同一批数据在不同时间可能得到不同判定；按某个
  版本调过阈值后应固定版本 ID。每次响应的 `model` 字段都会写入档案。
- **换后端会让同一批数据得到不同判定，这是预期。** 后端不同 = 模型不同、上下文窗口不同、
  `confidence` 的定义也不同（托管 Jev 是 `(n·p_max−1)/(n−1)`，自建 laya 是 1−归一化熵）。
  档案里记的 `model` 是**后端自报**的名字，跨后端的 `confidence` 不可比，两个后端上拟合的阈值
  不能互相搬用。
- **`state` 可能被后端截断，而本插件目前不会提示。** 托管 Jev 的窗口远大于本插件的 30000 token
  预算；自建后端常见窗口只有 512 或 1024 token，超出部分会被它**裁掉**，它会在自己的 `usage`
  里如实报出 `truncated` / `state_tokens_dropped`，但本插件**不读这两个字段**，所以报告不会提。
  接到窗口较小的后端时，请自行把 `SYSTEMONE_MAX_PEAKS` / `SYSTEMONE_MAX_CANDIDATES_TOTAL` 调小，
  或直接查该后端的日志与响应确认有无截断。
- **单次请求的问题数有上限（自建后端常见 64）。** 每个候选 3 个问题、另加 2 个全局问题，所以
  `SYSTEMONE_MAX_CANDIDATES_PER_REQUEST` 超过 20 就可能被后端以 413 拒绝；超时也要相应放宽，
  因为自建后端在 CPU 上单问常达秒级。

## 参与开发


## 许可与合规

本仓库代码以 MIT 许可发布（见 [LICENSE](LICENSE)）。

- 不要提交 `.env`、API key 或任何判定档案：档案包含实测谱图与候选名称。`.gitignore` 已排除
  `.env`、`.venv/`、`node_modules/`、`scratch/`。
- 本插件不包含任何 NIST 文件或由库导出的数据；候选来自使用者在自己的环境中生成的候选表。
- 判定会把样品派生文本（谱摘要、候选名称与分子式）发往**当前配置的判定后端**：默认是托管的
  TypeSafe API，也可以指向自建的 System One 服务（见"切换判定后端"）。数据是否允许外发取决于
  使用者的合规要求——指向本机服务时，数据不出本机。
