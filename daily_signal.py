# -*- coding: utf-8 -*-
"""
daily_signal.py —— 每日盘后信号生成
-----------------------------------
运行时机：交易日 15:10（北京时间），周一到周五。
流程：拉取全品种日线 + 实时行情 -> 计算信号 -> 过滤/择优 -> 生成次日挂单计划
     -> 写入 position.json（status=pending，表示“挂单待成交”）-> 推送微信表格。

设计要点：
- 数据源为“主力连续”合约（如 RB0 / M0 / SR0），在新浪接口上即为拼接后的主力。
- 当日 K 线优先取日线接口；若日线尚未包含当日，则用实时行情合成当日 K 线。
- 只生成“挂单计划”，不会自动下单（GitHub Actions 无法下单），
  需要你在交易软件里按推送的“条件单/停损单”参数自行挂单。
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

from common import (POSITION_PATH, STATE_PATH, build_signal, contract_roll_window,
                    fetch_daily, fetch_realtime, load_config, load_json,
                    market_holidays, next_trading_day, pre_closure_info,
                    push, save_json, sma)
from gates import (block_new_orders, compute_metrics, evaluate_gates,
                   gates_status_str)


def dir_cn(direction):
    return "做多" if direction == "long" else "做空"


def round_to_tick(value, tick):
    """把价差 round 到最小变动单位 tick 的整数倍（取最近）。"""
    if tick is None or tick <= 0:
        return round(value)
    return round(value / tick) * tick


def fmt_int(v):
    """整数值去掉小数点展示。"""
    return int(v) if v == int(v) else v


def main(args=None):
    cfg = load_config()
    products = list(cfg["products"].keys())
    symbols = [cfg["products"][p]["sina"] for p in products]

    positions = load_json(POSITION_PATH, [])
    state = load_json(STATE_PATH, {"cooldowns": {}})
    cooldowns = state.get("cooldowns", {})

    # ====== 决策闸门评估（只加风控闸门与状态展示，不改交易参数）======
    # 落锁状态写入 state.json；触发时会推送样本评估报告并落盘报告文件。
    state, gate_m, gate_triggered = evaluate_gates(cfg, state, push_fn=push)
    gate_block = block_new_orders(state, cfg)
    if gate_block:
        print("🚨 闸门已落锁：禁止生成新挂单，仅观察/维护已有持仓。")

    rt = fetch_realtime(symbols)
    if not rt:
        print("未获取到实时行情，退出")
        return
    today = list(rt.values())[0]["date"]
    today_d = dt.date.fromisoformat(today)
    holidays = market_holidays(cfg, today_d)
    plan_date = next_trading_day(today_d, holidays).isoformat()

    active = [p for p in positions if p.get("status") in ("pending", "open")]
    held = {p["product"] for p in active}

    # 主力换月窗口：不发新挂单、不开新仓（今日或下一交易日任一落在窗口内均阻断）
    roll_block = (contract_roll_window(today_d, holidays)
                  or contract_roll_window(dt.date.fromisoformat(plan_date), holidays))

    # 已占用的“关联品种组”（M 与 RM 高度相关，同时持仓等于重复风险）
    groups = [tuple(g) for g in cfg.get("correlation_groups", [])]
    occupied_groups = set()
    for g in groups:
        if any(p["product"] in g for p in active):
            occupied_groups.add(g)

    results = []   # (product, signal|None, reason)
    bars_by_prod = {}   # 保存每个品种的 bars，供 market_observation 用
    signals = []
    for prod in products:
        sym = cfg["products"][prod]["sina"]
        try:
            bars = fetch_daily(sym, cfg["history_days"])
            q = rt.get(sym)
            if not q:
                results.append((prod, None, "无实时行情"))
                continue
            # 如日线未含当日，用实时行情合成当日K线
            if not bars or bars[-1]["date"] != q["date"]:
                bars.append({
                    "date": q["date"], "open": q["open"], "high": q["high"],
                    "low": q["low"], "close": q["last"],
                    "volume": q["volume"], "oi": q["oi"], "settle": 0.0,
                })
            bars_by_prod[prod] = bars
            sig, reason = build_signal(cfg, prod, bars)
            results.append((prod, sig, reason))
            if sig:
                signals.append(sig)
        except Exception as e:  # noqa
            results.append((prod, None, "出错: {}".format(e)))

    # ---- 刷新 pending 挂单里的陈旧信号数据 ----
    # 原挂单的 signal.ma20/ma60 可能是创建那天的值，需要用今日 MA 覆盖，
    # 避免 AI 复核时基于陈旧数据（比如 MA60 实际已经下移了，但挂单里还记着上周的值）
    def refresh_stale_signal(active, bars_by_prod):
        for p in active:
            prod = p.get("product")
            sig = p.get("signal", {})
            if prod not in bars_by_prod:
                continue
            bars = bars_by_prod[prod]
            closes = [b["close"] for b in bars]
            sig["ma20"] = round(float(sma(closes[-20:])), 2)
            sig["ma60"] = round(float(sma(closes[-60:])), 2)
            if len(bars) >= 20:
                from common import wilder_atr
                atr = wilder_atr(bars, 20)
                sig["atr"] = round(atr[-1], 2)

    refresh_stale_signal(active, bars_by_prod)

    # ---- 校验 pending 挂单的条件单方向有效性 ----
    # 云条件单（trigger order）规则：
    #   做多 long → entry 必须 > 当前价（追涨确认突破）
    #   做空 short → entry 必须 < 当前价（追跌确认跌破）
    # 如果方向反了，脚本自动修正 entry 到正确方向 + tick_offset
    def validate_trigger_direction(active, bars_by_prod, tick_offset=5):
        """tick_offset: 条件单触发价偏离当前价的最小 tick 数"""
        for p in active:
            if p.get("status") != "pending":
                continue
            prod = p.get("product")
            if prod not in bars_by_prod:
                continue
            bars = bars_by_prod[prod]
            current = bars[-1]["close"]
            entry = p.get("entry_price")
            direction = p.get("direction")

            valid = (
                (direction == "long" and entry > current) or
                (direction == "short" and entry < current)
            )
            if not valid:
                # 自动修正到正确方向
                if direction == "long":
                    new_entry = round(current + tick_offset, 2)
                else:
                    new_entry = round(current - tick_offset, 2)
                print(f"⚠️ [{p['id']}] 条件单方向无效：{direction} entry={entry} {'<=' if direction=='long' else '>='} current={current}")
                print(f"   → 自动修正为 entry={new_entry}（{tick_offset} tick 偏移量）")
                p["entry_price"] = new_entry
                # 同时重算止损止盈（保持 ATR 比例不变）
                atr = p.get("atr", 0) or 0
                if atr > 0:
                    sm_cfg = cfg["exit"]
                    if direction == "long":
                        p["stop_loss"] = round(new_entry - sm_cfg["stop_atr_mult"] * atr, 2)
                        p["tp1"] = round(new_entry + sm_cfg["tp1_atr_mult"] * atr, 2)
                        p["tp2"] = round(new_entry + sm_cfg["tp2_atr_mult"] * atr, 2)
                    else:
                        p["stop_loss"] = round(new_entry + sm_cfg["stop_atr_mult"] * atr, 2)
                        p["tp1"] = round(new_entry - sm_cfg["tp1_atr_mult"] * atr, 2)
                        p["tp2"] = round(new_entry - sm_cfg["tp2_atr_mult"] * atr, 2)
                p.setdefault("signal", {})["direction_fixed"] = {
                    "from": entry, "to": new_entry, "current": current,
                    "reason": "条件单方向反了（价格已达到），自动修正"
                }

    validate_trigger_direction(active, bars_by_prod)

    # ---- 安全网：检测 pending 挂单是否今日已成交 ----
    # position_monitor 每 30 分钟跑一次，但若 cron 故障/夜盘漏监控，这里作为日终兜底
    def daily_filled_check(active, bars_by_prod):
        """用今日日线 high/low 检测 pending 挂单是否已被触发"""
        for p in active:
            if p.get("status") != "pending":
                continue
            prod = p.get("product")
            if prod not in bars_by_prod:
                continue
            bars = bars_by_prod[prod]
            today_bar = bars[-1]  # 今日（或最新）日线
            entry = p["entry_price"]
            direction = p["direction"]
            high_, low_, open_ = today_bar["high"], today_bar["low"], today_bar["open"]

            if direction == "long":
                filled = high_ >= entry
                gapped = open_ >= entry
            else:
                filled = low_ <= entry
                gapped = open_ <= entry

            if filled:
                fill = open_ if gapped else entry
                print(f"🔴 [安全网检测] {p['id']} 今日已成交！high={high_} low={low_} entry={entry}")
                print(f"   自动更新: pending→open, fill={fill}, open_date={today_bar['date']}")
                p["status"] = "open"
                p["fill_price"] = fill
                p["open_date"] = today_bar["date"]
                # 止损止盈不变（用创建当天算的就行，成交价和 entry 一致）
                p.setdefault("signal", {})["daily_check_note"] = \
                    f"日终兜底检测成交（position_monitor 可能漏监控），fill={fill}"

    daily_filled_check(active, bars_by_prod)

    # ---- 择优：同方向多信号保留成交量放大最高者；再应用组合约束 ----
    signals.sort(key=lambda s: s["vol_ratio"], reverse=True)
    selected = []
    for s in signals:
        prod = s["product"]
        if gate_block:
            s["skip"] = "闸门已落锁，仅观察不开新仓"
            continue
        if roll_block:
            s["skip"] = "主力换月窗口不开新仓"
            continue
        if prod in held:
            s["skip"] = "该品种已持仓/已挂单"
            continue
        if cooldowns.get(prod, "") and cooldowns[prod] >= today:
            s["skip"] = "冷却期至 {}".format(cooldowns[prod])
            continue
        grp = next((g for g in groups if prod in g), None)
        if grp and grp in occupied_groups:
            s["skip"] = "关联品种已持仓(相关性约束)"
            continue
        if len(active) + len(selected) >= int(cfg["money"]["max_positions"]):
            s["skip"] = "已达最大持仓数"
            continue
        if s["lots"] < 1:
            s["skip"] = "手数为0（风险/保证金约束）"
            continue
        selected.append(s)
        if grp:
            occupied_groups.add(grp)

    # ---- 生成挂单计划写入 position.json ----
    new_positions = []
    for s in selected:
        new_positions.append({
            "id": "{}-{}-{}".format(s["product"], today_d.strftime("%Y%m%d"), "L" if s["direction"] == "long" else "S"),
            "product": s["product"],
            "name": s["name"],
            "direction": s["direction"],
            "status": "pending",
            "plan_date": plan_date,
            "entry_price": s["entry"],
            "lots": s["lots"],
            "lots_open": s["lots"],
            "stop_loss": s["stop"],
            "initial_stop": s["stop"],
            "tp1": s["tp1"],
            "tp2": s["tp2"],
            "tp1_done": False,
            "atr": s["atr20"],
            "multiplier": cfg["products"][s["product"]]["multiplier"],
            "margin_per_lot": s["margin_per_lot"],
            "risk_per_lot": s["risk_per_lot"],
            "created_date": today,
            "signal": {
                "vol_ratio": round(s["vol_ratio"], 2),
                "vol_rank": round(s["vol_rank"], 2),
                "oi_delta": round(s["oi_delta"], 0),
                "body_pct": round(s["body_pct"] * 100, 2),
                "close_pos": round(s["close_pos"], 2),
                "ma20": s["ma20"],
                "ma60": s["ma60"],
            },
        })
    if new_positions:
        positions.extend(new_positions)
        save_json(POSITION_PATH, positions)
    state["last_signal_date"] = today
    save_json(STATE_PATH, state)

    md = build_markdown(cfg, today, plan_date, results, selected, active,
                        bars_by_prod, rt, holidays, state, gate_m)
    title = "【期货组合】盘后信号 {} 生成{}条挂单".format(today, len(selected))

    # 推送 / 写文件 / stdout 三种输出方式，由 args 控制
    if args and not args.no_push:
        push(title, md, cfg)
    if args and args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
        print("[out] Markdown 已写入 {}".format(args.out))
    else:
        print(md)


def fmt_price(v):
    """价格展示：最多两位小数，整数去掉小数。"""
    try:
        v = round(float(v), 2)
    except Exception:
        return v
    return int(v) if v == int(v) else v


def protection_price(direction, cost, cur, atr):
    """节前保护价：空单 min(成本价, 现价-1×ATR)，多单 max(成本价, 现价+1×ATR)。"""
    if direction == "short":
        return min(cost, cur - 1.0 * atr)
    return max(cost, cur + 1.0 * atr)


def build_pre_holiday_lines(cfg, countdown, active, rt,
                            holiday_name="法定节假日", closure_date=None):
    """生成「节前处理」段（从节前倒数第二个交易日起每日推送）。"""
    lines = []
    if countdown == 0:
        lines.append("### ⏰ 节前处理（今日为{}前最后交易日，14:30 后按规则强平）".format(
            holiday_name))
    else:
        date_txt = "，最后交易日 {}".format(closure_date.isoformat()) if closure_date else ""
        lines.append("### ⏰ 节前处理（距{}前最后交易日还剩 {} 个交易日{}）".format(
            holiday_name, countdown, date_txt))
    lines.append("")

    open_pos = [p for p in active if p.get("status") == "open"]
    pend_pos = [p for p in active if p.get("status") == "pending"]
    if not open_pos and not pend_pos:
        lines.append("- 当前无持仓/挂单，节前无需处理。")
        lines.append("")
        return lines

    for p in open_pos:
        prod = p["product"]
        direction = p["direction"]
        q = (rt or {}).get(cfg["products"][prod]["sina"], {})
        cur = float(q.get("last") or 0)
        cost = float(p.get("fill_price") or p.get("entry_price") or 0)
        atr = float(p.get("atr") or 0)
        lots = int(p.get("lots_open", p.get("lots", 1)))
        mult = float(p.get("multiplier") or cfg["products"][prod]["multiplier"])

        lines.append("#### {}（{}，{}）持仓中".format(
            p["name"], prod, dir_cn(direction)))
        if cur > 0 and cost > 0:
            prot = protection_price(direction, cost, cur, atr)
            pnl = ((cost - cur) if direction == "short" else (cur - cost)) * mult * lots
            formula = ("min(成本价 {}, 现价 {} - 1×ATR {})".format(
                fmt_price(cost), fmt_price(cur), fmt_price(atr))
                if direction == "short" else
                "max(成本价 {}, 现价 {} + 1×ATR {})".format(
                    fmt_price(cost), fmt_price(cur), fmt_price(atr)))
            reverse_w = "站上" if direction == "short" else "跌破"
            lines.append("- 现价 {}，成本价 {}，ATR {}；**保护价 {}**（{}）；反向{}该价即市价平（保护价 {}）。".format(
                fmt_price(cur), fmt_price(cost), fmt_price(atr),
                fmt_price(prot), formula, reverse_w, fmt_price(prot)))
            lines.append("- 浮动盈亏约 {:+0.0f} 元。三选一：".format(pnl))
            hold_target = ("今日 14:30 后系统将按规则强平" if countdown == 0
                           else "持有至{}前最后交易日，届时 14:30 后系统按规则强平".format(holiday_name))
            lines.append("  1. **持有到节前最后交易日**：{}；期间若反向{}{}即市价平。".format(
                hold_target, reverse_w, fmt_price(prot)))
            lines.append("  2. **提前止盈**：把 TP1/TP2 适当拉近或到价主动平仓，先锁定部分/全部利润，同时守保护价 {}。".format(
                fmt_price(prot)))
            lines.append("  3. **立即市价平仓**：按现价 {} 市价平掉，直接锁定浮动盈亏 {:+0.0f} 元。".format(
                fmt_price(cur), pnl))
        else:
            reverse_w = "站上" if direction == "short" else "跌破"
            lines.append("- 缺少实时行情/成本数据，无法计算保护价；请按盘面三选一：持有到节前最后交易日 / 提前止盈 / 立即市价平。")
            lines.append("  - 保护价口径：空单 min(成本价, 现价-1×ATR)，多单 max(成本价, 现价+1×ATR)；反向{}该价即市价平。".format(reverse_w))
        lines.append("")

    for p in pend_pos:
        prod = p["product"]
        direction = p["direction"]
        if countdown == 0:
            advice = "建议立即撤单：今日为{}前最后交易日，不新开仓。".format(holiday_name)
        elif countdown == 1:
            advice = "建议撤单；若仍想观察，最多保留当日有效挂单，不追单、不续挂。"
        else:
            advice = "可继续挂单，但仅当日有效、节前不追单；若当日未触发，建议后续不再续挂。"
        lines.append("#### {}（{}，{}）待成交挂单".format(
            p["name"], prod, dir_cn(direction)))
        lines.append("- 挂单价 {}，计划交易日 {}；**仅当日有效、节前不追单**。".format(
            fmt_price(p.get("entry_price")), p.get("plan_date", "")))
        lines.append("- 建议：{}".format(advice))
        lines.append("")
    return lines


def build_markdown(cfg, today, plan_date, results, selected, active,
                   bars_by_prod=None, rt=None, holidays=None,
                   gate_state=None, gate_metrics=None):
    if holidays is None:
        holidays = set((cfg or {}).get("holidays", []))
    today_d = dt.date.fromisoformat(today)
    lines = []
    lines.append("**信号日期**：{}　**挂单交易日**：{}".format(today, plan_date))
    lines.append("**资金**：{}元　单笔风险{}%　单品种保证金上限{}%".format(
        cfg["money"]["initial_capital"],
        int(cfg["money"]["risk_per_trade"] * 100),
        int(cfg["money"]["max_margin_ratio"] * 100)))
    # 决策闸门状态行：让用户随时看到距触发还有多远（与是否落锁无关）
    if gate_state is not None and gate_metrics is not None:
        lines.append("**{}**".format(gates_status_str(gate_state, gate_metrics, cfg)))
    lines.append("")

    # 主力换月窗口提示（窗口内不发新挂单、不开新仓）
    roll_block = (contract_roll_window(today_d, holidays)
                  or contract_roll_window(dt.date.fromisoformat(plan_date), holidays))
    if roll_block:
        lines.append("⚠️ **主力换月窗口（{}）**：今日/下一交易日处于换月窗口，按规则不发新挂单、不开新仓；窗口内未成交挂单将撤销。".format(
            roll_block["target"]))
        lines.append("")

    # 节前处理段：节前倒数第二个交易日起每日推送
    pre_info = pre_closure_info(today_d, holidays)
    if pre_info:
        lines.extend(build_pre_holiday_lines(
            cfg, pre_info["countdown"], active, rt,
            pre_info["holiday_name"], pre_info["closure_date"]))

    if selected:
        lines.append("### 一、新挂单计划（{}条）".format(len(selected)))
        lines.append("| 品种 | 方向 | 挂单价 | 止损 | 止盈1 | 止盈2 | 手数 | 保证金/手 | 量比 | 止损价差 | 止盈价差(TP2) |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for s in selected:
            tick = cfg["products"][s["product"]].get("tick", 1)
            raw_stop = abs(s["stop"] - s["entry"])
            raw_tp2 = abs(s["tp2"] - s["entry"])
            stop_sp = round_to_tick(raw_stop, tick)
            tp2_sp = round_to_tick(raw_tp2, tick)
            lines.append("| {name}({prod}) | {d} | {e} | {sl} | {t1} | {t2} | {lots} | {mg} | {vr} | {ss} | {ts} |".format(
                name=s["name"], prod=s["product"], d=dir_cn(s["direction"]),
                e=s["entry"], sl=s["stop"], t1=s["tp1"], t2=s["tp2"],
                lots=s["lots"], mg=s["margin_per_lot"], vr=round(s["vol_ratio"], 2),
                ss=fmt_int(stop_sp), ts=fmt_int(tp2_sp)))
        lines.append("")

        # ---- 挂单时机提醒（允许持仓过周末，不再按周五限制挂单）----
        lines.append("✅ **现在就挂单**（条件单在 {} 触发；允许持仓过周末，节假日/主力换月前按规则离场）。".format(plan_date))
        for s in selected:
            p = cfg["products"][s["product"]]
            has_night = p.get("has_night", False)
            if not has_night:
                lines.append("- {} 无夜盘，最早明日 09:00 开盘才可能触发。".format(s["name"]))
        lines.append("- 挂单仅当日({})有效；未被触发则次日自动作废。".format(plan_date))
        lines.append("")

        # ---- 每个品种的详细挂单参数（含附加止损止盈价差）----
        lines.append("**挂单操作明细**（交易软件中按以下参数创建条件单）：")
        for s in selected:
            p = cfg["products"][s["product"]]
            tick = p.get("tick", 1)
            raw_stop = abs(s["stop"] - s["entry"])
            raw_tp1 = abs(s["tp1"] - s["entry"])
            raw_tp2 = abs(s["tp2"] - s["entry"])
            stop_sp = round_to_tick(raw_stop, tick)
            tp1_sp = round_to_tick(raw_tp1, tick)
            tp2_sp = round_to_tick(raw_tp2, tick)
            if s["direction"] == "long":
                trigger_cond = "≥ {}".format(s["entry"])
                trigger_action = "买入开仓{}手".format(s["lots"])
            else:
                trigger_cond = "≤ {}".format(s["entry"])
                trigger_action = "卖出开仓{}手".format(s["lots"])

            lines.append("")
            lines.append("**{name}（{d}）**".format(name=s["name"], d=dir_cn(s["direction"])))
            lines.append("- 触发条件：价格 {cond}，{act}，委托价**对手价**，手数 {lots}。".format(
                cond=trigger_cond, act=trigger_action, lots=s["lots"]))
            lines.append("- 期限：当日有效（{pd} 15:15 前）。".format(pd=plan_date))
            lines.append("- 附加止损止盈：选「限价止损+限价止盈」或「限价止损」。")
            lines.append("  - **止损价差 = {ss}**，委托价**市价**（自动兜底）。".format(ss=fmt_int(stop_sp)))
            lines.append("  - **止盈价差 = {ts}**，委托价**市价**（到 TP2 自动平仓离场）。".format(ts=fmt_int(tp2_sp)))
            lines.append("- 到价提醒（附加单表达不了，需手动）：")
            if s["lots"] <= 1:
                lines.append("  - **TP1 = {}**：提醒你把止损从 {} 手动上移到保本 {}，继续持有博 TP2。".format(
                    s["tp1"], s["stop"], s["entry"]))
            else:
                close_lots = max(1, int(s["lots"] * float(cfg["exit"]["tp1_close_ratio"])))
                remain = s["lots"] - close_lots
                lines.append("  - **TP1 = {}**：提醒你手动减仓{}手止盈 + 剩余{}手止损上移保本 {}。".format(
                    s["tp1"], close_lots, remain, s["entry"]))
            lines.append("  - **TP2 = {}**：附加止盈自动平仓；可再设提醒双保险。".format(s["tp2"]))
    else:
        lines.append("### 一、新挂单计划：无（今日无满足全部条件的信号）")
        lines.append("")

    lines.append("### 二、当前持仓/挂单（{}笔）".format(len(active)))
    if active:
        lines.append("#### 完整挂单/持仓信息")
        for p in active:
            st = "待成交" if p.get("status") == "pending" else "持仓中"
            direction = p["direction"]
            entry = p.get("entry_price", p.get("fill_price"))
            stop = p["stop_loss"]
            tp1 = p.get("tp1")
            tp2 = p.get("tp2")
            atr = p.get("atr", 0)
            mult = p.get("multiplier", 5)
            lots = p.get("lots_open", p["lots"])

            # 价差方向修正：做多 entry→stop 向下，做空向上
            if direction == "long":
                risk_pts = round(entry - stop, 2)        # 正
                reward_tp1_pts = round(tp1 - entry, 2) if tp1 else None
                reward_tp2_pts = round(tp2 - entry, 2) if tp2 else None
            else:
                risk_pts = round(stop - entry, 2)        # 正（做空 stop>entry）
                reward_tp1_pts = round(entry - tp1, 2) if tp1 else None
                reward_tp2_pts = round(entry - tp2, 2) if tp2 else None

            risk_pct = round(risk_pts / entry * 100, 2) if entry else None
            risk_per_lot = round(risk_pts * mult, 2)   # 每手风险金额
            rr_tp1 = round(reward_tp1_pts / risk_pts, 2) if (risk_pts and reward_tp1_pts) else None
            rr_tp2 = round(reward_tp2_pts / risk_pts, 2) if (risk_pts and reward_tp2_pts) else None
            reward_tp1_per_lot = round(reward_tp1_pts * mult, 2) if reward_tp1_pts else None
            reward_tp2_per_lot = round(reward_tp2_pts * mult, 2) if reward_tp2_pts else None

            lines.append("")
            lines.append("**{name} {d} · {st}**（{id}）".format(
                name=p["name"], d=dir_cn(direction), st=st, id=p["id"]))
            lines.append("| 项 | 值 |")
            lines.append("| --- | --- |")
            lines.append("| 入场价 entry | **{}** |".format(entry))
            lines.append("| 止损 stop | {}（价差 {:+} 点，每手亏 {:+} 元，风险 {:.2f}%） |".format(
                stop, -risk_pts, -risk_per_lot, risk_pct if risk_pct else 0))
            if tp1 is not None:
                lines.append("| 止盈 TP1 | {}（价差 {:+} 点，每手盈 {:+} 元，盈亏比 1:{:.2f}） |".format(
                    tp1, reward_tp1_pts, reward_tp1_per_lot, rr_tp1 if rr_tp1 else 0))
            if tp2 is not None:
                lines.append("| 止盈 TP2 | {}（价差 {:+} 点，每手盈 {:+} 元，盈亏比 1:{:.2f}） |".format(
                    tp2, reward_tp2_pts, reward_tp2_per_lot, rr_tp2 if rr_tp2 else 0))
            lines.append("| 手数 / 乘数 | {} 手 × {} = 合约乘数 {} 元/点 |".format(lots, mult, mult))
            if atr:
                lines.append("| 20日 ATR | {:.2f} 点（波动参考） |".format(atr))

            # AI 调整说明
            if p.get("signal", {}).get("ai_adjusted"):
                reason = p["signal"].get("ai_adjust_reason", "")
                lines.append("| AI 调整 | ✅ {} |".format(reason))

            # 挂单有效期提醒（pending 状态）
            if p.get("status") == "pending":
                plan = p.get("plan_date", "")
                created = p.get("created_date", "")
                lines.append("| 挂单有效期 | 创建 {}，计划交易日 {}（到期前请确认是否需要重挂） |".format(created, plan))
    else:
        lines.append("（无）")
    lines.append("")

    lines.append("### 三、各品种过滤情况")
    for prod, sig, reason in results:
        nm = cfg["products"][prod]["name"]
        if sig:
            extra = ""
            if sig.get("skip"):
                extra = "（未入选：{}）".format(sig["skip"])
            elif sig in selected:
                extra = "（已入选）"
            lines.append("- {}：通过全部过滤 {}".format(nm, extra))
        else:
            lines.append("- {}：未通过 —— {}".format(nm, reason))

    lines.append("")

    # ---- 无信号且无持仓 → 追加市场观察（帮助理解"为什么没机会"+ 下次信号可能在哪）----
    if not selected and not active and bars_by_prod and rt:
        obs = build_market_observation(cfg, results, bars_by_prod, rt)
        if obs:
            lines.append("### 四、🔎 市场观察（无信号/无持仓时自动分析）")
            lines.extend(obs)
            lines.append("")

    lines.append("> 风险提示：本信号为机械规则计算结果，不构成投资建议。请自行确认仓位与风险。")
    return "\n".join(lines)


# ============================================================
# 无信号/无持仓时：市场观察（帮助理解"为什么没机会" + 下次信号可能在哪）
# ============================================================
def build_market_observation(cfg, results, bars_by_prod, rt):
    """
    当今天没有任何新信号、且 position.json 里也没有 pending/open 持仓时，
    生成一段"市场画像 + 差一点通过的品种 TOP3 + 方向性判断"。
    目的：让用户知道今天为什么没机会、哪几个品种最值得盯、以及本周整体处于什么状态。
    """
    from common import sma, pct_rank

    f = cfg["filters"]
    lines = []

    vol_ratios = []
    vol_ranks = []
    close_above_ma20 = []
    near_miss = []   # (prod, nm, vol_ratio, vol_rank, pass_rate, reason)
    direction_hints = []

    for prod, sig, reason in results:
        if prod not in bars_by_prod:
            continue
        bars = bars_by_prod[prod]
        if len(bars) < 21:
            continue
        t = bars[-1]
        closes = [b["close"] for b in bars]
        vols = [b["volume"] for b in bars]
        vol_ma20 = sma(vols[-(f["vol_ma_period"] + 1):-1])
        vol_ratio = t["volume"] / vol_ma20 if vol_ma20 > 0 else 0.0
        vol_rank = pct_rank(t["volume"], vols[-60:])
        ma20 = sma(closes[-f["ma_period"]:])

        vol_ratios.append(vol_ratio)
        vol_ranks.append(vol_rank)
        close_above_ma20.append(t["close"] > ma20)

        # 差一点通过：量能接近阈值（≥85%）但最后还是没过
        if not sig:
            pass_rate = min(vol_ratio / f["vol_mult"],
                            vol_rank / f["vol_pct_rank_min"])
            if pass_rate >= 0.85:
                near_miss.append({
                    "prod": prod,
                    "nm": cfg["products"][prod]["name"],
                    "vol_ratio": vol_ratio,
                    "vol_rank": vol_rank,
                    "pass_rate": pass_rate,
                    "reason": reason,
                })

        # 方向性提示：量比够（≥1.0）时看 MA20 位置
        if vol_ratio >= 1.0:
            direction_hints.append({
                "prod": prod,
                "nm": cfg["products"][prod]["name"],
                "above": t["close"] > ma20,
                "vol_ratio": vol_ratio,
            })

    n_total = len(vol_ratios)
    if n_total == 0:
        return []

    # --- 1. 今日量能全景 ---
    gte_15 = sum(1 for v in vol_ratios if v >= 1.5)
    gte_12 = sum(1 for v in vol_ratios if v >= 1.2)
    gte_10 = sum(1 for v in vol_ratios if v >= 1.0)
    below_10 = n_total - gte_10
    above_ma20 = sum(close_above_ma20)

    lines.append("**① 今日量能全景**")
    lines.append("量比分布：≥1.5({})　≥1.2({})　≥1.0({})　<1.0({})；MA20上方 {}/{} 个品种".format(
        gte_15, gte_12, gte_10, below_10, above_ma20, n_total))

    # 定性
    if gte_12 <= 1 and above_ma20 <= 3:
        lines.append("→ **今日整体观望期**：量能普遍偏弱，价格多数在 MA20 下方，趋势信号难以触发。")
    elif gte_12 >= 4:
        lines.append("→ **今日有结构性机会**：多品种量能放大，但可能因其他过滤项未完全达标。")
    else:
        lines.append("→ **今日弱震荡期**：部分品种有苗头但整体量能不足，信号概率偏低。")

    lines.append("")

    # --- 2. 差一点通过 TOP3 ---
    if near_miss:
        near_miss.sort(key=lambda x: x["pass_rate"], reverse=True)
        lines.append("**② 最接近信号的品种 TOP{}**（量能已够但卡其他过滤项，明日量能若放大就可能出信号）".format(
            min(3, len(near_miss))))
        for m in near_miss[:3]:
            lines.append("- {}({})：量比{:.2f}（阈值{}，{:.0%}）；卡点 → {}".format(
                m["nm"], m["prod"],
                m["vol_ratio"], f["vol_mult"], m["vol_ratio"] / f["vol_mult"],
                m["reason"]))
        lines.append("")

    # --- 3. 方向性判断 ---
    if direction_hints:
        longs = [h for h in direction_hints if h["above"]]
        shorts = [h for h in direction_hints if not h["above"]]
        lines.append("**③ 方向性观察**（今日量比≥1.0 的品种里，MA20 上方 {} 个、下方 {} 个）".format(
            len(longs), len(shorts)))
        if longs and not shorts:
            lines.append("→ **多头倾向明确**：{} 均站上 MA20，若量能继续放大，多头信号概率更高。".format(
                "、".join(h["nm"] for h in longs)))
        elif shorts and not longs:
            lines.append("→ **空头倾向明确**：{} 均在 MA20 下方，若量能继续放大，空头信号概率更高。".format(
                "、".join(h["nm"] for h in shorts)))
        elif longs and shorts:
            lines.append("→ **方向分化明显**：多头（{}）vs 空头（{}），今日更像板块轮动而非单边行情。".format(
                "、".join(h["nm"] for h in longs),
                "、".join(h["nm"] for h in shorts)))
        lines.append("")

    # --- 4. 下周展望 ---
    gte_10_ratio = gte_10 / n_total
    if gte_10_ratio < 0.4:
        lines.append("**④ 下周展望**：今日 ≤40% 品种量比≥1.0，组合规则偏趋势跟随，低量能环境下大概率继续观望。若本周已连续 3+ 天量能低迷，考虑降低交易频率以节省算力和监控精力。")
    elif near_miss and near_miss[0]["pass_rate"] >= 0.95:
        nm = near_miss[0]["nm"]
        lines.append("**④ 下周展望**：{} 今天量能几乎达标（{:.0%}），仅差 {}，是下周最值得盯的候选。".format(
            nm, near_miss[0]["pass_rate"], near_miss[0]["reason"].split(" —— ", 1)[-1] if "——" in near_miss[0]["reason"] else near_miss[0]["reason"]))
    else:
        lines.append("**④ 下周展望**：今天量能中性偏淡，信号概率偏低。关注本周后续量能是否恢复——若周内累计 ≥2 个交易日量比≥1.2 的品种数 ≥3，下周信号概率显著回升。")

    return lines


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="盘后信号生成")
    ap.add_argument("--no-push", action="store_true",
                    help="不自动推送 Server酱，由调用方推送（AI 复核后统一推）")
    ap.add_argument("--out", default=None,
                    help="把生成的 Markdown 写到指定文件，方便后续追加复核内容")
    main(ap.parse_args())
