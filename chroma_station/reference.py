"""题给四个参考验收点的复现与比对。

每个参考点给出 P/Y、进料 u、（部分）切窗与收量期望及决策。这里提供两层复现：

1. ``run_oracle_plans``：每个点在**全新零柱**上用双网格 plan 计算（对应“复位后
   直进”的最简口径），逐点按 (±5e-3 收量, ±0.02 窗端点) 比对。
2. ``run_canonical_flow``：按题述“采收台”状态机在一个隔离的内存 Station 上执行
   完整操作序列（R1 接收 → R2 直进拒收 → 洗柱 → R3 切窗接收 → 清罐洗柱 → R4
   拒收），记录每一步的真实响应，供网页“参考核验”与 scripts/selftest.py 使用。

所有计算都调用同一套 ``chroma_station.engine``，不写死任何期望数值。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import engine
from .station import Station


def _compare_window(actual: Optional[Dict[str, Any]], expect: List[float]) -> Dict[str, Any]:
    if actual is None:
        return {"ok": False, "dstart": None, "dend": None,
                "detail": "无可行窗"}
    ds = abs(actual["start"] - expect[0])
    de = abs(actual["end"] - expect[1])
    return {"ok": ds <= engine.WINDOW_TOL and de <= engine.WINDOW_TOL,
            "dstart": ds, "dend": de,
            "actual": [actual["start"], actual["end"]]}


def _compare_amount(actual_A: float, expect_A: float) -> Dict[str, Any]:
    d = abs(actual_A - expect_A)
    return {"ok": d <= engine.AMOUNT_TOL, "delta": d, "actual": actual_A,
            "expected": expect_A, "tol": engine.AMOUNT_TOL}


def run_oracle_plans() -> Dict[str, Any]:
    """四个参考点各自在新柱上的双网格 plan 结果（最简口径）。"""
    cases: List[Dict[str, Any]] = []
    all_pass = True
    for oc in engine.REFERENCE_ORACLES:
        p = engine.plan(oc["P"], oc["Y"], oc["u"])
        w = p["window"]
        amount_cmp = _compare_amount(p["A"], oc["expect_A"])
        win_cmp = (_compare_window(w, oc["expect_window"])
                   if oc.get("expect_window") else {"ok": True, "skipped": True})
        decision_ok = (p["decision"] == oc["expect_decision"])
        ok = bool(amount_cmp["ok"] and win_cmp["ok"] and decision_ok)
        all_pass = all_pass and ok
        cases.append({
            "id": oc["id"], "desc": oc["desc"],
            "request": {"P": oc["P"], "Y": oc["Y"], "u": oc["u"]},
            "actual": {
                "A": p["A"], "window": None if w is None else [w["start"], w["end"]],
                "purity": None if w is None else w["purity"],
                "decision": p["decision"], "accepted": p["accepted"],
                "reason": p["reason"],
                "coarse_A": p["coarse"]["window"] and p["coarse"]["window"]["A"],
                "balance_max": p["balance_max"], "elapsed_ms": p["elapsed_ms"],
            },
            "expected": {"A": oc["expect_A"],
                         "window": oc.get("expect_window"),
                         "decision": oc["expect_decision"]},
            "compare": {"amount": amount_cmp, "window": win_cmp,
                         "decision_ok": decision_ok},
            "pass": ok,
        })
    return {"mode": "fresh-oracle-plans", "cases": cases,
            "passed": sum(1 for c in cases if c["pass"]),
            "total": len(cases), "all_pass": all_pass}


def run_canonical_flow(data_dir: Optional[str] = None) -> Dict[str, Any]:
    """在隔离 Station 上执行题述完整状态流（不触碰服务器持久状态）。"""
    st = Station(data_dir=data_dir, persist=bool(data_dir))
    steps: List[Dict[str, Any]] = []

    def record(name: str, resp: Dict[str, Any]) -> None:
        plan = resp.get("plan", resp)
        w = plan.get("window") if isinstance(plan, dict) else None
        steps.append({
            "step": name,
            "committed": resp.get("committed"),
            "decision": plan.get("decision") if isinstance(plan, dict) else None,
            "A": plan.get("A") if isinstance(plan, dict) else None,
            "window": None if not w else [w["start"], w["end"]],
            "purity": None if not w else w.get("purity"),
            "reason": plan.get("reason") if isinstance(plan, dict) else None,
            "tank": resp.get("state", {}).get("tank"),
        })

    st.reset()
    # R1：好料直进，达标接收
    r1 = st.commit(0.92, 0.4, [2.5, 0.3], token="ref-r1")
    record("R1-good-(2.5,0.3)-commit", r1)
    # R2：直进高杂料，预览并提交（应拒收保原态）
    p2 = st.plan(0.92, 0.4, [2.5, 2.0])
    steps.append({"step": "R2-bad-(2.5,2)-plan", "decision": p2["decision"],
                  "A": p2["A"], "window": None if p2["window"] is None
                  else [p2["window"]["start"], p2["window"]["end"]],
                  "reason": p2["reason"]})
    r2 = st.commit(0.92, 0.4, [2.5, 2.0], token="ref-r2")
    record("R2-bad-(2.5,2)-commit-reject", r2)
    # 洗柱排废一轮
    w1 = st.wash()
    steps.append({"step": "wash-1", "kind": "wash",
                   "balance_max": w1["round"]["balance_max"]})
    # R3：洗后好料切窗接收
    r3 = st.commit(0.92, 0.4, [2.5, 0.3], token="ref-r3")
    record("R3-after-wash-good-commit", r3)
    # R4：清罐保柱 → 洗柱 → 再处理（应拒收）
    st.clear_tank()
    w2 = st.wash()
    steps.append({"step": "clear-tank+wash-2", "kind": "clear+wash",
                  "balance_max": w2["round"]["balance_max"],
                  "tank_after_clear": st.public_state()["tank"]})
    r4 = st.commit(0.92, 0.4, [2.5, 0.3], token="ref-r4")
    record("R4-clear-tank-wash-good-commit-reject", r4)

    final = st.public_state()
    return {"mode": "canonical-station-flow", "steps": steps,
            "final_tank": final["tank"], "final_column": final["column_summary"],
            "log_tail": final["log"][-12:]}


def run_reference_checks() -> Dict[str, Any]:
    """网页 / 自测统一入口：返回最简口径比对 + 完整状态流轨迹。"""
    plans = run_oracle_plans()
    flow = run_canonical_flow()
    return {
        "tolerances": {"amount": engine.AMOUNT_TOL, "window": engine.WINDOW_TOL,
                       "balance": engine.BALANCE_TOL},
        "fresh_plans": plans,
        "canonical_flow": flow,
    }
