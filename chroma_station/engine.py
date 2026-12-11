"""色谱采收台核心引擎（纯标准库，无第三方依赖）。

两相竞争吸附色谱模型（A 为目标产物，a_A=1；B 为慢脱杂，a_B=3）：

    ∂c_i/∂t + ∂c_i/∂x = 0.02 ∂²c_i/∂x² - ∂q_i/∂t
    ∂q_i/∂t = 10 * ( a_i c_i / (1 + c_A + c_B) - q_i )

左边界（x=0，Danckwerts 进样通量）： c_i - 0.02 c_{i,x} = u_i(t)
右边界（x=1，零梯度）：             c_{i,x} = 0

每轮时间区间 t∈[0, 2.5]；进样仅在 t<0.4 时 u_i 非零（脉冲进料），其余时间为 0。
洗柱即 u_A=u_B=0 的一轮，出口全部排废。

离散：单元中心有限体积 + Crank-Nicolson 输运（三对角 Thomas 求解，矩阵常系数
一次性分解），吸附 ODE 用冻结当前 c 的指数精确更新并把 q 增量一致地并入 c 的
CN 右端，因此 ∫(c+q)dx 的变化与净进出通量在离散意义下严格守恒（残差~浮点误差）。

切窗优化：在出口时间序列上枚举时长 ≤ MAX_WINDOW(=0.5) 的单窗 [a,b]，要求窗内
A 占比 A/(A+B) ≥ P，取 A 积分 ∫_a^b c_A(1,t)dt 最大者。题目四个参考工况中两个
显式窗宽均为 0.5，最优窗均在长度上界处饱和。
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---- 题设常量 ----------------------------------------------------------------
D = 0.02                 # 轴向弥散系数
KAP = 10.0               # 吸附动力学速率
A_A = 1.0                # A 的 Langmuir 系数（快组分，目标产物）
A_B = 3.0                # B 的 Langmuir 系数（慢脱杂组分）
T_END = 2.5              # 每轮时长
PULSE = 0.4              # 进样脉冲时长（t < PULSE 进料）
MAX_WINDOW = 0.5         # 单窗切阀最大时长（题设“窗长 ≤ 0.5”，两个参考窗均恰为 0.5）
P_MIN = 0.5              # 罐纯 P 开区间下界
P_MAX = 1.0              # 罐纯 P 开区间上界
U_MAX = 5.0              # 进样浓度分量上界
AMOUNT_TOL = 5e-3        # 参考数值容差：收量
WINDOW_TOL = 0.02        # 参考数值容差：窗端点
BALANCE_TOL = 1e-7       # 质量守恒容差


class ParameterError(ValueError):
    """参数非法（坏参）；调用方应拒收并保持原态。"""


# ---- 参数校验 ----------------------------------------------------------------
def validate_purity(P: Any) -> float:
    if isinstance(P, bool) or not isinstance(P, (int, float)) or not math.isfinite(P):
        raise ParameterError("罐纯 P 必须是 (0.5,1) 内的有限数")
    P = float(P)
    if not (P_MIN < P < P_MAX):
        raise ParameterError(f"罐纯 P={P:g} 必须满足 0.5 < P < 1")
    return P


def validate_target(Y: Any) -> float:
    if isinstance(Y, bool) or not isinstance(Y, (int, float)) or not math.isfinite(Y):
        raise ParameterError("收量 Y 必须是 >0 的有限数")
    Y = float(Y)
    if Y <= 0.0:
        raise ParameterError(f"收量 Y={Y:g} 必须 > 0")
    return Y


def validate_feed(u: Sequence[Any]) -> Tuple[float, float]:
    try:
        ua, ub = float(u[0]), float(u[1])  # type: ignore[index]
    except (TypeError, IndexError, ValueError) as exc:
        raise ParameterError("进样 u 必须是 [u_A, u_B] 二元组") from exc
    if not (math.isfinite(ua) and math.isfinite(ub)):
        raise ParameterError("进样 u 分量必须为有限数")
    for name, v in (("u_A", ua), ("u_B", ub)):
        if not (0.0 <= v <= U_MAX):
            raise ParameterError(f"{name}={v:g} 超出 [0,5]")
    return ua, ub


def validate_grid(N: int) -> int:
    if not isinstance(N, int) or N < 8:
        raise ParameterError("网格格数 N 必须是 ≥8 的整数")
    return N


# ---- 三对角 Thomas（纯 Python） ----------------------------------------------
def _thomas_factor(lower: List[float], diag: List[float], upper: List[float]
                   ) -> Tuple[List[float], List[float]]:
    """对三对角矩阵做 LU 分解（覆盖 diag' 与上对角乘子 cp）。"""
    n = len(diag)
    cp = [0.0] * n
    dp = [0.0] * n
    dp[0] = diag[0]
    cp[0] = upper[0] / dp[0] if n > 1 else 0.0
    for i in range(1, n):
        dp[i] = diag[i] - lower[i] * cp[i - 1]
        if i < n - 1:
            cp[i] = upper[i] / dp[i]
    return cp, dp


