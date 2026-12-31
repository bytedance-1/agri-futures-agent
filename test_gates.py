# -*- coding: utf-8 -*-
"""
test_gates.py —— 决策闸门自检与边界用例（可复现）
=================================================
运行：python test_gates.py

覆盖：
A. 现状自检（用仓库真实 closed_trades.json）：
     8 笔平仓、权益≈19,814、回撤≈0.93%、两条闸门均未触发。
B. 样本评估闸门边界：39 笔（不触发）→ 40 笔（触发评估）；
     期望值 < 0 → 落锁「停止实盘、仅观察」；期望值 >= 0 → 不落锁。
C. 组合回撤闸门边界：14.9%（不触发）→ 15.1%（触发，暂停新开仓）。
D. 人工解除：落锁后 clear_gate() 恢复，且不自动恢复（再跑一次仍锁）。

所有用例在内存里构造 closed 列表，不污染仓库的 closed_trades.json / state.json。
退出码 0 = 全部通过；非 0 = 有用例失败。
"""
from __future__ import annotations

import os as _os, sys as _sys
_HERE = _os.path.dirname(_os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)
_os.chdir(_HERE)

import copy
import json

from common import load_config, load_closed_trades
import gates


PASS, FAIL = "✅ PASS", "❌ FAIL"
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print("{} {} {}".format(PASS if cond else FAIL, name, ("| " + detail) if detail else ""))


def make_closed(n, pnl_each=0.0, start_close="2026-10-20"):
    """构造 n 条平仓记录，每笔 pnl=pnl_each（用于边界测算）。"""
    out = []
    for i in range(n):
        out.append({
            "id": "T-{:03d}".format(i),
            "product": "RB",
            "direction": "long",
            "close_date": "2026-11-{:02d}".format((i % 28) + 1),
            "close_price": 3500,
            "exit_reason": "stop",
            "pnl": pnl_each,
        })
    return out


# ============================================================
# A. 现状自检（真实数据）
# ============================================================
def case_A_current_real_data():
    print("\n=== A. 现状自检（真实 closed_trades.json）===")
    cfg = load_config()
    capital = float(cfg["money"]["initial_capital"])
    closed = load_closed_trades()
    m = gates.compute_metrics(closed, capital)

    check("A1 真实平仓笔数 = 8", m["n_real"] == 8, "n_real={}".format(m["n_real"]))
    check("A2 权益 ≈ 19814", abs(m["equity"] - 19814) < 1.0,
          "equity={}".format(m["equity"]))
    check("A3 回撤 ≈ 0.93%", abs(m["drawdown_pct"] - 0.0093) < 0.001,
          "drawdown={:.2%}".format(m["drawdown_pct"]))
    check("A4 峰值 = 初始本金", abs(m["peak_equity"] - capital) < 1.0,
          "peak={}".format(m["peak_equity"]))

    # 评估不应触发任何闸门（当前状态干净）
    state = {"cooldowns": {}}
    st, mm, triggered = gates.evaluate_gates(cfg, state, closed,
                                              push_fn=lambda *a, **k: None, save=False)
    # 注：A 用例用真实 closed 数据，但 save=False，不会污染线上 state.json
    check("A5 现状两条闸门均未触发", triggered == [],
          "triggered={}".format(triggered))
    gr = st["gates"]
    check("A6 sample 未落锁", gr["sample"]["latched"] is False)
    check("A7 drawdown 未落锁", gr["drawdown"]["latched"] is False)
    print("  状态行示例：{}".format(gates.gates_status_str(st, mm, cfg)))


