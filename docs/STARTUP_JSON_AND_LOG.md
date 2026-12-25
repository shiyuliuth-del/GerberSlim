# GerberSlim 启动 JSON 与单文件运行日志

本文面向需要自动调用、部署或诊断 GerberSlim 的 AI 模型与自动化脚本。它描述
**与可执行文件同目录的启动 JSON** 如何控制软件启动设置、是否立即开始输出计算，
以及软件如何把运行状态与日志写入**唯一一个** `GerberSlim.log`。

> 版本：V30 及以后（V25+ 启动 JSON 与单文件日志协议向后兼容）。
> 相关实现：`gerber_compressor/autoconfig.py`、`gerber_compressor/runlog.py`、`gerber_compressor/ui.py`。

---

## 1. 启动 JSON 的查找规则

### 1.1 软件目录

| 运行方式 | “软件目录” |
| --- | --- |
| PyInstaller 打包后的 exe | `sys.executable` 所在目录（exe 同文件夹） |
| 源码运行 `python main.py` | 项目根目录（`main.py` 所在目录） |

启动 JSON 必须放在该目录。GUI 启动时只读取一次。

### 1.2 文件名优先级

按以下顺序查找，找到第一个即停止：

1. `GerberSlim.json`
2. `gerberslim.json`
3. `config.json`
4. `autoconfig.json`
5. `自动配置.json`
6. `配置文件.json`
7. `配置.json`

如果没有上述文件名，且软件目录中**恰好只有一个** `*.json` 文件，则使用该文件。
存在多个非白名单 JSON 时不会猜测，软件保持默认状态。

### 1.3 相对路径

JSON 内的 `input`、`output`、`output_dir`、`layer_outputs` 相对路径都以
**JSON 文件所在目录**为基准解析，不是当前工作目录。支持 `~` 与环境变量展开。

### 1.4 无效配置

- JSON 语法错误、缺少 `input`、输入文件不存在、字段类型错误、参数越界：
  软件**不应用任何部分配置**，保持默认/上次界面状态。
- 错误会写入 GUI 日志和 `GerberSlim.log`。
- 自动模式不会因无效配置启动计算。

---

## 2. JSON 字段总览

顶层既可以写压缩参数，也可以把压缩参数放入 `"options"` 对象；两处同时存在时，
顶层值优先。中英文字段名均可，常见别名如下。

### 2.1 输入输出与任务

| 字段 | 必填 | 类型 | 说明 |
| --- | :---: | --- | --- |
| `input` / `input_path` / `输入` | 是 | 字符串 | 输入 Gerber / GDS / OAS 文件路径 |
| `output` / `output_path` / `输出` | 否 | 字符串 | 单层/普通输出文件；留空自动生成 |
| `output_dir` / `输出目录` | 否 | 字符串 | GDS/OAS 逐层或多层输出的目录 |
| `overwrite` / `force` / `覆盖` | 否 | 布尔 | 是否允许覆盖已有输出，默认 `true` |
| `auto_start` 系列（见 §3） | 否 | 布尔 | 启动后是否立即开始输出计算，默认 `true` |
| `multi_layer` / `多层Gerber` | 否 | 布尔 | 选中的 GDS/OAS 层是否合并为一个 Gerber，默认 `true` |
| `headless` / `no_window` | 否 | 布尔 | 设为 `true` 时进入无窗口模式（不创建 Qt 窗口，自动执行） |
| `log_file` | 否 | 字符串 | 无窗口运行日志路径（兼容现有多窗口日志协议） |
| `status_file` | 否 | 字符串 | 无窗口原子状态 JSON 路径 |
| `result_file` | 否 | 字符串 | 无窗口原子结果 JSON 路径 |
| `quiet` | 否 | 布尔 | 无窗口模式静默 stdout（日志/状态/结果仍写入），默认 `false` |

### 2.2 图层选择

`layers` 支持以下写法：

```json
"layers": [1, 2, 3]
```

```json
"layers": "1,2,3"
```

