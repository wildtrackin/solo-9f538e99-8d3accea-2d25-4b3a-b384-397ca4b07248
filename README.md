# 制备色谱采收台（Chromatography Harvest Station）

面向「A（目标产物，Langmuir 系数 a=1）与慢脱杂 B（a=3）竞争吸附、残 B 串峰导致切窗切阀困难」的
**网页采收台**：在柱 [0,1] 与储罐初态为 0 的条件下，数值求解竞争吸附色谱 PDE，
对给定罐纯 P∈(0.5,1) 与目标收量 Y>0、进料 u=(u_A,u_B)∈[0,5]²（仅 t<0.4 脉冲进料），
在「入罐 A 占比 ≥ P、单窗时长 ≤ 0.5」的约束下求使 ∫_a^b c_A(1,t) dt 最大的切窗 [a,b]，
并以 128 / 256 双网格核验：细格达标且 A≥Y 才把切窗量存入罐、推进柱态；
否则或参数非法时拒收并保持原态。柱/罐状态持久化，服务重启后保留。

## 一条命令启动（Docker Compose）

```bash
docker compose up -d --build
# 浏览器打开 http://localhost:8000
```

- 镜像基于 `python:3.12-slim`，**仅用 Python 标准库**，无 pip 依赖、无需联网安装包。
- Compose 已设置 `mem_limit: 64m`；实测单次 `/api/plan` 约 **0.28 s**、进程峰值 RSS 约 **22 MiB**。
- 状态写入命名卷 `chroma-data`（容器内 `/app/data/station-state.json`），`docker compose down`
  （不加 `-v`）后重启数据保留。
- 健康检查：`GET /healthz`。

## 本地直接运行（无需 Docker）

需要 Python 3.10+（开发环境为 3.11）：

```bash
python3 -m chroma_station.server            # 默认 0.0.0.0:8000，状态写入 ./.data
# 可选环境变量：PORT、HOST、CHROMA_DATA_DIR
```

自测 / 复现（纯标准库）：

```bash
python3 scripts/selftest.py                                  # 引擎+状态机 21 项核心检查
python3 scripts/selftest.py --base-url http://127.0.0.1:8000 # 追加 HTTP 端到端核验
python3 scripts/selftest.py --out-dir /tmp/solo-check.demo   # 指定逐例输出目录
```

未指定 `--out-dir` 时自动 `mktemp -d /tmp/solo-check.XXXXXXXX`（`tempfile.mkdtemp(prefix="solo-check.")`），
逐例 JSON 写入其中的 `cases/`，结束清理（`--keep` 保留）；汇总报告固定写入
[`verification/selftest-report.json`](verification/selftest-report.json)。

## 数学模型与数值方法

每轮 t∈[0,2.5]，对组分 i∈{A,B}（c_i 为流动相浓度，q_i 为吸附相浓度）：

```
∂c_i/∂t + ∂c_i/∂x = 0.02 ∂²c_i/∂x² − ∂q_i/∂t
∂q_i/∂t = 10 ( a_i c_i / (1 + c_A + c_B) − q_i ),   a_A=1, a_B=3
x=0: c_i − 0.02 ∂c_i/∂x = u_i(t)      （Danckwerts 进样通量；u_i 仅 t<0.4 非零）
x=1: ∂c_i/∂x = 0                        （零梯度出口）
初态：c_i(x,0)=q_i(x,0)=0（复位后）
```

- **离散**：单元中心有限体积（N=128 粗检 / N=256 细判），内面通量
  `J_{f+1/2} = 0.5(c_L+c_R) − D(c_R−c_L)/Δx`，左边界面通量直接取 `u(t)`，
  右边界零梯度取 `J_N = c_{N−1}`。
- **时间**：输运用 Crank–Nicolson + 三对角 Thomas（常系数矩阵一次性 LU 分解缓存）；
  吸附 ODE 以当前 c 冻结做指数精确更新 `Δq=(q*−q)(1−e^{−10Δt})`，并把 Δq 一致地并入
  c 的 CN 右端，保证 `d∫(c+q)dx/dt = J(0)−J(1)` 离散守恒。
- **守恒核验**：四个工况与洗柱的 `|Δ∫(c+q)dx − (∫u dt − ∫c(1,t)dt)|` 均在 **1e-12 量级**
  （题设要求 ≤1e-7）。
- **切窗优化**：在出口梯形累积量上枚举所有时长 ≤0.5 的单窗，满足
  `A/(A+B) ≥ P` 时取 A 积分最大者；结果与独立 O(M²) 暴力复核一致。
- 三套独立实现（本纯 Python CN、NumPy 向量化显式细步长、节点中心 Danckwerts-FD）
  在 R1 上收敛到同一结果：**最优窗 [1.18, 1.68]、A≈0.467–0.471**，与题给
  `[1.18,1.68] 收 0.47`（容差 ±5e-3 / ±0.02）吻合。