# ============================================================
# B. 样本评估闸门边界（39 → 40）
# ============================================================
def case_B_sample_gate():
    print("\n=== B. 样本评估闸门边界（39 → 40 笔）===")
    cfg = load_config()
    capital = float(cfg["money"]["initial_capital"])

    # B1: 39 笔，期望值为正（每笔 +100）→ 不触发评估
    closed39 = make_closed(39, pnl_each=100.0)
    state = {"cooldowns": {}}
    st, m, trg = gates.evaluate_gates(cfg, state, closed39,
                                      push_fn=lambda *a, **k: None, save=False)
    check("B1 39 笔不触发样本评估", trg == [] and m["n_real"] == 39,
          "n={} triggered={}".format(m["n_real"], trg))

    # B2: 40 笔，期望值为负（每笔 -100，avg=-100<0）→ 触发且落锁
    closed40_neg = make_closed(40, pnl_each=-100.0)
    state = {"cooldowns": {}}
    st, m, trg = gates.evaluate_gates(cfg, state, closed40_neg,
                                      push_fn=lambda *a, **k: None,
                                      report_writer=lambda md: None, save=False)
    check("B2 40 笔且期望<0 → 触发样本闸门", "sample" in trg,
          "triggered={}".format(trg))
    check("B3 落锁「停止实盘仅观察」", st["gates"]["sample"]["latched"] is True)
    check("B4 落锁后禁止新挂单", gates.block_new_orders(st, cfg) is True)
    eval_rec = st["gates"]["sample"]["evaluation"]
    check("B5 评估已生成并记录 evaluated_for=40",
          eval_rec is not None and st["gates"]["sample"]["evaluated_for"] == 40,
          "avg_pnl={}".format(eval_rec and eval_rec["avg_pnl"]))

    # B6: 已评估过的 40 笔再跑 → 不重复评估、不自动恢复
    st2, m2, trg2 = gates.evaluate_gates(cfg, copy.deepcopy(st), closed40_neg,
                                         push_fn=lambda *a, **k: None, save=False)
    check("B6 已评估样本不重复触发、锁保持", trg2 == [] and st2["gates"]["sample"]["latched"] is True,
          "triggered={}".format(trg2))

    # B7: 40 笔但期望值为正（每笔 +100）→ 触发评估但不落锁
    closed40_pos = make_closed(40, pnl_each=100.0)
    state = {"cooldowns": {}}
    st3, m3, trg3 = gates.evaluate_gates(cfg, state, closed40_pos,
                                         push_fn=lambda *a, **k: None,
                                         report_writer=lambda md: None, save=False)
    check("B7 40 笔但期望≥0 → 评估触发但不落锁",
          "sample" not in trg3 and st3["gates"]["sample"]["latched"] is False,
          "triggered={}".format(trg3))


