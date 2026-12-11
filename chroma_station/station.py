"""采收台会话状态机：柱场 + 罐 + 审计日志，JSON 文件持久化（重启保留）。

事务语义（题设）：
- plan 只是在当前柱态上做双网格预览，绝不改状态；
- commit 重新确定性计算；仅当细格达标且 A≥Y、参数合法时，才把细格末态写入柱、
  把切窗 A/B 入罐并落盘；否则（不达标或坏参）柱与罐保持原态。
- clear_tank 只清罐、保柱；reset 柱罐全清（回到题设初态 0）。
- wash 执行一轮 u=0 排废，柱态前进，出口不入罐。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import engine

SCHEMA = "chroma-harvest/1"
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def default_data_dir() -> str:
    d = os.environ.get("CHROMA_DATA_DIR") or os.environ.get("DATA_DIR")
    if d:
        return d
    candidate = os.path.join(PROJECT_ROOT, ".data")
    try:
        os.makedirs(candidate, exist_ok=True)
        test = os.path.join(candidate, ".write-test")
        with open(test, "w") as f:
            f.write("ok")
        os.remove(test)
        return candidate
    except OSError:
        return os.path.join(os.getcwd(), ".chroma-data")


class Station:
    def __init__(self, data_dir: Optional[str] = None, N: int = 256,
                 persist: bool = True):
        self.N = N
        self.data_dir = data_dir or default_data_dir()
        self.persist = persist
        self._lock = threading.RLock()
        self._idempotency: Dict[str, Dict[str, Any]] = {}
        self.state: Dict[str, Any] = self._fresh_state()
        if persist:
            os.makedirs(self.data_dir, exist_ok=True)
            self.path = os.path.join(self.data_dir, "station-state.json")
            self._load()
        else:
            self.path = None

    # ---- 持久化 -------------------------------------------------------------
    def _fresh_state(self) -> Dict[str, Any]:
        z = [0.0] * self.N
        return {
            "schema": SCHEMA,
            "seq": 0,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "column": {"N": self.N, "cA": z[:], "qA": z[:], "cB": z[:], "qB": z[:]},
            "tank": {"A": 0.0, "B": 0.0, "batches": 0, "accepted": 0, "rejected": 0},
            "log": [],
        }

    def _load(self) -> None:
        if not os.path.exists(self.path):
            self._save_locked()
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("schema") != SCHEMA or "column" not in data:
                raise ValueError("state schema mismatch")
            # 校验数组长度
            N = data["column"]["N"]
            for k in ("cA", "qA", "cB", "qB"):
                if len(data["column"][k]) != N:
                    raise ValueError(f"column field {k} length mismatch")
            self.state = data
            self.N = N
        except (OSError, ValueError, json.JSONDecodeError):
            # 损坏状态不阻塞启动：备份后回到初态
            bak = self.path + ".corrupt-" + uuid.uuid4().hex[:8]
            try:
                os.replace(self.path, bak)
            except OSError:
                pass
            self.state = self._fresh_state()
            self._save_locked()

    def _save_locked(self) -> None:
        if not self.persist or self.path is None:
            return
        self.state["updated_at"] = _now_iso()
        tmp = self.path + ".tmp-" + uuid.uuid4().hex[:8]
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    # ---- 状态视图 -----------------------------------------------------------
    def column_state(self) -> Dict[str, List[float]]:
        col = self.state["column"]
        return {k: list(col[k]) for k in ("cA", "qA", "cB", "qB")}

    def public_state(self, full_column: bool = False) -> Dict[str, Any]:
        with self._lock:
            col = self.state["column"]
            dx = 1.0 / col["N"]
            mA = dx * (sum(col["cA"]) + sum(col["qA"]))
            mB = dx * (sum(col["cB"]) + sum(col["qB"]))
            tank = dict(self.state["tank"])
            tank["purity"] = (tank["A"] / (tank["A"] + tank["B"])) if (tank["A"] + tank["B"]) > 0 else None
            out = {
                "schema": SCHEMA,
                "updated_at": self.state.get("updated_at"),
                "seq": self.state["seq"],
                "N": col["N"],
                "tank": tank,
                "column_summary": {"massA": mA, "massB": mB, "cells": col["N"]},
                "log": list(self.state["log"][-50:]),
                "persisted": bool(self.persist and self.path),
                "data_dir": self.data_dir if self.persist else None,
            }
            if full_column:
                out["column"] = {k: list(col[k]) for k in ("cA", "qA", "cB", "qB")}
            return out

    # ---- 操作 ---------------------------------------------------------------
    def reset(self) -> Dict[str, Any]:
        with self._lock:
            self.state = self._fresh_state()
            self._idempotency.clear()
            self._save_locked()
            return self.public_state()

    def clear_tank(self) -> Dict[str, Any]:
        with self._lock:
            tank = self.state["tank"]
            removed = {"A": tank["A"], "B": tank["B"]}
            tank.update({"A": 0.0, "B": 0.0, "batches": 0, "accepted": 0, "rejected": 0})
            self._append_log_locked({
                "kind": "clear_tank", "ts": _now_iso(),
                "removed_A": removed["A"], "removed_B": removed["B"],
                "note": "清罐保柱",
            })
            self._save_locked()
            return self.public_state()

    def wash(self) -> Dict[str, Any]:
        with self._lock:
            N = self.state["column"]["N"]
            res = engine.simulate(0.0, 0.0, N=N,
                                  dt=0.0025 if N >= 256 else 0.005,
                                  state=self.column_state())
            self.state["column"] = {
                "N": N,
                "cA": res["state"]["cA"], "qA": res["state"]["qA"],
                "cB": res["state"]["cB"], "qB": res["state"]["qB"],
            }
            self.state["seq"] += 1
            entry = {
                "seq": self.state["seq"], "kind": "wash", "ts": _now_iso(),
                "u": [0.0, 0.0], "to": "waste",
                "balance_max": res["balance_max"],
                "outIntA": res["outIntA"], "outIntB": res["outIntB"],
                "elapsed_ms": res["elapsed_ms"],
                "note": "洗柱 u=0 排废",
            }
            self._append_log_locked(entry)
            self._save_locked()
            return {"state": self.public_state(), "round": _round_view(res, None)}

    def plan(self, P: float, Y: float, u: List[float]) -> Dict[str, Any]:
        """纯预览：不改状态。返回可 JSON 序列化的方案（含细格出口曲线）。"""
        with self._lock:
            st = self.column_state()
        p = engine.plan(P, Y, u, state=st)
        return _public_plan(p)

    def commit(self, P: float, Y: float, u: List[float],
               token: Optional[str] = None) -> Dict[str, Any]:
        """事务性提交一轮切窗采收。坏参抛 ParameterError（状态不变）。"""
        if token and token in self._idempotency:
            return dict(self._idempotency[token])
        P = engine.validate_purity(P)
        Y = engine.validate_target(Y)
        ua, ub = engine.validate_feed(u)
        with self._lock:
            st = self.column_state()
            p = engine.plan(P, Y, [ua, ub], state=st)
            if not p["accepted"]:
                self.state["tank"]["rejected"] += 1
                self.state["seq"] += 1
                entry = {
                    "seq": self.state["seq"], "kind": "reject", "ts": _now_iso(),
                    "P": P, "Y": Y, "u": [ua, ub],
                    "A": p["A"], "window": p["window"],
                    "reason": p["reason"], "balance_max": p["balance_max"],
                    "note": "拒收保原态",
                }
                self._append_log_locked(entry)
                self._save_locked()
                result = {"committed": False, "plan": _public_plan(p),
                          "state": self.public_state(), "entry": entry}
            else:
                fine = p["fine"]
                # 重算细格末态（engine.plan 内部已算但未直接返回 state；这里取其 _fine_state）
                fine_state = p.get("_fine_state")
                if fine_state is None:
                    rf = engine.simulate(ua, ub, N=256, dt=0.0025, state=st)
                    fine_state = rf["state"]
                w = p["window"]
                self.state["column"] = {
                    "N": 256,
                    "cA": fine_state["cA"], "qA": fine_state["qA"],
                    "cB": fine_state["cB"], "qB": fine_state["qB"],
                }
                tank = self.state["tank"]
                tank["A"] += w["A"]
                tank["B"] += w["B"]
                tank["batches"] += 1
                tank["accepted"] += 1
                self.state["seq"] += 1
                entry = {
                    "seq": self.state["seq"], "kind": "collect", "ts": _now_iso(),
                    "P": P, "Y": Y, "u": [ua, ub],
                    "window": [w["start"], w["end"]],
                    "A": w["A"], "B": w["B"], "purity": w["purity"],
                    "tank_A": tank["A"], "tank_B": tank["B"],
                    "balance_max": p["balance_max"],
                    "note": "细格达标且≥Y，存柱入罐",
                }
                self._append_log_locked(entry)
                self._save_locked()
                result = {"committed": True, "plan": _public_plan(p),
                          "collected": {"A": w["A"], "B": w["B"],
                                         "window": [w["start"], w["end"]]},
                          "state": self.public_state(), "entry": entry}
            if token:
                self._idempotency[token] = dict(result)
            return result

    def _append_log_locked(self, entry: Dict[str, Any]) -> None:
        log = self.state.setdefault("log", [])
        log.append(entry)
        if len(log) > 500:
            del log[: len(log) - 500]


def _round_view(res: Dict[str, Any], best: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "N": res["N"], "balance_max": res["balance_max"],
        "balance_A": res["balanceA"], "balance_B": res["balanceB"],
        "outIntA": res["outIntA"], "outIntB": res["outIntB"],
        "elapsed_ms": res["elapsed_ms"],
        "series": {"t": res["t"][::max(1, len(res["t"]) // 241)],
                   "outA": res["outA"][::max(1, len(res["outA"]) // 241)],
                   "outB": res["outB"][::max(1, len(res["outB"]) // 241)]},
        "window": None if best is None else {
            "start": best["start"], "end": best["end"],
            "A": best["A"], "B": best["B"], "purity": best["purity"]},
    }


def _public_plan(p: Dict[str, Any]) -> Dict[str, Any]:
    """去掉不可 JSON 序列化的内部末态，保留 API 需要的字段。"""
    return {k: v for k, v in p.items() if not k.startswith("_")}
