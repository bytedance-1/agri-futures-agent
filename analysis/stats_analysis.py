# -*- coding: utf-8 -*-
"""
stats_analysis.py —— 量化"实盘 29% 胜率"与"回测 ~53%"差距中有多少是噪声
=========================================================================
三件事：
1. 实盘 8 笔样本胜率的 95% Wilson 置信区间；判断 53% 是否落在内。
2. 用回测历史交易做 bootstrap，估算"真实胜率 53% 时，抽 8 笔出现 ≤29% 胜率"的概率。
3. 归因对比：同一套回测在【无节假日 / 有节假日】×【按品种拼接 / 按平仓日期时间序】
   四种口径下的指标差异，分离"节假日补齐"与"时间顺序"各自的影响。

只做测量口径，不改任何交易参数（止损/止盈/量能阈值/仓位）。
用法: python analysis/stats_analysis.py
"""
from __future__ import annotations

import os
import sys
import json
import math
import random
import datetime as dt

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import load_config, fetch_daily  # noqa: E402
from backtest import simulate, baseline_cfg, portfolio_stats, stats  # noqa: E402

SEED = 20261231
random.seed(SEED)


# ---------------------------------------------------------------- 实盘
def live_trades():
    """从 closed_trades.json 读实盘平仓记录，取 pnl。"""
    path = os.path.join(_ROOT, "closed_trades.json")
    with open(path, "r", encoding="utf-8") as f:
        arr = json.load(f)
    pnls = [float(t["pnl"]) for t in arr]
    return pnls