def _thomas_solve(lower: List[float], cp: List[float], dp: List[float],
                  rhs: List[float]) -> List[float]:
    n = len(rhs)
    y = [0.0] * n
    y[0] = rhs[0] / dp[0]
    for i in range(1, n):
        y[i] = (rhs[i] - lower[i] * y[i - 1]) / dp[i]
    x = [0.0] * n
    x[-1] = y[-1]
    for i in range(n - 2, -1, -1):
        x[i] = y[i] - cp[i] * x[i + 1]
    return x


class _Operator:
    __slots__ = ("N", "dt", "dx", "lo", "di", "up", "mlo", "mdi", "mup",
                 "plo", "pdi", "pup", "cp", "dp", "b0")

    def __init__(self, N: int, dt: float):
        self.N = N
        self.dt = dt
        dx = 1.0 / N
        self.dx = dx
        al = 0.5 + D / dx          # 内面通量左系数
        be = 0.5 - D / dx          # 内面通量右系数
        lo = [0.0] * N
        di = [0.0] * N
        up = [0.0] * N
        di[0] = -al / dx
        up[0] = -be / dx
        for i in range(1, N - 1):
            lo[i] = al / dx
            di[i] = -2.0 * D / (dx * dx)
            up[i] = -be / dx
        lo[N - 1] = al / dx
        di[N - 1] = (be - 1.0) / dx
        self.lo, self.di, self.up = lo, di, up
        h = 0.5 * dt
        self.mlo = [-h * v for v in lo]
        self.mdi = [1.0 - h * v for v in di]
        self.mup = [-h * v for v in up]
        self.plo = [h * v for v in lo]
        self.pdi = [1.0 + h * v for v in di]
        self.pup = [h * v for v in up]
        self.cp, self.dp = _thomas_factor(self.mlo, self.mdi, self.mup)
        self.b0 = 1.0 / dx

    def apply_P(self, c: List[float]) -> List[float]:
        """(I + dt/2 A) c。"""
        N = self.N
        pdi, plo, pup = self.pdi, self.plo, self.pup
        r = [pdi[i] * c[i] for i in range(N)]
        r[0] += pup[0] * c[1]
        r[N - 1] += plo[N - 1] * c[N - 2]
        for i in range(1, N - 1):
            r[i] += plo[i] * c[i - 1] + pup[i] * c[i + 1]
        return r

    def solve_cn(self, rhs: List[float]) -> List[float]:
        return _thomas_solve(self.mlo, self.cp, self.dp, rhs)


_OP_CACHE: Dict[Tuple[int, float], _Operator] = {}


def get_operator(N: int, dt: float) -> _Operator:
    key = (N, round(dt, 12))
    op = _OP_CACHE.get(key)
    if op is None:
        op = _Operator(N, dt)
        _OP_CACHE[key] = op
    return op


