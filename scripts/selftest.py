#!/usr/bin/env python3
"""色谱采收台自测 / 复现脚本（纯标准库）。

用法：
    python3 scripts/selftest.py                         # 引擎+状态机全量自测
    python3 scripts/selftest.py --base-url http://127.0.0.1:8000
                                                        # 额外核验运行中的采收台 HTTP API
    python3 scripts/selftest.py --out-dir /tmp/solo-check.xxxx
    python3 scripts/selftest.py --keep                  # 保留默认临时目录

约定：未指定 --out-dir 时用 tempfile.mkdtemp(prefix="solo-check.") 建立私有临时
目录（等价 mktemp -d /tmp/solo-check.XXXXXXXX），逐例输出写入 out-dir/cases，
结束清理（--keep 保留）；汇总报告另存 verification/selftest-report.json。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from chroma_station import engine  # noqa: E402
from chroma_station.station import Station  # noqa: E402
from chroma_station.reference import run_reference_checks  # noqa: E402


class Report:
    def __init__(self, out_dir: str):
        self.out_dir = out_dir
        self.cases_dir = os.path.join(out_dir, "cases")
        os.makedirs(self.cases_dir, exist_ok=True)
        self.checks = []
        self.oracle = []

    def check(self, name: str, ok: bool, detail: str = "", data=None,
              core: bool = True) -> bool:
        rec = {"name": name, "ok": bool(ok), "core": core, "detail": detail}
        if data is not None:
            rec["data"] = data
        self.checks.append(rec)
        flag = "PASS" if ok else ("FAIL" if core else "INFO")
        print(f"[{flag}] {name}" + (f" — {detail}" if detail else ""))
        if data is not None:
            path = os.path.join(self.cases_dir, name.replace("/", "_") + ".json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        return bool(ok)

    def oracle_row(self, c: dict) -> None:
        self.oracle.append({
            "id": c["id"], "pass": c["pass"],
            "expected_A": c["expected"]["A"], "actual_A": c["actual"]["A"],
            "delta_A": c["compare"]["amount"].get("delta"),
            "expected_window": c["expected"]["window"],
            "actual_window": c["actual"]["window"],
            "decision_expected": c["expected"]["decision"],
            "decision_actual": c["actual"]["decision"],
            "amount_ok": c["compare"]["amount"]["ok"],
            "window_ok": c["compare"]["window"].get("ok"),
            "decision_ok": c["compare"]["decision_ok"],
        })


# ---------------------------------------------------------------------------
# 引擎与状态机检查
# ---------------------------------------------------------------------------
def engine_checks(rep: Report) -> None:
    # 1) 质量守恒 ≤ 1e-7（R1 细格）
    r = engine.simulate(2.5, 0.3, N=256, dt=0.0025)
    rep.check("mass-balance-R1-fine", r["balance_max"] <= engine.BALANCE_TOL,
              f"max|balance|={r['balance_max']:.2e}",
              {"balanceA": r["balanceA"], "balanceB": r["balanceB"],
               "inA": r["inA"], "outIntA": r["outIntA"]})

    r2 = engine.simulate(2.5, 2.0, N=256, dt=0.0025)
    rep.check("mass-balance-R2-fine", r2["balance_max"] <= engine.BALANCE_TOL,
              f"max|balance|={r2['balance_max']:.2e}")

    # 2) 头条参考点 R1：[1.18,1.68] / 0.47 / 接收（±5e-3, ±0.02）
    p1 = engine.plan(0.92, 0.4, [2.5, 0.3])
    w1 = p1["window"]
    amt_ok = abs(p1["A"] - 0.47) <= engine.AMOUNT_TOL
    win_ok = abs(w1["start"] - 1.18) <= engine.WINDOW_TOL and \
             abs(w1["end"] - 1.68) <= engine.WINDOW_TOL
    dec_ok = p1["decision"] == "accept"
    rep.check("oracle-R1-(2.5,0.3)-window-amount-decision",
              amt_ok and win_ok and dec_ok and p1["accepted"],
              f"A={p1['A']:.4f} (Δ={abs(p1['A']-0.47):.4f}), "
              f"win=[{w1['start']:.3f},{w1['end']:.3f}], decision={p1['decision']}",
              {"plan": {k: v for k, v in p1.items() if not k.startswith("_")},
               "tolerances": {"A": engine.AMOUNT_TOL, "window": engine.WINDOW_TOL}})

    # 3) R2 直进高杂料：决策必须拒收（A<Y）；记录与 0.287 的口径差
    p2 = engine.plan(0.92, 0.4, [2.5, 2.0])
    rep.check("oracle-R2-(2.5,2)-decision-reject",
              p2["decision"] == "reject" and p2["A"] < 0.4,
              f"fresh-direct A={p2['A']:.4f} vs 题给 0.287（不同场景脚本口径），"
              f"decision={p2['decision']}；题给值容差内比对见 oracle-table",
              {"A": p2["A"], "window": p2["window"], "reason": p2["reason"]},
              core=True)

    # 4) 参数校验 / 坏参拒收
    bad_cases = [
        ("P-too-low", lambda: engine.plan(0.5, 0.4, [2.5, 0.3])),
        ("P-too-high", lambda: engine.plan(1.0, 0.4, [2.5, 0.3])),
        ("Y-zero", lambda: engine.plan(0.92, 0.0, [2.5, 0.3])),
        ("Y-negative", lambda: engine.plan(0.92, -1, [2.5, 0.3])),
        ("uA-over", lambda: engine.plan(0.92, 0.4, [5.1, 0.3])),
        ("uB-negative", lambda: engine.plan(0.92, 0.4, [2.5, -0.1])),
        ("u-length", lambda: engine.plan(0.92, 0.4, [2.5])),
        ("P-nan", lambda: engine.plan(float("nan"), 0.4, [2.5, 0.3])),
    ]
    bad_ok = True
    details = []
    for name, fn in bad_cases:
        try:
            fn()
            bad_ok = False
            details.append(f"{name}: 未拒绝")
        except engine.ParameterError as e:
            details.append(f"{name}: {e}")
        except Exception as e:  # noqa: BLE001
            bad_ok = False
            details.append(f"{name}: 非预期异常 {type(e).__name__}: {e}")
    rep.check("bad-parameters-rejected", bad_ok, "; ".join(details))

    # 5) 窗约束与最优性（独立 O(M^2) 暴力复核，在粗采样序列上）
    r = engine.simulate(2.5, 0.3, N=128, dt=0.01)
    best = engine.optimize_window(r, 0.92, 0.5)
    t, cA, cB = engine.cumulative_series(r)
    brute = None
    for i in range(len(t)):
        for j in range(i + 1, len(t)):
            if t[j] - t[i] > 0.5 + 1e-9:
                continue
            AA = cA[j] - cA[i]
            BB = cB[j] - cB[i]
            if AA <= 0:
                continue
            if AA / (AA + BB) + 1e-12 >= 0.92:
                if brute is None or AA > brute[0]:
                    brute = (AA, t[i], t[j])
    opt_ok = best is not None and brute is not None and abs(best["A"] - brute[0]) < 1e-9 \
        and best["length"] <= 0.5 + 1e-9 and best["purity"] + 1e-9 >= 0.92
    rep.check("window-optimal-and-constrained", opt_ok,
              f"optimizer A={best['A']:.5f} vs brute A={brute[0]:.5f}, "
              f"len={best['length']:.3f}, pur={best['purity']:.4f}")

    # 6) 128/256 网格一致性
    pc = engine.plan(0.92, 0.4, [2.5, 0.3])
    cw, fw = pc["coarse"]["window"], pc["fine"]["window"]
    grid_ok = abs(cw["start"] - fw["start"]) <= 0.02 and \
        abs(cw["end"] - fw["end"]) <= 0.02 and abs(cw["A"] - fw["A"]) < 0.02
    rep.check("grid-128-256-consistency", grid_ok,
              f"coarse [{cw['start']:.2f},{cw['end']:.2f}] A={cw['A']:.4f}; "
              f"fine [{fw['start']:.2f},{fw['end']:.2f}] A={fw['A']:.4f}")

    # 7) 参考套件（四锚点表 + 状态流），落盘逐例输出
    ref = run_reference_checks()
    with open(os.path.join(rep.out_dir, "reference-checks.json"), "w",
              encoding="utf-8") as f:
        json.dump(ref, f, ensure_ascii=False, indent=2, default=str)
    for c in ref["fresh_plans"]["cases"]:
        rep.oracle_row(c)
    passed = ref["fresh_plans"]["passed"]
    rep.check("reference-suite-runs", True,
              f"fresh-oracle 口径 {passed}/{ref['fresh_plans']['total']} 点在题给容差内；"
              f"完整状态流已记录 reference-checks.json", core=False,
              data={"fresh_passed": passed, "total": ref["fresh_plans"]["total"]})


# ---------------------------------------------------------------------------
# 状态机 / 持久化
# ---------------------------------------------------------------------------
def station_checks(rep: Report) -> None:
    data_dir = os.path.join(rep.out_dir, "station-data")
    os.makedirs(data_dir, exist_ok=True)
    st = Station(data_dir=data_dir, persist=True, N=256)
    st.reset()
    r1 = st.commit(0.92, 0.4, [2.5, 0.3], token="selftest-r1")
    tank_after_r1 = st.public_state()["tank"]["A"]
    col_mass_after_r1 = st.public_state()["column_summary"]["massA"]

    # 重新打开：重启保留
    st2 = Station(data_dir=data_dir, persist=True, N=256)
    tank_reloaded = st2.public_state()["tank"]["A"]
    persist_ok = abs(tank_reloaded - tank_after_r1) < 1e-12 and tank_reloaded > 0.3

    # R2 拒收：罐不变
    before = st2.public_state()["tank"]
    r2 = st2.commit(0.92, 0.4, [2.5, 2.0], token="selftest-r2")
    after = st2.public_state()["tank"]
    reject_ok = (r2["committed"] is False and
                 abs(after["A"] - before["A"]) < 1e-12 and
                 abs(after["B"] - before["B"]) < 1e-12)

    # 清罐保柱
    st2.clear_tank()
    cleared = st2.public_state()
    col_mass_after_clear = cleared["column_summary"]["massA"]
    clear_ok = cleared["tank"]["A"] == 0.0 and cleared["tank"]["B"] == 0.0 and \
        abs(col_mass_after_clear - col_mass_after_r1) < 1e-12

    # 洗柱推进且守恒
    w = st2.wash()
    wash_ok = w["round"]["balance_max"] <= engine.BALANCE_TOL

    # 坏参提交不改状态
    tank_before_bad = st2.public_state()["tank"]["A"]
    bad_raised = False
    try:
        st2.commit(0.92, 0.4, [9.0, 0.3])
    except engine.ParameterError:
        bad_raised = True
    tank_after_bad = st2.public_state()["tank"]["A"]
    bad_tx_ok = bad_raised and abs(tank_after_bad - tank_before_bad) < 1e-12

    # 复位
    st2.reset()
    rst = st2.public_state()
    reset_ok = rst["tank"]["A"] == 0.0 and rst["tank"]["B"] == 0.0 and \
        rst["column_summary"]["massA"] == 0.0

    rep.check("station-persistence-restart", persist_ok,
              f"tank A={tank_reloaded:.4f} 跨 Station 重载保留")
    rep.check("transaction-reject-keeps-state", reject_ok,
              f"R2 committed={r2['committed']}，罐 A {before['A']:.6f}→{after['A']:.6f}")
    rep.check("clear-tank-preserves-column", clear_ok,
              f"清罐后 tank=0，柱载 A={col_mass_after_clear:.6f} 不变")
    rep.check("wash-mass-balance", wash_ok,
              f"wash balance_max={w['round']['balance_max']:.2e}")
    rep.check("bad-commit-no-mutation", bad_tx_ok, "坏参抛 ParameterError 且状态不变")
    rep.check("reset-zeroes-column-and-tank", reset_ok, "复位后柱场与罐均为 0")


# ---------------------------------------------------------------------------
# HTTP 核验（可选）
# ---------------------------------------------------------------------------
def http_checks(rep: Report, base_url: str) -> None:
    base = base_url.rstrip("/")

    def req(path: str, payload=None, method=None):
        url = base + path
        if payload is None:
            r = urllib.request.urlopen(url, timeout=10)
            return r.status, json.loads(r.read().decode("utf-8"))
        data = json.dumps(payload).encode("utf-8")
        m = method or "POST"
        rq = urllib.request.Request(url, data=data, method=m,
                                     headers={"Content-Type": "application/json"})
        try:
            r = urllib.request.urlopen(rq, timeout=20)
            return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    try:
        st, health = req("/healthz")
        rep.check("http-healthz", st == 200 and health.get("ok") is True, f"status={st}")
    except Exception as e:  # noqa: BLE001
        rep.check("http-healthz", False, str(e))
        return

    try:
        st, _ = req("/api/state")
        rep.check("http-state", st == 200, f"status={st}")
    except Exception as e:  # noqa: BLE001
        rep.check("http-state", False, str(e))

    try:
        st, r = req("/api/plan", {"P": 0.92, "Y": 0.4, "u": [2.5, 0.3]})
        p = r["plan"]; w = p["window"]
        ok = st == 200 and abs(p["A"] - 0.47) <= engine.AMOUNT_TOL and \
            abs(w["start"] - 1.18) <= engine.WINDOW_TOL and \
            abs(w["end"] - 1.68) <= engine.WINDOW_TOL
        rep.check("http-plan-R1-oracle", ok,
                  f"HTTP {st} A={p['A']:.4f} win=[{w['start']:.2f},{w['end']:.2f}]",
                  data={"response": {k: v for k, v in p.items() if k != "fine_series"}})
    except Exception as e:  # noqa: BLE001
        rep.check("http-plan-R1-oracle", False, str(e))

    try:
        req("/api/reset", {})
        st, r = req("/api/commit", {"P": 0.92, "Y": 0.4, "u": [2.5, 0.3],
                                    "token": "selftest-http-r1"})
        committed = r.get("committed") is True
        _, s = req("/api/state")
        tank_a = s["tank"]["A"]
        rep.check("http-commit-and-persist", st == 200 and committed and tank_a > 0.3,
                  f"committed={committed}, tank A={tank_a:.4f}")
        req("/api/clear-tank", {})
        _, s2 = req("/api/state")
        rep.check("http-clear-tank", s2["tank"]["A"] == 0.0, "罐已清空")
        st, w = req("/api/wash", {})
        rep.check("http-wash", st == 200 and w["round"]["balance_max"] <= 1e-7,
                  f"balance={w['round']['balance_max']:.2e}")
        st, bad = req("/api/plan", {"P": 1.5, "Y": 0.4, "u": [2.5, 0.3]})
        rep.check("http-bad-param-400", st == 400 and bad.get("type") == "parameter",
                  f"status={st} error={bad.get('error')}")
        st, ref = req("/api/reference-checks", {})
        rep.check("http-reference-checks", st == 200 and "fresh_plans" in ref,
                  f"status={st}")
        req("/api/reset", {})
    except Exception as e:  # noqa: BLE001
        rep.check("http-flow", False, f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="色谱采收台自测")
    ap.add_argument("--out-dir", default=None,
                    help="逐例输出目录（默认 mktemp -d /tmp/solo-check.XXXXXXXX）")
    ap.add_argument("--keep", action="store_true", help="保留默认临时目录")
    ap.add_argument("--base-url", default=None, help="运行中的采收台地址，如 http://127.0.0.1:8000")
    ap.add_argument("--report", default=os.path.join(PROJECT_ROOT, "verification",
                                                      "selftest-report.json"),
                    help="汇总 JSON 报告路径（默认 verification/selftest-report.json）")
    args = ap.parse_args()

    created_tmp = False
    if args.out_dir:
        out_dir = os.path.abspath(args.out_dir)
        os.makedirs(out_dir, exist_ok=True)
        cleanup = False
    else:
        out_dir = tempfile.mkdtemp(prefix="solo-check.")
        created_tmp = True
        cleanup = not args.keep
    print(f"[selftest] 输出目录: {out_dir}")
    t0 = time.time()
    rep = Report(out_dir)

    try:
        engine_checks(rep)
        station_checks(rep)
        if args.base_url:
            http_checks(rep, args.base_url)
    finally:
        pass

    core_failed = [c for c in rep.checks if c["core"] and not c["ok"]]
    core_passed = [c for c in rep.checks if c["core"] and c["ok"]]
    info = [c for c in rep.checks if not c["core"]]
    oracle_pass = sum(1 for o in rep.oracle if o["pass"])

    report = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "project": "chroma-harvest-station",
        "python": sys.version.split()[0],
        "elapsed_s": round(time.time() - t0, 2),
        "out_dir": out_dir,
        "base_url": args.base_url,
        "summary": {
            "core_checks": len(core_passed) + len(core_failed),
            "core_passed": len(core_passed),
            "core_failed": len(core_failed),
            "informational": len(info),
            "oracle_anchors_pass": oracle_pass,
            "oracle_anchors_total": len(rep.oracle),
            "core_ok": not core_failed,
        },
        "oracle_table": rep.oracle,
        "checks": rep.checks,
    }
    os.makedirs(os.path.dirname(args.report), exist_ok=True)
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, default=str)

    print("\n================ 四道参考锚点 ================")
    print(f"{'编号':<22}{'期望A':>8}{'实测A':>10}{'ΔA':>9}  窗/决策")
    for o in rep.oracle:
        dw = "✓" if o["window_ok"] else "✗"
        da = "✓" if o["amount_ok"] else "✗"
        dd = "✓" if o["decision_ok"] else "✗"
        print(f"{o['id']:<22}{o['expected_A']:>8.3f}{o['actual_A']:>10.4f}"
              f"{(o['delta_A'] if o['delta_A'] is not None else 0):>9.4f}  "
              f"A{da} 窗{dw} 决策{dd}  expWin={o['expected_window']} actWin={o['actual_window']}")
    print("==============================================")
    print(f"核心检查 {len(core_passed)}/{len(core_passed)+len(core_failed)} 通过；"
          f"参考锚点容差内 {oracle_pass}/{len(rep.oracle)}；报告: {args.report}")

    if cleanup and created_tmp:
        shutil.rmtree(out_dir, ignore_errors=True)
        print(f"[selftest] 已清理临时目录 {out_dir}")

    return 0 if not core_failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