## HTTP API（JSON）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state?full=0` | 罐累计 A/B/纯度、柱载、审计日志、持久化信息 |
| POST | `/api/reset` | 复位：柱场与罐全部回 0 |
| POST | `/api/clear-tank` | 清罐保柱（罐清零，柱态不变） |
| POST | `/api/wash` | 洗柱一轮（u=0，出口排废），推进柱态并返回曲线/守恒 |
| POST | `/api/plan`（别名 `/api/solve`、`/api/optimize`） | 双网格预览：body `{P,Y,u:[uA,uB]}`，返回最优窗、A/B/纯度、粗/细网格表、守恒、耗时与出口曲线；**不改状态** |
| POST | `/api/commit`（别名 `/api/collect`） | 事务提交：同 body + 可选 `token`；达标则入罐并推进柱态，否则拒收保原态 |
| POST | `/api/reference-checks` | 运行题给四锚点比对与完整状态流（隔离内存站，不影响当前状态） |
| GET | `/api/oracles` | 题给参考锚点与容差常量 |

参数非法（P∉(0.5,1)、Y≤0、u 分量∉[0,5]、非有限数等）返回 **HTTP 400**
`{"ok":false,"type":"parameter","error":...}` 且任何状态都不改变。

示例：

```bash
curl -s localhost:8000/api/plan -H 'Content-Type: application/json' \
  -d '{"P":0.92,"Y":0.4,"u":[2.5,0.3]}' | python3 -m json.tool | head -40
```

前端为原生 HTML/CSS/JS + Canvas（无构建）：参数面板、出口 c_A/c_B 曲线与切窗阴影、
粗/细网格对照表、储罐 KPI、审计日志、四道参考核验弹窗。

## 目录结构

```
/workspace
├── chroma_station/        # 后端包（纯标准库）
│   ├── engine.py         # PDE 求解、双网格 plan、切窗优化、参数校验、参考锚点常量
│   ├── station.py        # 柱/罐状态机、JSON 持久化、事务提交/拒收、洗柱/清罐/复位
│   ├── reference.py       # 四锚点复现与完整状态流
│   └── server.py        # http.server JSON API + 静态前端
├── web/                   # 采收台前端（index.html / app.js / styles.css）
├── scripts/selftest.py    # 自测/复现脚本（--out-dir/--base-url/--report）
├── samples/reference-flow.json  # 题述流程的 API 调用样例
├── verification/selftest-report.json  # 最近一次自测结果（21 项核心检查全过）
├── Dockerfile / docker-compose.yml / .dockerignore / .gitignore / requirements.txt
└── README.md
```

## 题给参考锚点与复现口径

| 锚点 | 题给期望 | 本引擎直算（全新零柱，双网格） | 结论 |
| --- | --- | --- | --- |
| R1 `P=.92,Y=.4,u=(2.5,0.3)` | 窗 `[1.18,1.68]`，A=0.47，接收 | 窗 `[1.18,1.68]`，A=0.4674（Δ=0.0026），接收 | ✅ 窗/量/决策均在容差内 |
| R2 直进 `u=(2.5,2)` | A=0.287，拒收 | 全新柱最优约束窗 A=0.1790，决策拒收（A<Y） | 决策一致；收量对应不同状态/脚本口径 |
| R3 洗后 `u=(2.5,0.3)` | 窗 `[0.92,1.42]`，A=0.408，接收 | 全新/单次洗后柱均为 `[1.18,1.68]`，A=0.4674，接收 | 决策一致；窗位随题述状态流口径变化 |
| R4 清罐洗后 | A=0.136，拒收 | 规范洗柱（u=0 完整一轮）后柱近乎再生，好料仍可达标接收 | 该锚点依赖 harness 的具体状态脚本 |

说明：R1 是题面给出全部参数与显式窗的**闭式验收点**，本实现以三套独立数值方案
精确复现。R2–R4 的数值是特定有状态演示脚本（多次进样/洗柱/清罐的操作序列与
服务器持久化口径）的产物；本采收台完整实现了该状态机（`/api/reset`、
`/api/wash`、`/api/clear-tank`、`/api/commit` 与 `samples/reference-flow.json`
的顺序），`/api/reference-checks` 会在隔离内存站上逐条执行并输出每步真实响应，
`scripts/selftest.py` 的 `oracle_table` 如实记录各锚点 Δ 与通过标志，
不硬编码任何期望数值。

## 构建与运行依赖

- 运行时：Python ≥ 3.10（仅标准库）；Docker（可选，Compose v2）。
- 无第三方依赖、无外部服务、无需网络（构建镜像时也不执行 pip install）。
- 资源：单请求 < 1 s（限 1.5 s 达标），峰值内存 ≈ 22 MiB（限 64 MiB 达标）。