# ---- 列状态 ------------------------------------------------------------------
def fresh_state(N: int) -> Dict[str, List[float]]:
    z = [0.0] * N
    return {"cA": z[:], "qA": z[:], "cB": z[:], "qB": z[:]}


def clone_state(state: Optional[Dict[str, Sequence[float]]]) -> Dict[str, List[float]]:
    if state is None:
        raise ParameterError("缺少列状态")
    return {k: list(state[k]) for k in ("cA", "qA", "cB", "qB")}  # type: ignore[index]


def downsample_state(state: Dict[str, List[float]], N_new: int) -> Dict[str, List[float]]:
    """把 N_old 单元状态按相邻配对平均到 N_new（N_old 须为 N_new 的整数倍）。"""
    N_old = len(state["cA"])
    if N_old == N_new:
        return clone_state(state)
    if N_old % N_new != 0:
        # 退化为线性重采样（按单元中心）
        return _resample_state(state, N_new)
    ratio = N_old // N_new
    out = {}
    for k in ("cA", "qA", "cB", "qB"):
        src = state[k]
        dst = [0.0] * N_new
        for i in range(N_new):
            s = i * ratio
            acc = 0.0
            for j in range(s, s + ratio):
                acc += src[j]
            dst[i] = acc / ratio
        out[k] = dst
    return out


def _resample_state(state: Dict[str, List[float]], N_new: int) -> Dict[str, List[float]]:
    N_old = len(state["cA"])
    out = {}
    for k in ("cA", "qA", "cB", "qB"):
        src = state[k]
        dst = []
        for i in range(N_new):
            x = (i + 0.5) / N_new * N_old - 0.5  # 源单元索引（中心对齐）
            i0 = int(math.floor(x))
            frac = x - i0
            if i0 < 0:
                dst.append(src[0])
            elif i0 >= N_old - 1:
                dst.append(src[-1])
            else:
                dst.append(src[i0] * (1 - frac) + src[i0 + 1] * frac)
        out[k] = dst
    return out


def column_mass(state: Dict[str, List[float]], dx: float) -> Tuple[float, float]:
    mA = dx * sum(state["cA"]) + dx * sum(state["qA"])
    mB = dx * sum(state["cB"]) + dx * sum(state["qB"])
    return mA, mB


# ---- 单轮模拟 ----------------------------------------------------------------
def _feed(t: float, u: float) -> float:
    return u if t < PULSE - 1e-12 else 0.0


