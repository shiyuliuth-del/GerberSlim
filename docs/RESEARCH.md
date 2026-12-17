# 调研：Gerber 多边形压缩与相关开源方案

日期：2026-11  
目标：把 GDS/OAS 转出的超大 RS-274X Gerber 中“多边形化的圆/圆弧/D 码笔画”
重新编码为 Gerber 原生的标准光圈闪光、圆弧和 D 码线段，同时保持可配置的几何容差，
并支持 10 GB 级输入。

## 1. Gerber 规范事实

依据 UCAMCO *Gerber Layer Format Specification*（当前修订版）：

- 区域由 `G36* ... G37*` 定义，边界由 `G01` 线段和 `G02/G03` 圆弧组成。
- `G02` 顺时针、`G03` 逆时针；`I/J` 是从当前点到圆心的偏移。
- `G75` 多象限模式允许圆弧超过 90°；起终点重合表示整圆（360°）。
- `D03` 闪光使用当前选中的标准光圈；圆形光圈是 `C,diameter`。
- `D01` 使用当前光圈绘制笔画，笔画形状是光圈沿路径扫掠；圆形光圈 = 圆形端帽。
- D 码允许到 32 位有符号整数上限（2,147,483,647）。
- 区域是填充形状，没有线宽；把轮廓反演为笔画是有条件的逆问题。
- 标准中不允许多个重叠轮廓组成带孔区域；孔通常用 cut-in 或极性。

我们的实现严格遵守这些语义：区域输出使用闭合路径；圆弧方向由原轮廓方向
决定；闪光/笔画转换只在几何完全匹配（在容差内）时启用；状态前置避免分块
并行破坏模态状态。

## 2. 已有开源项目

### PyGerber

- 仓库：https://github.com/Argmaster/pygerber
- 文档：https://argmaster.github.io/pygerber/
- 能力：RS-274X/X3 解析、渲染、基础优化器接口。
- 调研结果：优化器仅有框架/空实现；不提供多边形→圆弧/笔画重编码。
- 可借鉴：Gerber 语法、射线/区域语义、坐标状态机。

### Gerbonara

- 仓库：https://github.com/jaseg/gerbonara
- 文档：https://gerbolyze.gitlab.io/gerbonara
- 能力：完整读取/修改/写回 Gerber、Excellon、IPC-356；`ArcPoly`、
  `Arc`、`Region` 等几何模型；圆弧离散化。
- 调研结果：提供的是“圆弧 → 多段线”方向的近似，不提供反向的
  “多段线 → 原生圆弧/笔画”压缩器；没有超大文件流式/多进程架构。
- 可借鉴：区域必须闭合、圆弧中心/方向、`G75` 整圆语义、解析兼容性。

### tracespace

- 仓库：https://github.com/tracespace/tracespace（及 newmatik/tracespace）
- 能力：JS 生态的 Gerber/Excellon 解析、绘图、PCB 预览。
- 调研结果：面向查看和堆叠，不提供几何重编码/压缩。

### gerbv

- 站点：https://gerbv.github.io/ / SourceForge
- 能力：C/C++ 的 Gerber 查看器，支持渲染、导出。
- 调研结果：不提供源文件级别的多边形压缩。

### KiCad / pcb-tools

- KiCad Gerber 绘图器与 pcb-tools 的 Gerber 解析器均以“生成/读取”为主；
  没有把区域轮廓反演为 D 码笔画或按容差重新拟合圆弧的通用工具。
- 商用 CAM（CAM350、Genesis、Ucamco 等）确有 “Polygon Simplification”
  之类功能，但不是开源可复用方案。

### pygeoops / Shapely 中轴

- pygeoops：https://github.com/pygeoops/pygeoops
- Shapely：https://github.com/shapely/shapely
- 能力：基于 GEOS 的几何运算与多边形中轴/中心线近似。
- 采用方式：将其 centerline 单多边形实现裁剪后内置（BSD-3-Clause），避免
  geopandas/pyproj 运行时依赖；只对“Merge 后复杂、无法用 C/P/R/O/胶囊解释”的多边形调用；
  以其中心线图提取多段等宽路径，再用面积覆盖率 + 双向边界最大偏差（≤ 用户容差）验证是否值得替换。分叉网络
  或覆盖不足的形状保持区域，不做激进拆分。

### 结论

**没有找到可直接引入、经过验证、同时满足“超大文件 + 多线程 + 多边形反演”
的开源端到端工具。** 因此本项目：

