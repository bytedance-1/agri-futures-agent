# -*- coding: utf-8 -*-
"""
position_monitor.py —— 持仓监控
------------------------------
运行时机：交易日 9:30-15:00（北京时间）每 30 分钟一次，周一到周五。
流程：读取 position.json -> 拉取持仓品种实时行情 -> 判断触发条件
     -> 更新 position.json（成交/减仓/上移止损/平仓/删除）-> 触发时推送微信。

触发条件：
1. 挂单成交（价格触及挂单价）
2. 止损触发
3. 第一止盈触发（>=2手：减仓 60% + 止损上移保本；1手：止损上移保本并继续持有）
4. 第二止盈触发（全部平仓）
5. 持仓满 N 个交易日到期平仓（开仓日不计入持有天数；第 N 个交易日为开仓后
   第 N 个交易日，遇周末/节假日顺延；每个监控时点检查，达到当天首个监控时点触发）
6. 节假日前强制离场（允许持仓过周末；仅法定休市日前最后一个交易日 14:30 后，
   市价平掉所有持仓，并撤销当日未成交挂单）
7. 主力合约换月窗口：窗口内不发新挂单、未成交 pending 一律撤销；窗口第一天推送
   换月提醒（移仓/直接平仓二选一，不强制）；窗口最后一个交易日 14:30 后仍未处理
   则强制离场（roll_flatten）

说明：为避免“滑点/先后顺序”无法还原导致的失真，本脚本采用保守判定：
- 已隔日持有的仓位：用当日最高/最低价判定是否触发（真实条件单会成交）；
- 当日新成交的仓位：仅用当前价判定，避免用当日 K 线做“事后判断”（前视偏差）。
- 挂单成交价与回测同口径：若成交日开盘已越过挂单价（跳空），成交价记为当日开盘价（更差的价格）；
  后续止损/止盈/盈亏均以该实际成交价为基准，避免实盘记账系统性低估跳空成本。
"""
from __future__ import annotations


# ---- BOOTSTRAP：确保无论从哪个目录执行，都能找到 common.py 和 json 文件 ----
import os as _os, sys as _sys
_HERE = _os.path.dirname(_os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)
_os.chdir(_HERE)
# --------------------------------------------------------------------------
import math
import datetime as dt

from common import (POSITION_PATH, STATE_PATH, CLOSED_TRADES_PATH, append_closed_trade,
                    beijing_now, contract_roll_window, fetch_realtime,
                    is_pre_closure_day, load_config, load_json, market_holidays,
                    push, save_json)
from gates import (block_new_orders, compute_metrics, evaluate_gates,
                   gates_status_str)


def dir_cn(d):
    return "做多" if d == "long" else "做空"


def add_days(date_str, n):
    d = dt.date.fromisoformat(date_str) + dt.timedelta(days=n)
    return d.isoformat()


def trading_days_held(cfg, product, open_date, today, holidays=None):
    """已持有交易日数：开仓日不计入，统计 open_date 之后至 today（含）的交易日数量。

    口径说明（与 backtest.py 的 k-j >= max_hold_days 一致）：
    - 只数交易日（周一~周五且非法定休市日），周末/节假日自动顺延；
    - 不依赖当日日线 K 线是否已落库，按交易日历直接计算；
    - 例：12-24 开仓 → 12-25=1、12-28=2、12-29=3、12-30=4，
      max_hold_days=4 时于 12-30 达到阈值触发时间止损。
    """
    try:
        if holidays is None:
            holidays = set((cfg or {}).get("holidays", []))
        d = dt.date.fromisoformat(open_date) + dt.timedelta(days=1)
        end = dt.date.fromisoformat(today)
        n = 0
        while d <= end:
            if d.weekday() < 5 and d.isoformat() not in holidays:
                n += 1
            d += dt.timedelta(days=1)
        return n
    except Exception:
        return 0