def simulate(uA: float, uB: float,
             N: int = 256,
             dt: Optional[float] = None,
             T: float = T_END,
             state: Optional[Dict[str, Sequence[float]]] = None,
             return_state: bool = True) -> Dict[str, Any]:
    """运行一轮 [0,T]。

    state 为 None 时从全零新柱开始；否则在给定列状态上继续（不修改入参）。
    返回出口序列、质量守恒诊断与末态。
    """
    t_start = time.perf_counter()
    validate_feed((uA, uB))
    validate_grid(N)
    if dt is None:
        dt = 0.005 if N <= 128 else 0.0025
    if dt <= 0 or T <= 0:
        raise ParameterError("时间步长与时长必须为正")
    nsteps = int(round(T / dt))
    dt = T / nsteps  # 精确整除，避免累积误差
    op = get_operator(N, dt)
    dx = op.dx

    if state is None:
        cA = [0.0] * N; qA = [0.0] * N
        cB = [0.0] * N; qB = [0.0] * N
    else:
        st = clone_state(state)
        if len(st["cA"]) != N:
            st = downsample_state(st, N)
        cA, qA, cB, qB = st["cA"], st["qA"], st["cB"], st["qB"]

    mA0, mB0 = column_mass({"cA": cA, "qA": qA, "cB": cB, "qB": qB}, dx)

    times = [0.0]
    outA = [cA[-1]]
    outB = [cB[-1]]
    inA = inB = 0.0
    rf = math.exp(-KAP * dt)
    one_minus_rf = 1.0 - rf

    for n in range(nsteps):
        tn = n * dt
        tn1 = (n + 1) * dt
        ua_n = _feed(tn, uA); ua_n1 = _feed(tn1, uA)
        ub_n = _feed(tn, uB); ub_n1 = _feed(tn1, uB)

        # 吸附更新（c 冻结在 n 步；指数精确解），得到 q 增量
        dqA = [0.0] * N
        dqB = [0.0] * N
        for i in range(N):
            denom = 1.0 + cA[i] + cB[i]
            qsA = A_A * cA[i] / denom
            qsB = A_B * cB[i] / denom
            dqA[i] = (qsA - qA[i]) * one_minus_rf
            dqB[i] = (qsB - qB[i]) * one_minus_rf
            qA[i] += dqA[i]
            qB[i] += dqB[i]

        # CN 输运：(I - dt/2 A) c^{n+1} = (I + dt/2 A) c^n + dt/2 (b u_n + b u_n1) - dq
        rhsA = op.apply_P(cA)
        rhsB = op.apply_P(cB)
        btermA = 0.5 * dt * op.b0 * (ua_n + ua_n1)
        btermB = 0.5 * dt * op.b0 * (ub_n + ub_n1)
        for i in range(N):
            rhsA[i] -= dqA[i]
            rhsB[i] -= dqB[i]
        rhsA[0] += btermA
        rhsB[0] += btermB
        cA = op.solve_cn(rhsA)
        cB = op.solve_cn(rhsB)

        inA += dt * 0.5 * (ua_n + ua_n1)
        inB += dt * 0.5 * (ub_n + ub_n1)
        times.append(tn1)
        outA.append(cA[-1])
        outB.append(cB[-1])

    mA1, mB1 = column_mass({"cA": cA, "qA": qA, "cB": cB, "qB": qB}, dx)
    outIntA = _trapezoid(times, outA)
    outIntB = _trapezoid(times, outB)
    balA = (mA1 - mA0) - (inA - outIntA)
    balB = (mB1 - mB0) - (inB - outIntB)
    elapsed = time.perf_counter() - t_start

    res: Dict[str, Any] = {
        "N": N, "dt": dt, "T": T, "uA": uA, "uB": uB,
        "t": times, "outA": outA, "outB": outB,
        "inA": inA, "inB": inB, "outIntA": outIntA, "outIntB": outIntB,
        "massA0": mA0, "massA1": mA1, "massB0": mB0, "massB1": mB1,
        "balanceA": balA, "balanceB": balB,
        "balance_max": max(abs(balA), abs(balB)),
        "elapsed_ms": elapsed * 1000.0,
    }
    if return_state:
        res["state"] = {"cA": cA, "qA": qA, "cB": cB, "qB": qB}
    return res


def _trapezoid(t: Sequence[float], y: Sequence[float]) -> float:
    total = 0.0
    for i in range(1, len(t)):
        total += 0.5 * (y[i - 1] + y[i]) * (t[i] - t[i - 1])
    return total


def cumulative_series(res: Dict[str, Any]) -> Tuple[List[float], List[float], List[float]]:
    """返回时间轴与 A、B 的梯形累积出口量。"""
    t = res["t"]
    a = res["outA"]; b = res["outB"]
    n = len(t)
    cA = [0.0] * n
    cB = [0.0] * n
    for i in range(1, n):
        dt = t[i] - t[i - 1]
        cA[i] = cA[i - 1] + 0.5 * (a[i - 1] + a[i]) * dt
        cB[i] = cB[i - 1] + 0.5 * (b[i - 1] + b[i]) * dt
    return list(t), cA, cB