def wilson(k, n, z=1.96):
    """Wilson 95% 置信区间。返回 (center, low, high)。"""
    if n == 0:
        return (0.0, 0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (p, center - margin, center + margin)


# ---------------------------------------------------------------- bootstrap
def bootstrap_prob_at_most(win_flags, sample_n=8, threshold=0.29, B=200000):
    """从历史交易的胜负标记中有放回抽样，估算"抽 sample_n 笔胜率 ≤ threshold"的概率。

    win_flags: 历史每笔是否盈利(True/False)的列表。
    """
    m = len(win_flags)
    if m == 0:
        return float("nan")
    target = int(round(threshold * sample_n))  # ≤ target 笔盈利
    hits = 0
    for _ in range(B):
        # 一次抽 sample_n 笔
        w = 0
        for _ in range(sample_n):
            if win_flags[random.randrange(m)]:
                w += 1
        if w <= target:
            hits += 1
    return hits / B


def bootstrap_expected_winrate(win_flags, sample_n=8, B=200000):
    """bootstrap：给定历史胜负分布，抽 8 笔的期望胜率（检验抽样期望是否≈历史胜率）。"""
    m = len(win_flags)
    s = 0.0
    for _ in range(B):
        w = sum(1 for _ in range(sample_n) if win_flags[random.randrange(m)])
        s += w / sample_n
    return s / B


# ---------------------------------------------------------------- 四口径对比
def four_way(cfg, data, holidays_full, holidays_none):
    """返回 (opt_四口径, base_四口径)。每个是 dict: {口径名: portfolio_stats 结果}。"""
    products = list(cfg["products"].keys())
    out = {}
    for label, c in (("opt", cfg), ("base", baseline_cfg(cfg))):
        # 跑两种节假日口径
        tr_hol = {p: simulate(c, p, data[p], holidays_full) for p in products}
        tr_nohol = {p: simulate(c, p, data[p], holidays_none) for p in products}
        out[label] = {
            "无节假日·按品种拼接": _concat_stats(tr_nohol),
            "无节假日·按平仓日期时间序": portfolio_stats(_flatten(tr_nohol)),
            "有节假日·按品种拼接": _concat_stats(tr_hol),
            "有节假日·按平仓日期时间序": portfolio_stats(_flatten(tr_hol)),
            # 同时导出"有节假日时间序"的全部交易，供 C 的 bootstrap 抽样
            "_all_trades_hol_time": _flatten(tr_hol),
        }
    return out


def _flatten(tr_by_product):
    all_tr = []
    for tr in tr_by_product.values():
        all_tr += tr
    return all_tr


def _concat_stats(tr_by_product):
    """按品种拼接顺序（原 stats 口径），复现旧 mdd。"""
    all_tr = _flatten(tr_by_product)
    return stats(all_tr)


def main():
    cfg = load_config()
    products = list(cfg["products"].keys())

    # 节假日：完整版（离线+在线）vs 空集（模拟历史无节假日）
    from common import market_holidays
    holidays_full = market_holidays(cfg)
    holidays_none = set()

    print("加载历史数据 ...")
    data = {}
    for p in products:
        data[p] = fetch_daily(cfg["products"][p]["sina"], 900)

    # ============ 任务 C-1 & C-2：实盘 vs 回测噪声 ============
    live = live_trades()
    n_live = len(live)
    wins_live = sum(1 for x in live if x > 0)
    # 保本单(pnl=0)按"平"处理：用户口径胜率29%≈2/8 或 2/7，这里两种都报
    live_above0 = [x for x in live if x > 0]
    live_exclude_flat = [x for x in live if x != 0]

    print("\n========== C-1 实盘胜率 95% Wilson 区间 ==========")
    print("实盘笔数: {}   总盈亏: {:.0f}".format(n_live, sum(live)))
    print("盈利>0: {} 笔   胜率(>0口径): {:.1%}".format(len(live_above0), len(live_above0)/n_live))
    c0 = wilson(len(live_above0), n_live)
    print("  Wilson 95% CI (>0 口径): [{:.1%}, {:.1%}]  点估计 {:.1%}".format(c0[1], c0[2], c0[0]))
    wins_ex = len(live_above0)
    c1 = wilson(wins_ex, len(live_exclude_flat))
    print("剔除保本单: n={}, 胜率(剔除平): {:.1%}  Wilson 95% CI: [{:.1%}, {:.1%}]".format(
        len(live_exclude_flat), wins_ex/len(live_exclude_flat), c1[1], c1[2]))

    # ============ 四口径对比（拿到回测交易后再做 C-2 bootstrap）============
    print("\n========== B/C 回测四口径对比 ==========")
    res = four_way(cfg, data, holidays_full, holidays_none)
    for grp in ("opt", "base"):
        print("\n--- {} 参数 ---".format(grp))
        print("| 口径 | 笔数 | 胜率 | 总盈亏 | 盈亏比 | 最大回撤 |")
        print("| --- | --- | --- | --- | --- | --- |")
        for k in ("无节假日·按品种拼接", "无节假日·按平仓日期时间序",
                  "有节假日·按品种拼接", "有节假日·按平仓日期时间序"):
            r = res[grp][k]
            if r:
                print("| {} | {} | {:.1%} | {} | {} | {} |".format(
                    k, r["n"], r["win_rate"], r["total"], r["pf"], r["mdd"]))

    # ============ C-2 bootstrap：以"有节假日·时间序"的回测交易为总体 ============
    bt_trades = res["opt"]["_all_trades_hol_time"]
    win_flags = [t["pnl"] > 0 for t in bt_trades]
    hist_wr = sum(win_flags) / len(win_flags)
    print("\n========== C-2 bootstrap: 真实胜率={:.1%} 时抽 8 笔 ==========".format(hist_wr))
    print("回测历史交易样本: {} 笔, 胜率 {:.1%}".format(len(win_flags), hist_wr))

    # 期望胜率（自抽样检验）
    exp_wr = bootstrap_expected_winrate(win_flags, sample_n=8, B=50000)
    print("bootstrap 抽 8 笔的期望胜率: {:.1%} (应≈历史胜率)".format(exp_wr))

    # 出现 ≤29% 胜率（即 ≤2 笔盈利）的概率
    p_le = bootstrap_prob_at_most(win_flags, sample_n=8, threshold=0.25, B=200000)
    print("抽 8 笔、胜率 ≤25% (≤2 盈) 的概率: {:.2%}".format(p_le))
    p_le3 = bootstrap_prob_at_most(win_flags, sample_n=8, threshold=0.375, B=200000)
    print("抽 8 笔、胜率 ≤37.5% (≤3 盈) 的概率: {:.2%}".format(p_le3))

    # 以理论 53% 为真值的二项概率（作对照）
    def binom_at_most(k, n, p):
        from math import comb
        return sum(comb(n, i) * p**i * (1-p)**(n-i) for i in range(0, k+1))
    print("\n理论对照: 若真实胜率 p=53%, 抽 8 笔 ≤2 盈(≤25%) 概率 = {:.2%}".format(
        binom_at_most(2, 8, 0.53)))
    print("理论对照: 若真实胜率 p=53%, 抽 8 笔 ≤3 盈(≤37.5%) 概率 = {:.2%}".format(
        binom_at_most(3, 8, 0.53)))
    print("理论对照: 若真实胜率 p=47%(opt实测), 抽 8 笔 ≤2 盈 概率 = {:.2%}".format(
        binom_at_most(2, 8, 0.47)))

    # ============ 落盘结果（供报告引用）============
    out = {
        "_generated": dt.datetime.utcnow().isoformat() + "Z",
        "live": {
            "n": n_live,
            "total_pnl": round(sum(live), 1),
            "wins_gt0": len(live_above0),
            "win_rate_gt0": len(live_above0)/n_live,
            "wilson_gt0": {"point": c0[0], "low": c0[1], "high": c0[2]},
            "n_exclude_flat": len(live_exclude_flat),
            "win_rate_exclude_flat": wins_ex/len(live_exclude_flat) if live_exclude_flat else None,
            "wilson_exclude_flat": {"point": c1[0], "low": c1[1], "high": c1[2]},
        },
        "backtest_four_way": {},
        "bootstrap": {
            "history_n": len(win_flags),
            "history_win_rate": hist_wr,
            "expected_winrate_sample8": exp_wr,
            "prob_winrate_le_25pct_sample8": p_le,
            "prob_winrate_le_37_5pct_sample8": p_le3,
            "binom_p53_le2": binom_at_most(2, 8, 0.53),
            "binom_p53_le3": binom_at_most(3, 8, 0.53),
            "binom_p47_le2": binom_at_most(2, 8, 0.47),
        },
    }
    for grp in ("opt", "base"):
        out["backtest_four_way"][grp] = {}
        for k in ("无节假日·按品种拼接", "无节假日·按平仓日期时间序",
                  "有节假日·按品种拼接", "有节假日·按平仓日期时间序"):
            r = res[grp][k]
            if r:
                out["backtest_four_way"][grp][k] = {
                    "n": r["n"], "win_rate": round(r["win_rate"], 4),
                    "total": r["total"], "pf": r["pf"], "mdd": r["mdd"],
                    "mdd_peak_date": r.get("mdd_peak_date"),
                    "mdd_trough_date": r.get("mdd_trough_date"),
                }
    out_path = os.path.join(_ROOT, "analysis", "stats_result.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n结果已落盘: {}".format(out_path))


if __name__ == "__main__":
    main()
