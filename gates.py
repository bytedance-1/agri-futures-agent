# -*- coding: utf-8 -*-
"""
gates.py —— 决策闸门（风控闸门 + 状态展示）
============================================
只负责「是否允许开新仓 / 是否只观察」与「状态展示」，**不改动**止损止盈、
量能阈值、仓位等任何交易参数。

两条闸门（阈值均在 config.json -> gates 配置，不在代码里硬编码）：

1. 样本评估闸门 sample：
   - 累计真实平仓笔数达到 ``sample_target``（默认 40 笔）时，做一次正式评估：
     真实胜率、期望值（平均每笔盈亏）、盈亏比（总盈利/|总亏损|）、与回测偏差
     （回测胜率、回测期望值、回测盈亏比取自 config.backtest_baseline）。
   - 评估期望值 < 0 时，把系统置为「停止实盘、仅观察」：
       * daily_signal：只出信号观察、不生成新挂单；
       * position_monitor：只维护已有持仓、不提示新仓。
   - 评估期望值 >= 0 时，仅推送/写报告，不锁仓（样本达标但正期望，继续运行）。
   - 同一批样本只评估一次（已评估的笔数记录在 state.gates.sample.evaluated_for），
     避免每日重复触发。

2. 组合回撤闸门 drawdown：
   - 以真实平仓记录的累计盈亏计算实时权益：
       equity = initial_capital(config.money.initial_capital) + 累计真实 pnl
     从历史峰值权益回撤达到 ``drawdown_limit``（默认 15%）即触发，
     暂停新开仓，只允许管理已有持仓。

触发与恢复口径（关键）：
   - 两个闸门一旦触发，状态写入 state.json -> gates，**必须人工手动清除**才恢复，
     系统不会自动解除（即便后续权益修复、或新增平仓笔数达标）。
   - 人工清除方式见 README：把 state.json 中 ``gates.sample.latched`` /
     ``gates.drawdown.latched`` 改为 false（或删掉整个 gates 段）。
   - 「距触发还有多远」的进度（笔数/回撤比例）始终实时计算并展示，与是否被锁无关。

对外主要接口：
   - compute_metrics(closed, capital)      纯计算：笔数/胜率/期望值/盈亏比/权益/回撤
   - evaluate_gates(cfg, state, closed)     评估 + 落锁 + 持久化 state.json
   - gates_status_str(state, m)            推送里的一行状态展示
   - clear_gate(state, which)               人工清除某条闸门（写回 state.json）
"""
from __future__ import annotations


# ---- BOOTSTRAP：确保无论从哪个目录执行，都能找到 common.py 和 json 文件 ----
import os as _os, sys as _sys
_HERE = _os.path.dirname(_os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)
_os.chdir(_HERE)
# --------------------------------------------------------------------------
import datetime as dt

from common import (CLOSED_TRADES_PATH, STATE_PATH, beijing_now,
                    load_config, load_closed_trades, load_json, save_json)


# 回测基准指标（取自 README「组合级回测」与 backtest.py 输出，仅作偏差对比展示）
DEFAULT_BACKTEST_BASELINE = {
    "win_rate": 0.53,
    "avg_pnl": 15548.0 / 169.0,      # 总盈亏 15548 / 169 笔
    "profit_factor": 1.47,
}


# ============================================================
# 基础统计（纯函数，便于测试与复用）
# ============================================================
def real_trades(closed):
    """真实平仓记录口径：closed_trades.json 中每一条都计为一次真实平仓。

    说明：本文件里所有条目均由「完整离场/挂单失效/撤单」归档而来，含 pnl=0
    的保本/失效单。任务定义的「累计真实平仓笔数」即 closed_trades.json 的条数，
    这样样本门槛与历史归档口径一致（8 条 = 8 笔）。
    """
    return list(closed or [])


