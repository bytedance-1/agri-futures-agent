# -*- coding: utf-8 -*-
"""
build_holidays.py —— 从日线数据反推法定休市日（2023-2025 补齐）
====================================================================
思路（不凭记忆编造）：
1. 拉取 config.json 内全部品种的日线（新浪主力连续），收集每个品种有 K 线的日期集合；
2. 取多品种**并集**作为"交易日"——某品种临时停盘/缺数据时，其它品种仍在交易，
   该日期不会被误判为休市；
3. 遍历日历中所有"工作日"（周一~周五），凡不在并集交易日内的，即为识别出的休市日；
4. 与在线接口 timor.tech 核对：标出 数据识别 ∩ 在线 、仅数据识别、仅在线 三类差异；
5. 结果写入离线文件 offline_holidays.json（仓库内，运行时优先使用）。

用法: python analysis/build_holidays.py
"""
from __future__ import annotations

import os
import sys
import json
import datetime as dt

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common import load_config, fetch_daily  # noqa: E402


def main():
    cfg = load_config()
    products = list(cfg["products"].keys())

    # 1) 拉数据，收集每个品种的交易日集合
    per_product = {}
    union = set()
    print("拉取日线数据 ...")
    for p in products:
        try:
            bars = fetch_daily(cfg["products"][p]["sina"], 1000)
            days = {b["date"] for b in bars}
            per_product[p] = days
            union |= days
            print("  {:>4}: {:>4} 根  {} ~ {}".format(
                p, len(bars), min(days), max(days)))
        except Exception as e:  # noqa
            print("  {:>4}: 拉取失败 {}".format(p, e))

    print("\n交易日并集: {} 天  ({} ~ {})".format(
        len(union), min(union), max(union)))

    # 2) 多品种交叉验证：找出"部分品种有、部分品种无"的日期（临时缺数，不算休市）
    alldays = sorted(union)
    lo, hi = alldays[0], alldays[-1]
    partial = []
    d = dt.date.fromisoformat(lo)
    end = dt.date.fromisoformat(hi)
    while d <= end:
        s = d.isoformat()
        if d.weekday() < 5 and s in union:
            present = [p for p, ds in per_product.items() if s in ds]
            if 0 < len(present) < len(per_product):
                missing = [p for p in per_product if s not in per_product.get(p, set())]
                partial.append((s, len(per_product) - len(present), ",".join(missing)))
        d += dt.timedelta(days=1)
    print("\n工作日但品种间不一致（临时缺数据，非休市）共 {} 天，示例:".format(len(partial)))
    for s, n, miss in partial[:10]:
        print("   {}  缺 {} 个品种: {}".format(s, n, miss))

    # 3) 反推休市日：工作日 且 不在并集交易日内
    inferred = set()
    d = dt.date.fromisoformat(lo)
    while d <= end:
        if d.weekday() < 5 and d.isoformat() not in union:
            inferred.add(d.isoformat())
        d += dt.timedelta(days=1)

    # 4) 与在线接口核对
    online = set()
    try:
        for y in (2023, 2024, 2025, 2026):
            import common
            online |= common._fetch_holiday_year(y)
        print("\n在线接口休市日合计: {} 天".format(len(online)))
    except Exception as e:  # noqa
        print("\n在线接口不可用: {}".format(e))

    only_inferred = sorted(inferred - online)
    only_online = sorted(online - inferred)
    both = sorted(inferred & online)

    print("\n=== 核对结果 ===")
    print("数据识别 ∩ 在线: {} 天".format(len(both)))
    print("仅数据识别（在线未列，需人工判断）: {} 天".format(len(only_inferred)))
    for s in only_inferred:
        print("     ", s)
    print("仅在线（在线列了但当日有 K 线，通常为调休补班/接口口径差异）: {} 天".format(len(only_online)))
    for s in only_online:
        print("     ", s)

    # 5) 最终采用的休市日 = 数据识别 ∪ 在线（并集），保证"节前离场"不漏判
    adopted = sorted(inferred | online)
    by_year = {}
    for s in adopted:
        by_year.setdefault(s[:4], 0)
        by_year[s[:4]] += 1
    print("\n=== 采用的休市日（按年） ===")
    for y in sorted(by_year):
        print("  {}: {} 天".format(y, by_year[y]))

    out = {
        "_meta": {
            "generated": dt.datetime.utcnow().isoformat() + "Z",
            "method": "多品种日线并集反推 ∪ 在线接口核对",
            "window": "{} ~ {}".format(lo, hi),
            "products_used": list(per_product.keys()),
            "trading_days_in_union": len(union),
            "only_inferred_not_online": only_inferred,
            "only_online_not_inferred": only_online,
        },
        "holidays": adopted,
    }
    out_path = os.path.join(_ROOT, "offline_holidays.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n已写入离线文件: {}".format(out_path))


if __name__ == "__main__":
    main()