```json
"layers": {
  "1": true,
  "2": {"enabled": true, "output": "M2.gbr"},
  "3": false
}
```

```json
"layers": [
  {"layer": 1, "output": "M1.gbr"},
  {"layer": 2, "enabled": true, "output": "M2.gbr"}
]
```

`layer_outputs` / `图层输出` 可单独指定每层输出名：

```json
"layer_outputs": {"1": "M1.gbr", "2": "M2.gbr"}
```

规则：

- 未写 `layers`：GDS/OAS 默认选中全部层（以界面层表为准）。
- 写 `layers`：只转换列出的层。
- 多层合并时，每个非空层输出为独立 `%LN<名称>*%` 子层；名称默认使用层号。
- 多选层合并仅支持 `output_format = "custom"`（自定义 RS-274X）。
- **图层定义元数据（V30+，可选）**：`layer_definition` 与 `layer_roles_summary`
  （`fixed_rdl_layers`、`moving_rdl_layers`、`via_layers`、`rdl_layers`、
  `layer_compensation`）为 DieShiftWorkbench 对接字段。未显式写 `layers`
  时，GUI 层表与多层 `%LN` 层名可展示元数据层名，层表提示/日志展示功能、重构
  与补偿信息；显式 `layers` / `layer_outputs` 优先。`layer_compensation` 当前
  用于展示/元数据兼容，不改写压缩几何。

### 2.3 压缩参数

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | :---: | --- |
| `tolerance_um` / `tolerance` / `容差` | 数值 | `0.5` | 最大几何偏差（µm） |
| `simplify_lines` | 布尔 | `true` | 折线简化 |
| `fit_arcs` | 布尔 | `true` | 圆弧拟合 |
| `fit_circles` | 布尔 | `true` | 圆识别 |
| `flash_circles` | 布尔 | `true` | 允许 C/P/R/O 标准光圈闪光 |
| `recover_capsules` | 布尔 | `true` | 胶囊/圆形端帽恢复 |
| `recover_merged_strokes` | 布尔 | `false` | 合并图形中的多段等宽笔画恢复（自定义格式会禁用） |
| `workers` / `processes` | 整数 | `0` | 并行进程数，0=自动 |
| `memory_limit_gb` / `memory` | 数值 | `0` | 内存预算 GB，0=自动 |
| `chunk_size_mb` / `chunk` | 数值 | `0` | 分块 MB，0=自动 |
| `max_contour_points` | 整数 | `4000000` | 单轮廓最大点数保护 |
| `output_format` / `format` | 字符串 | `custom` | `custom` / `x1` / `x2` / `x3` |
| `fast_mode` | 布尔 | `true` | 快速并行路径 |
| `compat` / `compatibility_mode` | 布尔 | `false` | 兼容模式，等价于 `fast_mode=false` |
| `keep_gds_library` | 布尔 | `false` | 转换后保留已解码的 GDS/OAS 库 |
| `verbose` | 布尔 | `false` | 详细引擎日志 |
| `package_safe` | 布尔 | `false` | 严格封装安全：每个封装一个复合宏或整包 G36（低压缩、计数最稳） |
| `package_group` | 布尔 | `true` | 重复完整 `Package_*` 封装整包宏分组（纯压缩/安全增益） |
| `macro_safe` | 布尔 | `false` | 可选：对含封装证据的图纸禁用逐图形宏；保留 C 闪光/G36/圆弧压缩 |

同时支持反向别名：`no_lines`、`no_arcs`、`no_circles`、`no_flashes`、
`no_strokes`、`no_merged_strokes`。

输出格式别名包括：`自定义RS-274X`、`custom_rs274x`、`自定义`、`X2` 等。

### 2.4 封装计数与压缩策略