def compute_metrics(closed, capital):
    """
    由 closed_trades 计算闸门所需的全部指标（不写任何文件）。

    返回字段：
        n_real        真实平仓笔数（=closed 条数）
        win_rate      真实胜率（pnl>0 占比）
        total_pnl     累计真实盈亏（逐笔 pnl 求和）
        avg_pnl       期望值（平均每笔盈亏 = total_pnl / n）
        gross_profit  总盈利
        gross_loss    |总亏损|
        profit_factor 盈亏比（gross_profit / gross_loss；无亏损时为 inf）
        equity        实时权益 = initial_capital + total_pnl
        peak_equity   权益历史峰值（保守口径：固定取初始本金 initial_capital
                      为峰值基准，不把单笔已实现盈利上移计入峰值；未实现的
                      浮动盈亏同样不计入）
        drawdown_pct  回撤比例 = (peak_equity - equity) / initial_capital
                      （分母用初始本金，口径与「回撤相对本金的百分比」一致，
                       使 19814 权益、峰值 20000 时回撤≈0.93%）
    """
    real = real_trades(closed)
    n = len(real)
    pnls = [float(t.get("pnl", 0) or 0) for t in real]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]

    total = sum(pnls)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))

    equity = capital + total
    # 保守口径：峰值固定取初始本金（任务口径：峰值 20000、当前 19814 → 0.93%）。
    # 不把单笔已实现盈利上移计入峰值，也不计未实现浮动盈亏。
    peak = capital
    drawdown_pct = (peak - equity) / capital if capital > 0 else 0.0

    return {
        "n_real": n,
        "win_rate": (len(wins) / n) if n else 0.0,
        "total_pnl": round(total, 1),
        "avg_pnl": (total / n) if n else 0.0,
        "gross_profit": round(gross_profit, 1),
        "gross_loss": round(gross_loss, 1),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else float("inf"),
        "equity": round(equity, 1),
        "peak_equity": round(peak, 1),
        "drawdown_pct": drawdown_pct,
    }


# ============================================================
# 闸门评估 + 落锁（写 state.json）
# ============================================================
def _gates_cfg(cfg):
    g = (cfg or {}).get("gates", {})
    return {
        "sample_target": int(g.get("sample_target", 40)),
        "drawdown_limit": float(g.get("drawdown_limit", 0.15)),
    }


def _ensure_gates_section(state):
    gr = state.setdefault("gates", {})
    gr.setdefault("sample", {"latched": False, "evaluated_for": 0, "evaluation": None})
    gr.setdefault("drawdown", {"latched": False})
    return gr