def pnl_of(direction, entry, price, mult, lots):
    pts = (price - entry) if direction == "long" else (entry - price)
    return round(pts * mult * lots, 1)


def fill_of(p):
    """实际成交价：跳空时记录为当日开盘价，否则为挂单价；旧数据回退挂单价。"""
    return p.get("fill_price") or p["entry_price"]


def fmt_number(v):
    """数值展示：最多两位小数，整数去掉小数。"""
    try:
        v = round(float(v), 2)
    except Exception:
        return v
    return int(v) if v == int(v) else v


def suggested_close_range(cfg, p, cur):
    """强平建议成交价区间：现价 ± 0.5×ATR（按品种 tick 取整；无 ATR 时用 ±1 tick）。"""
    atr = float(p.get("atr") or 0)
    tick = float(cfg["products"].get(p["product"], {}).get("tick", 1) or 1)
    half = 0.5 * atr if atr > 0 else tick
    lo = round((cur - half) / tick) * tick
    hi = round((cur + half) / tick) * tick
    return lo, hi


def roll_reminder_advice(cfg, p, cur, roll):
    """换月窗口第一天的提醒文案：移仓 vs 直接平仓二选一 + 成本对比，不强制平。"""
    prod = p["product"]
    info = cfg["products"].get(prod, {})
    comm = float(info.get("commission", 0) or 0)
    direction = p["direction"]
    mult = float(p.get("multiplier") or info.get("multiplier", 1))
    lots = int(p.get("lots_open", p.get("lots", 1)) or 1)
    pnl = pnl_of(direction, fill_of(p), cur, mult, lots)
    close_comm = comm * lots
    roll_comm = comm * lots * 2
    return (
        f"【换月提醒】今日处于 {roll['target']} 窗口（换月日 {roll['anchor'].isoformat()}），"
        f"规则只提醒不强制平仓，请二选一："
        f"① 移仓到新主力合约：平旧仓+新主力同方向开仓，手续费约 {roll_comm:.0f} 元（双边），"
        f"另承担新旧主力价差（需盘面确认），先实现浮盈亏约 {pnl:+.0f} 元；"
        f"② 直接平仓：平仓手续费约 {close_comm:.0f} 元，锁定浮盈亏约 {pnl:+.0f} 元；"
        f"成本对比：移仓比直接平仓多约 {close_comm:.0f} 元手续费+新旧价差，需趋势延续覆盖。"
        f"操作建议：趋势未变且价差合理优先①移仓，已接近止盈/止损或价差不划算优先②直接平仓；"
        f"最迟须在 {roll['anchor'].isoformat()} 14:30 前处理，否则按规则强制离场。"
    )


def archive_one(p, close_price, pnl, exit_reason, close_date):
    """完整离场时把条目归档到 closed_trades.json（挂单未成交也记录为 pnl=0 的失效事件）。
    返回归档记录字典（方便调用方同步 state.last_close）。"""
    record = {
        "id": p["id"],
        "product": p["product"],
        "name": p.get("name", p["product"]),
        "direction": p["direction"],
        "status": "closed",
        "entry_price": p.get("fill_price") or p.get("entry_price"),
        "entry_planned": p.get("entry_price"),
        "open_date": p.get("open_date", p.get("plan_date")),
        "close_date": close_date,
        "close_price": close_price,
        "exit_reason": exit_reason,
        "lots": p.get("lots_open", p.get("lots")),
        "multiplier": p.get("multiplier"),
        "pnl": round(pnl, 1),
        "stop_loss": p.get("stop_loss"),
        "tp1": p.get("tp1"),
        "tp2": p.get("tp2"),
        "created_date": p.get("created_date"),
        "signal": p.get("signal"),
        "note": p.get("note", ""),
    }
    append_closed_trade(record, CLOSED_TRADES_PATH)
    return record