| 模式 | JSON | 行为 | 适用 |
| --- | --- | --- | --- |
| V23 原始 | `package_safe=false`, `macro_safe=false` | 完全保留 V23 逐图形宏化，压缩率最高，封装计数风险最高 | 只关心体积、可接受机台封装数异常 |
| **压缩优先（默认）** | `package_safe=false`, `macro_safe=false`, `package_group=true` | 重复完整封装 → 整包复合宏；唯一/少量封装 → V23 逐图形压缩；无 Package_* 保持 V23 | 默认，保证压缩率不退化 |
| 宏安全增强 | `package_safe=false`, `macro_safe=true` | 在上一行基础上禁用逐图形/圆弧宏，保留 C 闪光/G36 | 需要降低逐图形宏风险；部分矩形图纸可能变大 |
| 严格安全 | `package_safe=true`（`macro_safe` 可忽略） | 每个封装一个复合宏 Flash 或整包 G36，禁止成员 D03 | 机台按所有 D03 统计封装、必须保证计数 |
| V23 原始快捷 | `v23_exact=true` | 等价于 `package_safe=false`, `macro_safe=false`, `package_group=false` | 完全复现 V23 行为 |

注意：压缩优先/宏安全模式仍保留标准 C 光圈 D03 闪光。如果目标机台把主图层所有 D03（包括标准 C Flash）都计为封装，请使用严格安全模式。`package_group` 可单独关闭重复封装整包宏分组。

---

## 3. 是否启动后立即开始计算

控制字段为 `auto_start`，并接受以下别名：

- `auto_start`
- `auto_run`
- `autorun`
- `enabled`
- `auto_start_conversion`
- `start_immediately`
- `run_on_start`
- `启动后直接开始`
- `自动开始`
- `自动压缩`
- `自动运行`
- `直接开始输出`
- `启动后直接输出`

行为：

| 值 | 行为 |
| --- | --- |
| `true`（默认） | 应用 JSON 后自动开始计算。Gerber 输入立即开始；GDS/OAS 等待层表读取完成、应用层选择后自动开始。 |
| `false` | 只把输入、输出、图层和参数填入界面，**不自动开始**；等待用户点击“开始压缩”。 |

自动模式下完成后不弹模态完成框，结果与日志仍正常写入。失败时在界面状态和
`GerberSlim.log` 中记录错误，便于无人值守脚本读取。

> 安全提示：`auto_start=true` 且 `overwrite=true` 时，软件可能直接覆盖输出文件。
> 无人值守任务应显式指定唯一的 `output`/`output_dir`，或把 `overwrite` 设为 `false`。

---

## 4. 完整示例

### 4.1 无人值守：启动即计算，自定义格式，多层合并

```json
{
  "input": "input/panel.oas",
  "output": "output/panel_compressed.gbr",
  "layers": "1,2,3,11",
  "layer_outputs": {
    "1": "M1",
    "2": "M2",
    "3": "RDL",
    "11": "VIA"
  },
  "multi_layer": true,
  "overwrite": true,
  "auto_start": true,
  "options": {
    "output_format": "custom",
    "tolerance_um": 0.5,
    "workers": 4,
    "memory_limit_gb": 8,
    "chunk_size_mb": 16,
    "simplify_lines": true,
    "fit_arcs": true,
    "fit_circles": true
  }
}
```

### 4.2 只预填界面，不自动计算

```json
{
  "input": "drawing.gbr",
  "output": "drawing_compressed.gbr",
  "auto_start_conversion": false,
  "tolerance_um": 0.25
}
```

### 4.3 Windows exe 同目录部署

把 `GerberSlim.json` 放在 `GerberSlim_V25.exe` 旁边：

```text
GerberSlim_V25.exe
GerberSlim.json
GerberSlim.log      ← 软件启动后自动生成/覆盖
input\panel.oas
output\
```

JSON 中的相对路径相对 `GerberSlim.json` 所在目录解析。

---

## 5. 单文件运行日志

### 5.1 文件位置与唯一性

- 默认文件名：`GerberSlim.log`
- 默认位置：与 exe 同文件夹；源码运行时为项目根目录。
- 每次启动**截断重写**，不追加、不轮转、不生成 `GerberSlim.1.log` 等第二个文件。
- 若软件目录不可写，依次尝试：
  1. 当前工作目录 `GerberSlim.log`
  2. 系统临时目录 `GerberSlim.log`