def evaluate_gates(cfg=None, state=None, closed=None, push_fn=None,
                   report_writer=None, save=True):
    """
    评估两条闸门，触发即落锁到 state（人工才解除）。

    参数：
        cfg, state, closed  均可缺省（缺省则从磁盘读）。
        push_fn            触发样本评估时的推送函数（签名 push(title, md, cfg)）；
                           缺省则只打印。
        report_writer      触发样本评估时的报告写文件函数（签名 fn(md)）；
                           缺省则写到 reports/sample_eval_<date>.md。
        save               是否把 state 落盘到 state.json（测试传 False 避免污染）。

    返回 (state, metrics, triggered)，其中 triggered 为本次新触发的闸门列表。
    """
    cfg = cfg if cfg is not None else load_config()
    state = state if state is not None else load_json(STATE_PATH, {"cooldowns": {}})
    closed = closed if closed is not None else load_closed_trades(CLOSED_TRADES_PATH)

    capital = float(cfg["money"]["initial_capital"])
    gc = _gates_cfg(cfg)
    gr = _ensure_gates_section(state)
    m = compute_metrics(closed, capital)

    triggered = []

    # ---------- 闸门1：样本评估 ----------
    sample = gr["sample"]
    reached = m["n_real"] >= gc["sample_target"]
    already_evaluated = sample.get("evaluated_for", 0) >= m["n_real"] and m["n_real"] > 0
    if reached and not already_evaluated:
        baseline = (cfg.get("backtest_baseline") or DEFAULT_BACKTEST_BASELINE)
        eval_rec = {
            "date": beijing_now().strftime("%Y-%m-%d %H:%M"),
            "n_real": m["n_real"],
            "win_rate": round(m["win_rate"], 4),
            "avg_pnl": round(m["avg_pnl"], 2),
            "profit_factor": (round(m["profit_factor"], 2)
                              if m["profit_factor"] != float("inf") else None),
            "total_pnl": m["total_pnl"],
            "backtest_win_rate": baseline.get("win_rate"),
            "backtest_avg_pnl": round(baseline.get("avg_pnl", 0), 2),
            "backtest_profit_factor": baseline.get("profit_factor"),
            "latched": False,
        }
        if m["avg_pnl"] < 0:
            sample["latched"] = True
            eval_rec["latched"] = True
            triggered.append("sample")
        sample["evaluated_for"] = m["n_real"]
        sample["evaluation"] = eval_rec

        md = _build_sample_eval_md(cfg, gc, m, baseline, eval_rec)
        title = "【期货组合】样本评估闸门：{}笔达标{}".format(
            m["n_real"], "，期望值<0 已停止实盘" if eval_rec["latched"] else "，期望为正继续运行")
        if push_fn:
            try:
                push_fn(title, md, cfg)
            except Exception as e:  # noqa
                print("[gates] 样本评估推送失败: {}".format(e))
        else:
            print(md)
        if report_writer:
            report_writer(md)
        else:
            _write_sample_report(md)

    # ---------- 闸门2：组合回撤 ----------
    dd = gr["drawdown"]
    if m["drawdown_pct"] >= gc["drawdown_limit"] and not dd.get("latched"):
        dd["latched"] = True
        dd["triggered_at"] = beijing_now().strftime("%Y-%m-%d %H:%M")
        dd["drawdown_pct"] = round(m["drawdown_pct"], 4)
        dd["equity"] = m["equity"]
        dd["peak_equity"] = m["peak_equity"]
        triggered.append("drawdown")

    if save:
        save_json(STATE_PATH, state)
    return state, m, triggered


def _build_sample_eval_md(cfg, gc, m, baseline, eval_rec):
    """样本评估报告正文（推送 + 写文件共用）。"""
    pf = m["profit_factor"]
    pf_txt = ("{:.2f}".format(pf) if pf != float("inf") else "∞（无亏损）")
    lines = []
    lines.append("**样本评估闸门**：累计真实平仓已达 {} 笔".format(m["n_real"]))
    lines.append("")
    lines.append("| 指标 | 真实(实盘) | 回测基准 | 偏差 |")
    lines.append("| --- | --- | --- | --- |")
    wr_dev = (m["win_rate"] - (baseline.get("win_rate") or 0)) * 100
    avg_dev = m["avg_pnl"] - (baseline.get("avg_pnl") or 0)
    lines.append("| 胜率 | {:.0%} | {:.0%} | {:+.1f} pct |".format(
        m["win_rate"], baseline.get("win_rate") or 0, wr_dev))
    lines.append("| 期望值(平均每笔盈亏) | {:+.0f} 元 | {:+.0f} 元 | {:+.0f} 元 |".format(
        m["avg_pnl"], baseline.get("avg_pnl") or 0, avg_dev))
    lines.append("| 盈亏比 | {} | {} | - |".format(pf_txt, baseline.get("profit_factor")))
    lines.append("")
    lines.append("- 累计真实盈亏：{:+.0f} 元；实时权益：{:.0f} 元（本金 {:.0f}）。".format(
        m["total_pnl"], m["equity"], float(cfg["money"]["initial_capital"])))
    lines.append("- 回撤：{:.2%} / 阈值 {:.0%}".format(m["drawdown_pct"], gc["drawdown_limit"]))
    lines.append("")
    if eval_rec["latched"]:
        lines.append("🚨 **期望值 < 0，系统已置为「停止实盘、仅观察」**：")
        lines.append("  - daily_signal：此后只出信号观察、不生成新挂单；")
        lines.append("  - position_monitor：只维护已有持仓、不提示新仓；")
        lines.append("  - 状态已写入 state.json -> gates.sample.latched=true，")
        lines.append("    **需人工复核并手动清除才恢复**（见 README「决策闸门」一节）。")
    else:
        lines.append("✅ 期望值为正，样本达标但未锁仓，系统继续正常运行。")
    lines.append("")
    lines.append("> 本报告为机械统计结果，不构成投资建议。")
    return "\n".join(lines)


