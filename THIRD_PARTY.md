# Third-party research and tools

GerberSlim does not vendor code from the projects below.  They were consulted
for format semantics, validation and algorithm selection.

- **PyGerber** — Apache-2.0
  https://github.com/Argmaster/pygerber
  用于了解 RS-274X/X2 解析、优化器范围和渲染语义。
- **Gerbonara** — Apache-2.0
  https://github.com/jaseg/gerbonara
  用于交叉验证圆弧/区域/整圆语义（仅测试，不随软件分发）。
- **pygeoops** — BSD-3-Clause
  https://github.com/pygeoops/pygeoops
  其 centerline 实现被裁剪后内置在 `gerber_compressor/vendor_centerline.py`，
  不依赖 geopandas/pyproj。许可证见 `gerber_compressor/licenses/pygeoops.txt`。
  仅对复杂、高收益候选调用。
- **gdstk** — BSL-1.0
  https://github.com/heitzmann/gdstk
  用于读取 GDSII/OASIS 并访问单元、引用、路径和重复阵列；层次遍历与
  Gerber 输出由本项目自行实现，不调用 `Cell.flatten()`。
- **Shapely** — BSD-3-Clause
  https://github.com/shapely/shapely
  用于中轴恢复时的多边形布尔、缓存和覆盖率验证。
- **tracespace** — MIT
  https://github.com/tracespace/tracespace
  调研 Gerber 查看/堆叠工具的能力边界。
- **gerbv** — GPL-2.0
  https://gerbv.github.io/
  作为 Gerber 查看器调研。
- **Ramer–Douglas–Peucker** — public-domain algorithm
  https://en.wikipedia.org/wiki/Ramer%E2%80%93Douglas%E2%80%93Peucker_algorithm
- **Kåsa circle fitting** — published algorithm
  https://en.wikipedia.org/wiki/Circle_fitting
- **PCA** — standard linear algebra
  https://en.wikipedia.org/wiki/Principal_component_analysis
- **Gerber Layer Format Specification** — Ucamco
  https://www.ucamco.com/en/gerber/specification

gdstk、Shapely、numpy are runtime dependencies.  Gerbonara is test-only and
is not shipped.