- 自动化测试/特殊部署可用环境变量 `GERBERSLIM_LOG_PATH` 指定唯一日志路径。
- CLI 可用 `--log <path>` 显式指定本次唯一日志文件。

### 5.2 文件格式

UTF-8 文本，逐行写入。启动头部：

```text
========================================================================
GerberSlim V25 run log
started=2026-12-22 12:00:00
log=/path/to/GerberSlim.log
========================================================================
2026-12-22 12:00:00 [STATUS] STATUS 启动 · 版本 V30 · 配置文件 /path/GerberSlim.json
2026-12-22 12:00:00 [INFO] 运行日志：/path/GerberSlim.log
2026-12-22 12:00:01 [INFO] 加载启动配置：/path/GerberSlim.json
...
2026-12-22 12:00:01 [STATUS] STATUS 运行中 · 输入 ... · 输出 ...
...
2026-12-22 12:01:30 [STATUS] STATUS 完成 · /path/out.gbr · 123 MB → 45 MB
```

### 5.3 状态行

`[STATUS]` 行用于机器读取，状态包括：

| 状态 | 含义 |
| --- | --- |
| `启动` | GUI/CLI 初始化，记录版本与启动配置路径 |
| `运行中` | 已开始处理输入文件 |
| `已暂停` | 用户暂停 |
| `继续运行` | 用户恢复 |
| `完成` | 输出成功，记录输出路径与体积 |
| `失败` | 处理失败，记录首行错误 |
| `已取消` | 用户取消 |
| `退出` | 正常关闭 |

GUI 日志面板与 `GerberSlim.log` 内容一致；引擎阶段日志、警告、错误、转换/压缩
统计都会写入该文件。日志写入失败不会中断压缩。

### 5.4 自动化读取建议

AI/脚本可优先匹配：

```text
\[STATUS\] STATUS (启动|运行中|完成|失败|已取消|退出)
```

- `完成` 后可从该行读取输出路径。
- `失败` 后读取同一行及后续 `[ERROR]`/`失败：` 多行详情。
- 任务运行中可读取最后的阶段日志判断进度。
- 若文件不存在，检查 exe 目录写权限、`GERBERSLIM_LOG_PATH`，以及是否被安全软件拦截。

---

## 6. 启动顺序（供 AI 精确建模）

1. GUI 创建，打开/截断 `GerberSlim.log`。
2. 加载 `QSettings` 上次界面设置。
3. 在软件目录查找启动 JSON。
4. 找到则完整校验；成功则应用格式、参数、输入、输出、图层和 `auto_start`；
   失败则保持默认并记录错误。
5. 写入 `STATUS 启动`。
6. Gerber 输入：若 `auto_start=true`，立即开始。
   GDS/OAS 输入：异步读取层表，应用层选择后若 `auto_start=true` 自动开始。
7. 运行期间所有日志与状态写入同一个 `GerberSlim.log`。
8. 完成/失败/取消写入对应 `STATUS`。
9. 正常关闭时写入 `STATUS 退出` 并关闭文件。


---

## 7. 无窗口模式（V30+，零 Qt）

### 7.1 触发条件（命中任一即进入无窗口，绝不导入 PyQt5）

1. CLI 参数：`--no-window` / `--headless`（也接受 `--no-gui` / `--cli`）、
   `--config <GerberSlim.json>` / `-c`；`--status-file` / `--result` 等无窗口参数；
2. 配置文件 JSON 中 `"headless": true` 或 `"no_window": true`（`no_gui` 同义）；
3. 环境变量 `PLP_WF_HEADLESS=1` 或 `GERBERSLIM_HEADLESS=1`；
4. 兼容 DieShiftWorkbench 注入：`PLP_WF_STARTUP_CONFIG` 指向配置文件，
   `PLP_WF_STATUS_FILE` 作为未配置 `status_file` 时的兜底。

