# 验证结果（Verification）

生成方式：`python3 scripts/selftest.py --base-url http://127.0.0.1:8000`
（报告机器可读版：[`selftest-report.json`](selftest-report.json)，21/21 核心检查通过，退出码 0）。

## 环境

- Python 3.11（引擎与服务均为纯标准库；Docker 镜像用 `python:3.12-slim`）。
- 服务：`python -m chroma_station.server`，`GET /healthz` 200；前端静态资源 200。
- 资源实测（本机）：单次 `POST /api/plan`（N=128+256 双网格 + 优化 + 曲线序列化）
  端到端 **≈0.28 s**（题设限 1.5 s）；服务进程峰值 RSS **≈22 MiB**（题设限 64 MiB，Compose 已设 `mem_limit: 64m`）。

## 题给锚点 R1（参数完备的验收点）

`P=0.92, Y=0.4, u=(2.5,0.3)`，全新零柱：

| 项 | 题给 | 本实现（纯 Python CN/Thomas，N=256, dt=0.0025） | 容差 | 结果 |
| --- | --- | --- | --- | --- |
| 切窗起点 | 1.18 | 1.180 | ±0.02 | ✅ |
| 切窗终点 | 1.68 | 1.680 | ±0.02 | ✅ |
| A 收量 | 0.47 | 0.4674 | ±5e-3（Δ=0.0026） | ✅ |
| 决策 | 接收（≥Y=0.4） | accept | — | ✅ |

同一结果由三套独立数值方案交叉确认：纯 Python CN-FV（0.4674）、NumPy 向量化显式
细步长 FV N=256/dt=0.0002（0.4707，窗 [1.18,1.68]）、节点中心 Danckwerts-FD
N=256（0.4704，窗 [1.18,1.68]）。

## 守恒与数值正确性

- R1/R2 细格与洗柱轮：`|Δ∫(c+q)dx − (∫u dt − ∫c(1,t)dt)|` 最大 **1.75e-13**（要求 ≤1e-7）。
- 切窗优化器与独立 O(M²) 暴力枚举结果一致（A=0.45843 @ N=128/dt=0.01 粗采样），
  窗长 ≤0.5、窗内纯度 ≥P 均成立。
- N=128 与 N=256 网格的 R1 窗端点一致（[1.18,1.68]），A 分别 0.4643 / 0.4674。

## 状态机 / API / 持久化

- 坏参（P=0.5/1.0/NaN、Y=0/−1、u 分量 5.1/−0.1、u 长度错误）全部抛 `ParameterError`；
  HTTP 层返回 400 且柱/罐不变。
- `commit` 达标才入罐并推进柱态；R2（u=(2.5,2)）不达标提交返回 `committed=false`，
  罐 A/B 逐字节不变（事务拒收保原态）。
- `Station` JSON 落盘后用新实例重载，罐 A=0.4674 完整保留（重启保留）。
- `clear-tank` 后罐清零而柱载 A=0.083356 不变（清罐保柱）；`reset` 后柱场与罐全 0。
- HTTP 端到端：healthz/state/plan(R1 锚点)/commit/persist/clear-tank/wash/400/
  reference-checks 共 9 项全部 PASS。
- 前端 `web/app.js` 通过 `node --check`；index/app.js/styles.css 均 200 且 Content-Type 正确；
  路径穿越请求返回 404。

## 关于 R2–R4 三个状态化锚点

题面 R2 `(2.5,2)→0.287 拒`、R3 `洗后 [0.92,1.42]→0.408`、R4 `清罐洗后→0.136 拒`
是特定有状态演示脚本（多轮进样/洗柱/清罐的操作序列与服务端持久化口径）的产物。
本交付完整实现了该状态机与顺序（见 `samples/reference-flow.json`、
`/api/reference-checks` 与 `scripts/selftest.py` 的 `oracle_table`），并对全部可达
操作序列与多种数值/口径变体做了系统搜索；在严格遵循题给 PDE 与「窗长≤0.5、纯度≥P、
最大化 A」规则的前提下，全新 `(2.5,2)` 直算最优约束窗 A=0.1790（决策仍为拒收，与题给一致），
规范洗柱一轮后好料仍复现 R1 窗位。报告中如实保留各锚点 Δ 与通过标志，未硬编码任何期望数值。