# ============================================================
# C. 组合回撤闸门边界（14.9% → 15.1%）
# ============================================================
def case_C_drawdown_gate():
    print("\n=== C. 组合回撤闸门边界（14.9% → 15.1%）===")
    cfg = load_config()
    capital = float(cfg["money"]["initial_capital"])  # 20000

    # 回撤 = (peak - equity)/capital = -total_pnl / 20000
    # 14.9% → total_pnl = -2980；15.1% → total_pnl = -3020
    # 用一条 pnl=-2980 的平仓记录（单笔）构造 14.9%
    closed_dd_lo = [{"id": "D1", "product": "RB", "direction": "long",
                     "close_date": "2026-12-20", "exit_reason": "stop",
                     "pnl": -2980.0}]
    m_lo = gates.compute_metrics(closed_dd_lo, capital)
    state = {"cooldowns": {}}
    st_lo, mm_lo, trg_lo = gates.evaluate_gates(cfg, state, closed_dd_lo,
                                                 push_fn=lambda *a, **k: None, save=False)
    check("C1 回撤 14.9% 不触发",
          abs(m_lo["drawdown_pct"] - 0.149) < 0.001 and "drawdown" not in trg_lo,
          "dd={:.2%} triggered={}".format(m_lo["drawdown_pct"], trg_lo))

    # 15.1% → pnl=-3020
    closed_dd_hi = [{"id": "D2", "product": "RB", "direction": "long",
                     "close_date": "2026-12-21", "exit_reason": "stop",
                     "pnl": -3020.0}]
    m_hi = gates.compute_metrics(closed_dd_hi, capital)
    state = {"cooldowns": {}}
    st_hi, mm_hi, trg_hi = gates.evaluate_gates(cfg, state, closed_dd_hi,
                                                push_fn=lambda *a, **k: None, save=False)
    check("C2 回撤 15.1% 触发",
          abs(m_hi["drawdown_pct"] - 0.151) < 0.001 and "drawdown" in trg_hi,
          "dd={:.2%} triggered={}".format(m_hi["drawdown_pct"], trg_hi))
    check("C3 回撤落锁 → 禁止新开仓", st_hi["gates"]["drawdown"]["latched"] is True
          and gates.block_new_orders(st_hi, cfg) is True)

    # C4: 即便后续权益修复（pnl 回正），落锁状态不自动恢复
    closed_recover = [{"id": "D3", "product": "RB", "direction": "long",
                       "close_date": "2026-12-22", "exit_reason": "tp2",
                       "pnl": 0.0}]  # 回到权益 20000、回撤 0
    st_keep, mm_keep, trg_keep = gates.evaluate_gates(cfg, copy.deepcopy(st_hi),
                                                      closed_recover,
                                                      push_fn=lambda *a, **k: None, save=False)
    check("C4 权益修复后仍保持锁定（不自动恢复）",
          st_keep["gates"]["drawdown"]["latched"] is True,
          "latched={}".format(st_keep["gates"]["drawdown"]["latched"]))


# ============================================================
# D. 人工解除
# ============================================================
def case_D_manual_clear():
    print("\n=== D. 人工解除闸门 ===")
    cfg = load_config()
    capital = float(cfg["money"]["initial_capital"])

    # 造一个两条都落锁的状态
    closed = make_closed(40, pnl_each=-100.0)  # sample 落锁
    # 再叠加回撤：把其中几笔 pnl 调大到累计 -3000+ 触发回撤
    for i, t in enumerate(closed):
        t["pnl"] = -100.0
    closed[0]["pnl"] = -3000.0   # 累计 ≈ -3000-3900 ... 直接造回撤
    state = {"cooldowns": {}}
    st, m, trg = gates.evaluate_gates(cfg, state, closed,
                                      push_fn=lambda *a, **k: None,
                                      report_writer=lambda md: None, save=False)
    check("D1 双闸门均落锁", st["gates"]["sample"]["latched"] is True
          and st["gates"]["drawdown"]["latched"] is True)

    # 人工清除 sample
    gates.clear_gate(st, "sample", save=False)
    check("D2 人工清除 sample 后恢复",
          st["gates"]["sample"]["latched"] is False
          and st["gates"]["drawdown"]["latched"] is True)

    # 人工清除 drawdown
    gates.clear_gate(st, "drawdown", save=False)
    check("D3 人工清除 drawdown 后恢复",
          st["gates"]["drawdown"]["latched"] is False)
    check("D4 全部清除后允许新挂单", gates.block_new_orders(st, cfg) is False)

    # 清除 sample 后，下一次 40 笔样本不重复落锁（evaluated_for 保留）
    check("D5 清除后 evaluated_for 不清空（避免重复评估）",
          st["gates"]["sample"]["evaluated_for"] == 40)


if __name__ == "__main__":
    case_A_current_real_data()
    case_B_sample_gate()
    case_C_drawdown_gate()
    case_D_manual_clear()

    failed = [r for r in results if not r[1]]
    print("\n" + "=" * 50)
    print("用例总数 {}，通过 {}，失败 {}".format(
        len(results), len(results) - len(failed), len(failed)))
    if failed:
        print("失败用例：")
        for name, _, detail in failed:
            print("  - {} ({})".format(name, detail))
        _sys.exit(1)
    print("全部通过 ✅")
    _sys.exit(0)