配置查找优先级：`--config` > `PLP_WF_STARTUP_CONFIG` > `GERBERSLIM_CONFIG_PATH`
> exe/软件目录启动 JSON > 当前工作目录启动 JSON。`--config` 相对路径按当前
工作目录解析；JSON 内的相对路径仍按 JSON 所在目录解析。

### 7.2 CLI 覆盖参数

| 参数 | 说明 |
| --- | --- |
| `--no-window` / `--headless` | 强制无窗口模式 |
| `-c`, `--config <path>` | 指定 `GerberSlim.json` |
| `--input <path>` / `-o`, `--output <path>` | 覆盖配置输入/输出路径 |
| `--log` / `--log-file <path>` | 覆盖运行日志路径 |
| `--status-file <path>` | 覆盖原子状态 JSON 路径 |
| `--result` / `--result-file` / `--result-json <path>` | 覆盖原子结果 JSON 路径 |
| `--force` | 允许覆盖已有输出 |
| `--quiet` | 静默 stdout（日志/状态/结果仍完整写入） |

无窗口模式始终自动加载 `input` 执行转换/压缩（忽略 `auto_start=false`），
输出至 `output` / `output_dir`。退出码：`0` 成功、`1` 运行/转换失败、`2` 配置/
参数/路径冲突、`130` 取消。

### 7.3 标准输出与运行日志行

`stdout` 与 `log_file` 同时实时输出：

```text
[PROGRESS] 45% | 压缩中 3/8 分块
[OUTPUT] D:/Jobs/panel_compressed.gbr
[STATUS] STATUS 启动 | 版本 V30 · 输入 D:/Jobs/panel.oas · 无窗口模式
[STATUS] STATUS 完成 | D:/Jobs/panel_compressed.gbr · 用时 00:00:08
```

- 进度百分比 0..100 单调递增；常规阶段日志以 `[HH:MM]` 前缀写入。
- 完成/失败/取消状态行同样包含 `[STATUS] STATUS 完成|失败|已取消 | ...`。
- 原有 `GerberSlim.log` 解析正则继续可用；最终还会写入带时间戳的
  `[STATUS] STATUS 完成 · <输出路径> · ...` 以兼容 V25+ Workbench 产物提取。

### 7.4 原子 `status_file`

每个状态变化/进度节流更新原子替换（同目录临时文件 + `os.replace`）：

```json
{"state": "running", "progress": 45, "message": "压缩中 3/8 分块"}
```

`state` 取值：`running` / `completed` / `failed` / `cancelled`；`progress` 为
0..100；`message` 为当前阶段或错误信息。

### 7.5 原子 `result_file`

正常完成、运行失败、配置失败均写入：

```json
{
  "ok": true,
  "state": "completed",
  "outputs": ["D:/Jobs/panel_compressed.gbr"],
  "errors": []
}
```

失败或取消时 `ok=false`、`state="failed"`，`errors` 为错误信息列表，`outputs`
保留此前已完成的输出。取消时 `status_file` 为 `cancelled`。

### 7.6 图层定义元数据示例

```json
{
  "input": "panel.oas",
  "output": "out/panel_compressed.gbr",
  "headless": true,
  "log_file": "GerberSlim.log",
  "status_file": "status.json",
  "result_file": "result.json",
  "layer_definition": {
    "layers": [
      {"layer_key": "10/0", "name": "RDL_Fixed", "function": "线路",
       "reconstruct": "固定RDL", "compensation_um": 1.5},
      {"layer_key": "20/0", "name": "RDL_Move", "function": "线路",
       "reconstruct": "运动RDL", "compensation_um": -2.0}
    ]
  },
  "layer_roles_summary": {
    "fixed_rdl_layers": ["10/0"],
    "moving_rdl_layers": ["20/0"],
    "via_layers": [],
    "rdl_layers": ["10/0", "20/0"],
    "layer_compensation": {"10/0": 1.5, "20/0": -2.0}
  }
}
```