def main():
    cfg = load_config()
    positions = load_json(POSITION_PATH, [])
    state = load_json(STATE_PATH, {"cooldowns": {}})

    # ====== 决策闸门评估（只加风控闸门与状态展示，不改交易参数）======
    # 落锁后：只维护已有持仓，不提示新仓（pending 挂单不主动续挂/不催成交）。
    state, gate_m, gate_triggered = evaluate_gates(cfg, state, push_fn=push)
    gate_block = block_new_orders(state, cfg)
    if gate_block:
        print("🚨 闸门已落锁：仅维护已有持仓，不提示新仓。")

    active = [p for p in positions if p.get("status") in ("pending", "open")]
    if not active:
        # 即便无持仓/挂单，闸门评估（落锁/状态行）仍已完成；直接退出即可
        return

    syms = list(dict.fromkeys(cfg["products"][p["product"]]["sina"] for p in active))
    rt = fetch_realtime(syms)
    if not rt:
        print("未获取到实时行情，退出")
        return

    today = list(rt.values())[0]["date"]
    today_d = dt.date.fromisoformat(today)
    holidays = market_holidays(cfg, today_d)

    # ====== 强平/风险关 ======
    # 允许持仓过周末，只在两个时段触发离场：
    # 1. 法定节假日前最后交易日 14:30 后（周末不触发）
    # 2. 主力合约换月窗口：窗口内撤单；首日提醒；最后交易日 14:30 后强制离场
    now_hm = beijing_now().strftime("%H:%M")
    flatten_time = cfg.get("flatten_time", "14:30")
    flatten_now = (
        cfg.get("flatten_before_holiday", True)
        and is_pre_closure_day(today_d, holidays, only_holidays=True)
        and now_hm >= flatten_time
    )
    roll = contract_roll_window(today_d, holidays)
    roll_force_now = bool(roll and roll["is_last"] and now_hm >= flatten_time)

    events = []
    keep = []
    changed = False

    for p in positions:
        if p.get("status") not in ("pending", "open"):
            keep.append(p)
            continue

        q = rt.get(cfg["products"][p["product"]]["sina"])
        if not q:
            keep.append(p)
            continue

        today = q["date"]
        mult = float(p["multiplier"])
        direction = p["direction"]

        # ---------------- 挂单待成交 ----------------
        if p["status"] == "pending":
            # --- 优先级 0：闸门落锁 → 不提示新仓，pending 挂单一律撤单归档 ---
            if gate_block:
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "闸门撤单", "price": q["last"], "pnl": 0.0,
                    "advice": "【执行指令】决策闸门已落锁（停止实盘/仅观察），请立即撤销该挂单，"
                              "不建立新仓；已有持仓仍按规则维护。",
                })
                archive_one(p, q["last"], 0.0, "gate_cancel", today)
                changed = True
                continue
            # --- 优先级 1：节前/换月前撤单 ---
            if flatten_now and p["plan_date"] == today:
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "节前撤单",
                    "price": q["last"], "pnl": 0.0,
                    "advice": "【执行指令】今日为法定节假日前最后交易日，请立即撤销尚未成交的挂单，不持仓过节假日、不新开仓。",
                })
                archive_one(p, q["last"], 0.0, "pre_flatten_cancel", today)
                changed = True
                continue
            if roll:
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "换月前撤单", "price": q["last"], "pnl": 0.0,
                    "advice": (
                        f"【执行指令】今日处于 {roll['target']} 窗口，按规则不持仓过主力换月、"
                        f"窗口内不发新挂单/不开新仓，请立即撤销尚未成交的挂单。"
                    ),
                })
                archive_one(p, q["last"], 0.0, "roll_cancel", today)
                changed = True
                continue

            # --- 优先级 2：检测是否已成交（不管是不是 plan_date 当天！）---
            # 挂单可能在 plan_date 之前就被触发（用户提前挂，或 AI 调整了 plan_date 但
            # 用户照原 entry 挂了云条件单），这里必须每天都检测
            def check_filled(direction, entry, open_, high_, low_):
                if direction == "long":
                    return (high_ >= entry, open_ >= entry)  # (filled, gapped)
                return (low_ <= entry, open_ <= entry)

            filled, gapped = check_filled(direction, p["entry_price"], q["open"], q["high"], q["low"])
            if filled:
                fill = q["open"] if gapped else p["entry_price"]
                p["status"] = "open"
                p["open_date"] = today
                p["fill_price"] = fill
                advice = "已成交。止损 {}，止盈1 {}，止盈2 {}。".format(
                    p["stop_loss"], p["tp1"], p["tp2"])
                if abs(fill - p["entry_price"]) > 1e-9:
                    advice = "开盘跳空成交：成交价 {}（挂单价 {}）。".format(
                        fill, p["entry_price"]) + advice
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "挂单成交", "price": fill,
                    "pnl": 0.0,
                    "advice": advice,
                })
                changed = True
                keep.append(p)
                continue

            # --- 优先级 3：过期删除（plan_date 之后还没成交）---
            if today > p["plan_date"]:
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "挂单失效", "price": q["last"], "pnl": 0.0,
                    "advice": "挂单在 {} 未被触发，已自动撤销。".format(p["plan_date"]),
                })
                archive_one(p, q["last"], 0.0, "expired", today)
                changed = True
                continue  # 删除该挂单

            # --- 还没成交，也没过期 ---
            keep.append(p)
            continue

        # ---------------- 持仓中 ----------------
        p.setdefault("open_date", p.get("plan_date"))
        open_date = p["open_date"]
        # 隔日持仓用当日高低价（真实条件单从开盘就全天生效），当日成交只用当前价（保守）。
        # 但 TP1 触发后止损已被盘中上移保本 → 新止损是从那一刻才生效的条件单，
        # 不应再用"当日累计 high/low"判定（那包含了止损上移之前的历史行情），
        # 否则会出现"止损改到保本但开盘价就触发"的假阳性 bug。
        use_range = (open_date < today) and not p.get("tp1_done")
        hi = q["high"] if use_range else q["last"]
        lo = q["low"] if use_range else q["last"]
        cur = q["last"]
        lots_open = int(p.get("lots_open", p["lots"]))

        # ========== 先检测止损/止盈（优先级最高，任何时候都先处理）==========
        if direction == "long":
            stop_hit = lo <= p["stop_loss"]
            tp2_hit = hi >= p["tp2"]
            tp1_hit = hi >= p["tp1"]
        else:
            stop_hit = hi >= p["stop_loss"]
            tp2_hit = lo <= p["tp2"]
            tp1_hit = lo <= p["tp1"]

        # 1. 止损（保守优先：同时触及止损与其他条件时按止损处理）
        if stop_hit:
            pnl = pnl_of(direction, fill_of(p), p["stop_loss"], mult, lots_open)
            cool = pnl <= 0
            advice = "已按规则离场。" + ("进入 {} 天冷却期。".format(cfg["money"]["cooldown_days"])
                                     if cool else "该笔未亏损，不设冷却。")
            events.append({
                "product": p["name"], "direction": dir_cn(direction),
                "action": ("止损保本离场" if p.get("tp1_done") else "止损离场"),
                "price": p["stop_loss"], "pnl": pnl,
                "advice": advice,
            })
            if cool:
                state["cooldowns"][p["product"]] = add_days(today, int(cfg["money"]["cooldown_days"]))
            archive_one(p, p["stop_loss"], pnl, "stop", today)
            changed = True
            continue  # 删除持仓

        # 2. 第二止盈（全平）
        if tp2_hit:
            pnl = pnl_of(direction, fill_of(p), p["tp2"], mult, lots_open)
            events.append({
                "product": p["name"], "direction": dir_cn(direction),
                "action": "第二止盈全平", "price": p["tp2"], "pnl": pnl,
                "advice": "已达止盈2，全部平仓落袋。",
            })
            archive_one(p, p["tp2"], pnl, "tp2", today)
            changed = True
            continue

        # 3. 第一止盈（减仓 + 止损上移保本）
        if tp1_hit and not p.get("tp1_done"):
            if lots_open <= 1:
                action = "TP1 ⚠️ 手动上移保本"
                advice = (
                    f"【手动操作提醒】手持仓 TP1={p['tp1']} 已触发！\n"
                    f"  → 立刻把止损条件单上移到保本 {fill_of(p)}\n"
                    f"  系统内部已自动上移 stop_loss，但你的券商条件单需要你手动改。"
                )
                pnl = 0.0
            else:
                close_lots = int(math.floor(lots_open * float(cfg["exit"]["tp1_close_ratio"])))
                close_lots = max(1, min(close_lots, lots_open - 1))
                pnl = pnl_of(direction, fill_of(p), p["tp1"], mult, close_lots)
                p["lots_open"] = lots_open - close_lots
                action = "TP1 ⚠️ 手动减仓{}手".format(close_lots)
                advice = (
                    f"【手动操作提醒】{lots_open} 手持仓 TP1={p['tp1']} 已触发！\n"
                    f"  ① 立刻手动平 {close_lots} 手止盈（剩 {lots_open - close_lots} 手）\n"
                    f"  ② 止损条件单上移到保本 {fill_of(p)}\n"
                    f"  系统内部已自动上移 stop_loss 和减仓计数，但你的券商条件单需要你手动改。"
                )
            p["stop_loss"] = fill_of(p)
            p["tp1_done"] = True
            events.append({
                "product": p["name"], "direction": dir_cn(direction),
                "action": action, "price": p["tp1"], "pnl": pnl, "advice": advice,
            })
            changed = True
            keep.append(p)
            continue

        # 4. 时间止损（开仓日不计入，持有交易日数满 N 个触发）
        held = trading_days_held(cfg, p["product"], open_date, today, holidays)
        if held >= int(cfg["exit"]["max_hold_days"]):
            pnl = pnl_of(direction, fill_of(p), cur, mult, lots_open)
            events.append({
                "product": p["name"], "direction": dir_cn(direction),
                "action": "到期平仓", "price": cur, "pnl": pnl,
                "advice": "持仓已满 {} 个交易日（开仓日不计入），按市价平仓。".format(
                    cfg["exit"]["max_hold_days"]),
            })
            archive_one(p, cur, pnl, "time", today)
            changed = True
            continue

        # ========== 法定节假日前强平（周末不触发，允许持仓过周末）==========
        if flatten_now:
            pnl = pnl_of(direction, fill_of(p), cur, mult, lots_open)
            lo, hi = suggested_close_range(cfg, p, cur)
            events.append({
                "product": p["name"], "direction": dir_cn(direction),
                "action": "节前强平指令", "price": cur, "pnl": pnl,
                "advice": (
                    f"【执行指令】今日为法定节假日前最后交易日，已过 {flatten_time}，"
                    f"按规则不持仓过节假日；请立即市价平仓（建议成交价区间 "
                    f"{fmt_number(lo)}~{fmt_number(hi)}，现价±0.5×ATR）。"
                ),
            })
            archive_one(p, cur, pnl, "pre_flatten", today)
            changed = True
            continue

        # ========== 主力合约换月窗口（首日提醒，最后交易日 14:30 后强制离场）==========
        if roll:
            if roll_force_now:
                pnl = pnl_of(direction, fill_of(p), cur, mult, lots_open)
                lo, hi = suggested_close_range(cfg, p, cur)
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "换月前强平指令", "price": cur, "pnl": pnl,
                    "advice": (
                        f"【执行指令】今日为 {roll['target']} 窗口最后一个交易日，"
                        f"已过 {flatten_time} 仍未处理；按规则不持仓过主力合约换月，"
                        f"请立即市价平仓（建议成交价区间 {fmt_number(lo)}~{fmt_number(hi)}，"
                        f"现价±0.5×ATR）。"
                    ),
                })
                archive_one(p, cur, pnl, "roll_flatten", today)
                changed = True
                continue
            if p.get("roll_reminded") != roll["target"]:
                events.append({
                    "product": p["name"], "direction": dir_cn(direction),
                    "action": "换月提醒", "price": cur, "pnl": 0.0,
                    "advice": roll_reminder_advice(cfg, p, cur, roll),
                })
                p["roll_reminded"] = roll["target"]
                p["last_price"] = cur
                p["last_check"] = today
                changed = True
                keep.append(p)
                continue

        # 无触发
        p["last_price"] = cur
        p["last_check"] = today
        keep.append(p)

    if changed:
        save_json(POSITION_PATH, keep)
        state["last_monitor_time"] = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
        # 同步 last_close：取 closed_trades.json 最后一条
        all_closed = load_json(CLOSED_TRADES_PATH, [])
        if all_closed:
            last = all_closed[-1]
            state["last_close"] = {
                "id": last.get("id"),
                "product": last.get("product"),
                "pnl": last.get("pnl", 0),
                "close_price": last.get("close_price"),
                "exit_reason": last.get("exit_reason"),
            }
        save_json(STATE_PATH, state)

    if events:
        md = build_markdown(events, keep, rt, cfg, state, gate_m)
        title = "【期货组合】持仓提醒 {} 项".format(len(events))
        push(title, md, cfg)
        print(md)
    else:
        print("无触发事件（{} 个持仓/挂单）".format(len(active)))