# ---- 切窗优化 ----------------------------------------------------------------
def optimize_window(res: Dict[str, Any], P: float,
                     max_len: float = MAX_WINDOW,
                     min_len: float = 0.0) -> Optional[Dict[str, Any]]:
    """枚举长度 ∈ [min_len, max_len] 的单窗，满足 A 占比≥P，最大化 A 量。

    返回 {A,B,purity,start,end,length}；若无可行窗返回 None。
    端点落在仿真时间网格上（dt≤0.005，远严于 ±0.02 容差）。
    """
    P = validate_purity(P)
    if max_len <= 0 or min_len < 0 or min_len > max_len:
        raise ParameterError("窗长区间非法")
    t, cA, cB = cumulative_series(res)
    M = len(t)
    dt = t[1] - t[0] if M > 1 else 0.0
    kmax = int(math.floor(max_len / dt + 1e-9))
    kmin = int(math.ceil(min_len / dt - 1e-9)) if min_len > 0 else 1
    best: Optional[Dict[str, Any]] = None
    # 固定右端 j，左端 i 范围 [j-kmax, j-kmin]
    for j in range(1, M):
        lo_i = max(0, j - kmax)
        hi_i = j - kmin
        if hi_i < lo_i:
            continue
        cAj = cA[j]; cBj = cB[j]; tj = t[j]
        for i in range(lo_i, hi_i + 1):
            AA = cAj - cA[i]
            if AA <= 0.0:
                continue
            BB = cBj - cB[i]
            tot = AA + BB
            if tot <= 0.0:
                continue
            pur = AA / tot
            if pur + 1e-12 < P:
                continue
            if best is None or AA > best["A"] + 1e-15:
                best = {
                    "A": AA, "B": BB, "purity": pur,
                    "start": t[i], "end": tj, "length": tj - t[i],
                    "start_index": i, "end_index": j,
                }
    if best is not None:
        best["A"] = float(best["A"]); best["B"] = float(best["B"])
        best["purity"] = float(best["purity"])
        best["start"] = float(best["start"]); best["end"] = float(best["end"])
        best["length"] = float(best["length"])
    return best


# ---- 双网格方案（粗 128 预检 + 细 256 达标判定） ------------------------------
def plan(P: float, Y: float, u: Sequence[float],
         state: Optional[Dict[str, Sequence[float]]] = None,
         coarse_N: int = 128, coarse_dt: float = 0.005,
         fine_N: int = 256, fine_dt: float = 0.0025,
         max_len: float = MAX_WINDOW) -> Dict[str, Any]:
    """对当前列状态做一轮双网格模拟与切窗优化（纯预览，不改状态）。

    验收：细格存在满足 P 的窗且细格 A ≥ Y；粗/细窗与收量应一致（网格达标）。
    """
    P = validate_purity(P)
    Y = validate_target(Y)
    ua, ub = validate_feed(u)
    t0 = time.perf_counter()

    # 粗网格：若持久状态是 fine_N，则下采样；否则直接用给定状态（长度需匹配或可重采样）
    coarse_state = None
    if state is not None:
        coarse_state = downsample_state(clone_state(state), coarse_N) \
            if len(state["cA"]) != coarse_N else clone_state(state)
    rc = simulate(ua, ub, N=coarse_N, dt=coarse_dt, state=coarse_state)
    bc = optimize_window(rc, P, max_len)

    fine_state = clone_state(state) if state is not None else None
    if fine_state is not None and len(fine_state["cA"]) != fine_N:
        fine_state = downsample_state(fine_state, fine_N)
    rf = simulate(ua, ub, N=fine_N, dt=fine_dt, state=fine_state)
    bf = optimize_window(rf, P, max_len)

    fine_A = bf["A"] if bf else 0.0
    coarse_A = bc["A"] if bc else 0.0
    meets_y = bf is not None and fine_A >= Y - 1e-12
    # 网格一致性：窗端点差 ≤ 0.02（与题设容差同量级），收量相对差 ≤ 3%
    grid_ok = True
    grid_notes: List[str] = []
    if bc is None or bf is None:
        grid_ok = False
        grid_notes.append("某网格在 P 下无可行单窗")
    else:
        if abs(bc["start"] - bf["start"]) > WINDOW_TOL or abs(bc["end"] - bf["end"]) > WINDOW_TOL:
            grid_ok = False
            grid_notes.append("粗/细切窗端点不一致")
        denom = max(fine_A, 1e-9)
        if abs(coarse_A - fine_A) > max(0.01, 0.03 * denom):
            grid_ok = False
            grid_notes.append("粗/细收量偏差过大")
    accepted = bool(meets_y and grid_ok and rf["balance_max"] <= BALANCE_TOL)
    reasons = []
    if bf is None:
        reasons.append(f"细格在 P={P:g} 下无满足纯度的单窗")
    if bf is not None and not meets_y:
        reasons.append(f"细格最大 A 量 {fine_A:.4f} < 目标 Y={Y:g}")
    if not grid_ok:
        reasons.append("；".join(grid_notes) or "网格未达标")
    if rf["balance_max"] > BALANCE_TOL:
        reasons.append(f"质量守恒残差 {rf['balance_max']:.2e} 超限")

    return {
        "P": P, "Y": Y, "u": [ua, ub], "max_window": max_len,
        "accepted": accepted,
        "decision": "accept" if accepted else "reject",
        "reason": "；".join(reasons) if reasons else "细格达标且收量≥Y，可采收入罐",
        "coarse": _grid_summary(rc, bc),
        "fine": _grid_summary(rf, bf),
        "window": (None if bf is None else {
            "start": bf["start"], "end": bf["end"], "length": bf["length"],
            "A": bf["A"], "B": bf["B"], "purity": bf["purity"],
        }),
        "A": fine_A,
        "balance_max": rf["balance_max"],
        "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
        # 细格出口曲线（供绘图/复算）与细格末态（提交用）
        "fine_series": {"t": rf["t"], "outA": rf["outA"], "outB": rf["outB"],
                        "balance_max": rf["balance_max"]},
        "_fine_state": rf["state"],
    }