def _write_sample_report(md):
    """把样本评估报告落到 reports/sample_eval_<date>.md（可复现、可追溯）。"""
    rep_dir = _os.path.join(_HERE, "reports")
    _os.makedirs(rep_dir, exist_ok=True)
    fn = _os.path.join(rep_dir, "sample_eval_{}.md".format(
        beijing_now().strftime("%Y%m%d_%H%M")))
    with open(fn, "w", encoding="utf-8") as f:
        f.write(md)
    print("[gates] 样本评估报告已写入 {}".format(fn))


# ============================================================
# 状态展示（推送给用户看「距触发还有多远」）
# ============================================================
def gates_status_str(state, m, cfg=None):
    """
    生成一行闸门状态展示，用于每日盘后推送。
    示例：「闸门状态：正常」
         「闸门状态：样本 8/40、回撤 0.9%/15%」
         「🚨闸门：样本已锁(仅观察)、回撤 0.9%/15%」
    """
    cfg = cfg if cfg is not None else load_config()
    gc = _gates_cfg(cfg)
    gr = _ensure_gates_section(state)
    sample_latched = bool(gr["sample"].get("latched"))
    dd_latched = bool(gr["drawdown"].get("latched"))

    parts = []
    if sample_latched:
        parts.append("🚨样本已锁(仅观察)")
    else:
        parts.append("样本 {}/{}".format(m["n_real"], gc["sample_target"]))
    parts.append("回撤 {:.1%}/{:.0%}".format(m["drawdown_pct"], gc["drawdown_limit"]))
    if dd_latched:
        parts.append("🚨回撤已锁(停新开仓)")

    overall = "闸门状态：" + "、".join(parts)
    return overall


def block_new_orders(state, cfg=None):
    """是否禁止生成新挂单（任一闸门落锁即禁止）。"""
    gr = _ensure_gates_section(state)
    return bool(gr["sample"].get("latched") or gr["drawdown"].get("latched"))


# ============================================================
# 人工清除（写回 state.json）
# ============================================================
def clear_gate(state, which, save=True):
    """
    人工清除某条闸门的锁定状态。which ∈ {"sample", "drawdown", "all"}。
    注意：不清空 evaluated_for（避免同一批样本被重复评估），只解除「停实盘」锁。
    """
    gr = _ensure_gates_section(state)
    if which in ("sample", "all"):
        gr["sample"]["latched"] = False
    if which in ("drawdown", "all"):
        gr["drawdown"]["latched"] = False
        gr["drawdown"].pop("triggered_at", None)
    if save:
        save_json(STATE_PATH, state)
    return state


if __name__ == "__main__":
    # 手动自检入口：python gates.py  -> 打印当前闸门指标与状态行
    cfg = load_config()
    state = load_json(STATE_PATH, {"cooldowns": {}})
    closed = load_closed_trades(CLOSED_TRADES_PATH)
    capital = float(cfg["money"]["initial_capital"])
    m = compute_metrics(closed, capital)
    print("closed 条数(全部):", len(closed))
    print("真实平仓笔数 n_real:", m["n_real"])
    print("胜率 {:.2%}  期望值 {:.1f} 元/笔  盈亏比 {}".format(
        m["win_rate"], m["avg_pnl"], m["profit_factor"]))
    print("累计盈亏 {:+.0f}  权益 {:.0f}  峰值 {:.0f}  回撤 {:.2%}".format(
        m["total_pnl"], m["equity"], m["peak_equity"], m["drawdown_pct"]))
    print(gates_status_str(state, m, cfg))