def build_markdown(events, keep, rt, cfg, gate_state=None, gate_metrics=None):
    lines = []
    lines.append("**时间**：{}".format(beijing_now().strftime("%Y-%m-%d %H:%M:%S")))
    if gate_state is not None and gate_metrics is not None:
        lines.append("**{}**".format(gates_status_str(gate_state, gate_metrics, cfg)))
    lines.append("")
    lines.append("### 触发事件")
    lines.append("| 品种 | 方向 | 触发 | 价格 | 预估盈亏(元) | 操作建议 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for e in events:
        lines.append("| {p} | {d} | {a} | {pr} | {pnl} | {ad} |".format(
            p=e["product"], d=e["direction"], a=e["action"], pr=e["price"],
            pnl=e["pnl"], ad=e["advice"]))

    open_pos = [p for p in keep if p.get("status") == "open"]
    pend = [p for p in keep if p.get("status") == "pending"]
    if open_pos or pend:
        lines.append("")
        lines.append("### 剩余持仓/挂单")
        lines.append("| 品种 | 方向 | 状态 | 成交/挂单价 | 现价 | 止损 | 止盈1 | 止盈2 | 剩余手数 | 浮动盈亏 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for p in open_pos + pend:
            q = rt.get(cfg["products"][p["product"]]["sina"], {})
            cur = q.get("last", "")
            if p.get("status") == "open":
                fp = pnl_of(p["direction"], fill_of(p), cur, float(p["multiplier"]),
                            int(p.get("lots_open", p["lots"]))) if cur != "" else ""
            else:
                fp = "-"
            lines.append("| {n} | {d} | {st} | {e} | {c} | {sl} | {t1} | {t2} | {lo} | {fp} |".format(
                n=p["name"], d=dir_cn(p["direction"]),
                st="持仓中" if p["status"] == "open" else "待成交",
                e=p.get("fill_price", p.get("entry_price", "")), c=cur, sl=p["stop_loss"],
                t1=p["tp1"], t2=p["tp2"],
                lo=p.get("lots_open", p["lots"]), fp=fp))

    lines.append("")
    lines.append("> 风险提示：以上为机械规则触发结果，不构成投资建议。")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