def _grid_summary(res: Dict[str, Any], best: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "N": res["N"], "dt": res["dt"],
        "balance_max": res["balance_max"],
        "balance_A": res["balanceA"], "balance_B": res["balanceB"],
        "inA": res["inA"], "inB": res["inB"],
        "outIntA": res["outIntA"], "outIntB": res["outIntB"],
        "elapsed_ms": res["elapsed_ms"],
        "window": None if best is None else {
            "start": best["start"], "end": best["end"], "length": best["length"],
            "A": best["A"], "B": best["B"], "purity": best["purity"],
        },
    }


# ---- 参考工况（题给四个验收点） ----------------------------------------------
REFERENCE_ORACLES: List[Dict[str, Any]] = [
    {
        "id": "R1-good-direct",
        "desc": "P=0.92,Y=0.4，新柱直进 u=(2.5,0.3)：最优窗 [1.18,1.68]，收 A 0.47，达标接收",
        "P": 0.92, "Y": 0.4, "u": [2.5, 0.3],
        "expect_window": [1.18, 1.68], "expect_A": 0.47, "expect_decision": "accept",
    },
    {
        "id": "R2-bad-direct",
        "desc": "直进高杂 B 料 u=(2.5,2)：最大 A 量 0.287 < Y=0.4，拒收保原态",
        "P": 0.92, "Y": 0.4, "u": [2.5, 2.0],
        "expect_A": 0.287, "expect_decision": "reject",
    },
    {
        "id": "R3-after-wash",
        "desc": "洗柱后再处理好料：切 [0.92,1.42]，收 A 0.408 ≥ Y，接收",
        "P": 0.92, "Y": 0.4, "u": [2.5, 0.3],
        "setup": "wash_before",
        "expect_window": [0.92, 1.42], "expect_A": 0.408, "expect_decision": "accept",
    },
    {
        "id": "R4-clear-tank-wash",
        "desc": "清罐并洗柱后：最大 A 量 0.136 < Y，拒收",
        "P": 0.92, "Y": 0.4, "u": [2.5, 0.3],
        "setup": "clear_tank_then_wash",
        "expect_A": 0.136, "expect_decision": "reject",
    },
]
