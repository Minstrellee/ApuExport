# ApuExport 代码结构

## 发布验证

使用 `apux_export` 专用环境，在 `ApuExport_202610` 源码目录通过
`python -m PyInstaller --clean --noconfirm ApuExport.spec` 构建。onedir 的
`ApuExport.exe` 与 `_internal` 必须整套发布到同层 `ApuExport` 目录，
不能只更新源码、只替换 exe，或继续复制旧 `dist`。发布目录已有参数文件及
日志不覆盖；新发布包与源码 `dist/ApuExport` 的 exe SHA-256 应一致。

本次发布 exe SHA-256：
`7C277AFDE8AF1F809F072D26933A212FE2F58D1F94616AD357032091976951F9`。
打包环境为 Python 3.11.15 / PyInstaller 6.20.0，包含 zstandard 0.25.0、
cryptography 50.0.1 和 pythonnet。版本字符串仍沿用源码设置，不单凭版本
字符串判断包是否包含最新 RAW 元信息。

完整 `JD_06232014_sample1-A.raw` 在隔离目录以 16 workers 转换通过：
7,787 MS1、49,514 MS2，共 57,301 张物理谱图。全部 MS2 上下文的原生
schema 检查通过，58 个数据块抽样解码通过；Find 的真实转换入口调用已发布
exe 并校验源路径、大小、ns 修改时间及 raw_precursors，约 22.68 s 完成。
测试仅重定向输出、runtime 和回执到临时目录，不替换 exe 选择或绕过校验。
没有覆盖原始 MSX 或重新运行搜索。验证后的旧发布包与测试产物清理至回收站。

## Thermo RAW 前体元信息（2026-10-23）

RAW 直接生成 MSX 时，precursor_mz 表示仪器选中的目标 m/z，不表示已确认的单同位素 m/z。优先读取 SDK ScanEvent.GetReaction().PrecursorMass；SDK 不提供时才使用扫描字符串，并记录来源。未知电荷保留 0，缺失/无效单同位素估计保留 None，不借用隔离中心补造单同位素质量。注入时间及最近 MS1 扫描号直接保存；并行分片开头向前查一次 MS1，避免关联信息在分片边界断开。非零隔离 offset 的中心换算尚未验证时保留 offset、将中心留空，不臆测符号。

v5 固定二进制布局及峰量化方式不变。SDK 原始目标 m/z、仪器单同位素估计及其来源通过既有 vendor_context/coordinates 保存，数值用 float64 编码；读取器仅对明确标记 thermo_raw_precursors/1 的上下文恢复原始目标数值，不改变旧文件解码。串行和并行 writer 都支持字典上下文，读取后可原样再次写入。

文件元数据 raw_precursors 记录 schema、selected_ion_mz 基准以及 hypotheses_enumerated=False；source 记录源路径、大小及 ns 修改时间。它们描述原始测量，不伪造 pParse 候选。直接 RAW 与原有 pParse 格式导出是两条独立输入路径，此处不修改后者的峰数据及接口。

## 运行层级

```text
ApuExport.py -> MSStaff -> MSFlow -> MSTask -> MSFunction
```

`MSFlow` 按输入类型编排任务；`MSTask` 执行检查、导出和回执；`MSFunction.py` 保存配置处理、输入检查和回执写入。

## 功能模块

| 文件 | 职责 |
| --- | --- |
| `MSFunctionThermo.py` | Thermo RAW Reader、谱图导出、元数据、摘要和 `.ms.x` 谱图适配 |
| `MSFunctionBruker.py` | Bruker `.d` Reader、谱图导出、元数据、摘要和 `.ms.x` 谱图适配 |
| `MSFunctionSciex.py` | SCIEX WIFF Reader、谱图导出、元数据、摘要和 `.ms.x` 谱图适配 |
| `MSFunctionPParse.py` | pParse `.pfc/.pfb` 输入 Reader、候选前体 MGF 写出和 `.ms.x` 谱图适配 |
| `MSFunctionCommon.py` | 通用 Reader、质心处理和通用谱图写入能力 |
| `MSFunction.py` | 配置、检查和回执处理 |
| `MSFunctionMsX.py` | `.ms.x` v5 容器读写与通用分片合并，不处理厂商谱图 |
| `MSData.py`, `MSSystem.py`, `MSTool.py`, `MSLogging.py`, `MSOperator.py` | 数据结构、常量、通用工具、日志和运行状态操作 |

厂商模块依赖 `MSFunctionCommon.py`；通用模块不导入厂商模块。厂商 Reader 在自身模块内按需加载 SDK。`.ms.x` 容器由厂商模块提供实验谱记录，再交给 `MSFunctionMsX.py` 写入。

## 数据所有权

`CDataPack` 是一次运行中全部可变状态的唯一根对象。用户提供的原始配置保存在 `myCFG`，解析后的当前输入、输出和运行目录保存在 `myRUN`；各格式 Reader 的句柄、索引、缓存和厂商 SDK 对象分别保存在 `myTHERMO`、`myBRUKER`、`mySCIEX`、`myMZML`、`myMGF`、`myMSPAIR`、`myPPARSE`、`myMSX`。Reader 数据对象不再复制输入路径；Reader 的 `path`、`raw_path`、`wiff_path` 等只读属性统一映射到 `myRUN.path_input`。

`CFunction*` 只保存 `self.dp`，构造函数统一接收 `inputDP`。打开数据源的参数传给 `open()`，由 `open()` 更新相应的 `CDataPack.my*`；不在 Function 上复制或另存运行状态，也不使用模块级运行状态。并行子进程创建自己的 `CDataPack`。运行目录直接读取 `data.dp.myRUN.path_runtime`；`.ms.x` 并行分片临时目录仍创建在目标缓存文件旁边。

并行谱图导出先生成有序 chunk，再由 `assignChunksToWorkers()` 轮转分配。每个 worker 创建一次独立 `CDataPack`、打开一次 Reader，并连续处理分配到的多个 chunk；返回结果保留原始 `chunk_id`，主进程排序后合并。因此 Reader 数量受 worker 数约束，chunk 大小只控制任务粒度，不改变最终输出顺序。

`.ms.x` 并行构建沿用同一常驻 Reader 模型：worker 读取并压缩多个分片，主进程按原顺序加密和合并。`context_start` 在分配前按输入谱图数累计，不能按 worker 完成顺序计算。自动模式最多使用 2 个 `.ms.x` worker，以减少厂商 SDK、磁盘读取和压缩之间的争用；用户显式指定的正整数仍原样采用。

导出格式包括 MS1/MS2、mzML、MGF 和 `.ms.x`；具体组合由配置与输入类型决定。pParse 输入以 `.pfc` 为入口，自动配对同目录 `.pfb` 和 `*_precursor_score.csv`，仅支持导出 MS1/MS2、MGF 与 `.ms.x`；`.ms.x` 保留 scan 级谱图及 precursor candidate 级元信息。