1. 采用 Gerber 规范作为正确性基准；
2. 采用通用的、有成熟文献的算法：
   - Ramer–Douglas–Peucker 折线简化；
   - Kåsa / 代数最小二乘圆拟合；
   - PCA（主成分分析）胶囊反演；
   - 带顶点/弦中点双重残差验证的贪心圆弧分割；
3. 自行实现流式、分块、多进程的工程架构。

没有复制 PyGerber/Gerbonara 的代码；仅阅读其文档与规范语义进行独立实现。
两者均为 Apache-2.0，若后续复用需保留相应版权与 NOTICE。

## 3. 算法选择

### 3.1 分块与并行

- 只在 `G37` 结束后切块，保证没有跨块开放区域。
- 快速路径在块首注入 `%LP`、`G74/G75`、`G01`、D 码和 `D02` 状态前置，
  使块之间互不依赖，可真正并行。
- 主进程只扫描模态命令和边界，不逐顶点解析；几何解析在 worker 进程中。
- 兼容路径逐语句维护完整状态，分块连续输出，不使用前置。

### 3.2 整圆拟合

- 使用 Kåsa 代数圆拟合（对坐标均值中心化，数值稳定）。
- 校验顶点半径误差、每条弦中点半径误差、闭合弦。
- 拒绝长弦（例如半圆 + 直径），要求角向覆盖完整。
- 输出两种形式：
  - 标准光圈闪光 D03（C/P/R/O，规则图形优先）；
  - 两段 180° 圆弧（区域语义，避免整圆兼容性问题）。

### 3.3 圆弧分割

- 先找最长边并在其后切环，避免圆弧跨数组首尾。
- 从候选点贪心扩展，用 Kåsa 拟合整个窗口。
- 双重校验：所有顶点和所有弦中点到圆的最大径向误差 ≤ 容差。
- 用转角符号确定 G02/G03；用端点角度和方向计算扫角。
- 大于约 150° 的弧按原顶点拆成多段，兼容保守的 CAM 读取器。
- 输出圆心取整到坐标栅格，额外允许 1 个坐标单位误差。

### 3.4 胶囊笔画反演

若一个闭合轮廓正好是“到某线段距离 = r”的点集，则它等价于一条
圆形光圈 D01 笔画。实现：

1. 对轮廓点做 PCA，得到主轴和宽度；
2. 求中心线候选端点与半径；
3. 验证所有顶点和边中点到线段的距离与 r 的偏差 ≤ 容差；
4. 输出圆形光圈定义 + `D02/D01`。

这比把胶囊保留成“两条直线 + 两个半圆”的区域更短，并且恢复原生 D 码语义。
多段等宽路径由独立的中轴/覆盖率流程处理；斜接角、方帽和覆盖不足的
分叉网络不强行反演，避免改变几何。

### 3.5 折线简化

- 使用迭代式 RDP，避免递归深度问题。
- 关闭的环从最远点分成两条链处理，保留至少 3 点。
- 圆弧之间的直线段独立简化，弧端点固定。
- 容差为 0 时只移除严格共线/重复点。

### 3.6 流式与内存

- `mmap` 只映射虚拟地址，不占物理内存；worker 只读自己的块。
- 每个分块输出一个临时 part，主进程按序合并，成功后原子替换。
- 20 MB 级原始块 + 每轮廓点数组，按 4M 点上限保护。
- 不把 10 GB 文件转成对象模型，也不使用 `read()` 全量载入。

## 4. 验证方法

- 单元测试：坐标格式、圆/胶囊/圆角、RDP、状态扫描。
- 端到端：合成 Gerber → 压缩 → 用独立 Gerber 解析器读取并比较对象数、
  包围盒/几何。
- 随机旋转的胶囊、圆角矩形和含弧轮廓用于检查方向、闭合与误差。
- 输出按块顺序合并；状态前置确保多块文件的模态点/光圈/极性一致。

## 5. 参考链接

- Gerber Layer Format Specification (Ucamco):
  https://www.ucamco.com/en/gerber/specification
- PyGerber:
  https://github.com/Argmaster/pygerber
- Gerbonara:
  https://github.com/jaseg/gerbonara
- tracespace:
  https://github.com/tracespace/tracespace
- Ramer–Douglas–Peucker:
  https://en.wikipedia.org/wiki/Ramer%E2%80%93Douglas%E2%80%93Peucker_algorithm
- Circle fitting (Kåsa / algebraic least squares):
  https://en.wikipedia.org/wiki/Circle_fitting
- Principal component analysis:
  https://en.wikipedia.org/wiki/Principal_component_analysis
