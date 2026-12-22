# -*- coding: utf-8 -*-
"""
steam-heat-radar / daily.py
===========================
日指标聚合 + 四类异动判定。

为什么要有「同时段对齐」：
    同一款游戏在 02:00 和 21:00 的并发人数能差 2-5 倍（欧美 / 亚洲活跃时段
    不同）。若直接拿两天的**全天**中位数相减，比出来的是「采样时段差」而不是
    「热度变化」。所以判定用的涨幅只在**两天都有采样的 hour_bucket** 上计算；
    两天采样时段完全不重叠时，宁可当天不出结论，也不产出假异动。

日指标（daily_metrics）口径：
    ccu_median / ccu_peak   当天各采样轮 concurrent_in_game 的中位数 / 峰值
    best_rank_*             当天各榜单的最靠前榜位（min）
    review_delta            当天最新评价总数 - 基线日最新评价总数

异动（anomaly_events）四类：
    surging         基线 CCU >= 500 且涨幅 >= 35%；或综合热玩榜上升 >= 15 位
    debut           基线日不在任何榜单 / 今天首次入池，今天进并发或热玩 Top100
                    或畅销前列
    discount_spike  当前折扣 >= 50% 且 CCU 涨 >= 20% 或榜位上升 >= 10 位
    cooling         基线 CCU >= 1000 且跌幅 >= 35%

一天只留一份结论：每次重算先 DELETE 当天旧事件（replace_day_events 内部完成）。
"""

import statistics
import sys
from collections import defaultdict

import db

# ---------------------------------------------------------------- 判定阈值
SURGE_BASE_CCU = 500          # 基线日 CCU 下限，避免小基数噪声
SURGE_GROWTH_PCT = 35.0       # 涨幅（%）
SURGE_RANK_GAIN = 15          # 或综合热玩榜上升位次

DEBUT_TOP_CCU = 100           # 并发 Top 100
DEBUT_TOP_MOST = 100          # 综合热玩 Top 100
DEBUT_TOP_SELLER = 20         # 畅销前列
DEBUT_TOP_NEW = 20            # 热门新品前列

DISCOUNT_MIN_PCT = 50         # 折扣门槛（%）
DISCOUNT_GROWTH_PCT = 20.0
DISCOUNT_RANK_GAIN = 10

COOLING_BASE_CCU = 1000
COOLING_GROWTH_PCT = -35.0


# ---------------------------------------------------------------- 小工具

def _pct(cur, base):
    """涨幅百分数（+35.0 表示 +35%）。基数无效返回 None。"""
    if cur is None or base is None or base <= 0:
        return None
    return round((cur - base) / base * 100, 1)


def _median(values):
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else None


def _best_rank(values):
    vals = [v for v in values if v is not None]
    return min(vals) if vals else None


def _latest(values):
    """按采集顺序取最后一个非空值（调用方需保证 rows 已按 snapshot 升序）。"""
    for v in reversed(values):
        if v is not None:
            return v
    return None


def _fmt_day(day):
    return (day or "")[5:] or "—"


# ---------------------------------------------------------------- 采样分组

def _rows_by_hour(day):
    """某天所有成功轮次的行 → {appid: {hour_bucket: [row, ...]}}，以及出现的小时桶。"""
    rows = db.metrics_of_day(day)
    per = defaultdict(lambda: defaultdict(list))
    hours = set()
    for r in rows:
        hour = r.get("hour_bucket")
        if hour is None:
            continue
        hours.add(hour)
        per[int(r["appid"])][hour].append(r)
    return per, sorted(hours)


def align_pair(day, base_day):
    """把两天对齐到**共有小时桶**上。

    返回 (cur, base, hours)：
      cur / base —— {appid: {"ccu": 对齐后中位 CCU, "rank_most_played": 最好榜位,
                             "rank_ccu": 最好榜位, "rank_top_seller": ...,
                             "rank_new_trending": ...}}
      hours —— 共有时段桶（升序），空列表代表两天时段完全不重叠。
    """
    if not base_day:
        return {}, {}, []
    cur_per, cur_hours = _rows_by_hour(day)
    base_per, base_hours = _rows_by_hour(base_day)
    common = sorted(set(cur_hours) & set(base_hours))
    if not common:
        return {}, {}, []

    def collapse(per):
        out = {}
        for appid, by_hour in per.items():
            slots = [by_hour[h] for h in common if h in by_hour]
            if not slots:
                continue
            flat = [r for slot in slots for r in slot]
            # CCU：每小时先取该 hour 内的中位数，再跨小时取中位数
            hourly = [_median([r.get("concurrent_in_game") for r in slot])
                      for slot in slots]
            out[appid] = {
                "ccu": int(_median(hourly)) if _median(hourly) is not None else None,
                "rank_ccu": _best_rank([r.get("rank_ccu") for r in flat]),
                "rank_most_played": _best_rank([r.get("rank_most_played") for r in flat]),
                "rank_top_seller": _best_rank([r.get("rank_top_seller") for r in flat]),
                "rank_new_trending": _best_rank([r.get("rank_new_trending") for r in flat]),
                "discount_percent": _latest([r.get("discount_percent") for r in flat]),
            }
        return out

    return collapse(cur_per), collapse(base_per), common


# ---------------------------------------------------------------- 日聚合

def build_day_metrics(day):
    """当天的日指标行（不落库）。"""
    rows = db.metrics_of_day(day)
    if not rows:
        return []
    grouped = defaultdict(list)
    for r in rows:
        grouped[int(r["appid"])].append(r)

    # app_metrics 本身没有名字列，中文名以监控池为准（详情接口写入的是中文名）
    names = {appid: row.get("name") for appid, row in db.tracked_map().items()}

    items = []
    for appid, group in grouped.items():
        # metrics_of_day 已按 snapshots.id 升序
        items.append({
            "day": day,
            "appid": appid,
            "name": names.get(appid) or _latest([r.get("name") for r in group]),
            "ccu_median": _to_int(_median([r.get("concurrent_in_game") for r in group])),
            "ccu_peak": _to_int(_best_peak([r.get("concurrent_in_game") for r in group])),
            "best_rank_ccu": _best_rank([r.get("rank_ccu") for r in group]),
            "best_rank_most_played": _best_rank([r.get("rank_most_played") for r in group]),
            "last_week_rank": _latest([r.get("last_week_rank") for r in group]),
            "review_total": _to_int(_latest([r.get("review_total") for r in group])),
            "review_delta": None,
            "review_pct_global": _to_int(_latest([r.get("review_pct_global") for r in group])),
            "review_pct_schinese": _to_int(_latest([r.get("review_pct_schinese") for r in group])),
            "discount_percent": _to_int(_latest([r.get("discount_percent") for r in group])),
            "price_final_cny": _to_float(_latest([r.get("price_final_cny") for r in group])),
            "price_initial_cny": _to_float(_latest([r.get("price_initial_cny") for r in group])),
            "valid_slots": len(group),
        })
    return items


def _best_peak(values):
    vals = [v for v in values if v is not None]
    return max(vals) if vals else None


def _to_int(value):
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value):
    try:
        return None if value is None else round(float(value), 2)
    except (TypeError, ValueError):
        return None


def pick_baseline_day(day):
    """基线日：优先昨天（自然日），昨天没数据则退回最近一个有数据的日。"""
    candidates = db.previous_days(day, limit=10)
    if not candidates:
        return None
    yesterday = (db.datetime.strptime(day, "%Y-%m-%d")
                 - db.timedelta(days=1)).strftime("%Y-%m-%d")
    return yesterday if yesterday in candidates else candidates[0]


def aggregate_day(day):
    """聚合某天 → 写 daily_metrics（含 review_delta）。返回行数。

    review_delta 直接从**基线日的 app_metrics** 取「当天最后一次非空评价总数」，
    不读 daily_metrics —— 否则基线日尚未聚合时 review_delta 会整列为空
    （补跑历史某天时一定会遇到）。
    """
    items = build_day_metrics(day)
    if not items:
        return 0
    base_day = pick_baseline_day(day)
    base_reviews = _review_totals(base_day) if base_day else {}
    for it in items:
        base_total = base_reviews.get(it["appid"])
        cur_total = it.get("review_total")
        if base_total is not None and cur_total is not None:
            it["review_delta"] = cur_total - base_total
    with db.connect() as conn:
        written = db.upsert_daily_metrics(conn, items)
    return written


def _review_totals(day):
    """某天每款游戏最后一次非空的评价总数（app_metrics 按快照 id 升序遍历）。"""
    out = {}
    if not day:
        return out
    for r in db.metrics_of_day(day):
        total = r.get("review_total")
        if total is not None:
            out[int(r["appid"])] = int(total)
    return out


def _chart_ranks(day):
    """某天最后一次非空的畅销 / 新品榜位 → {appid: {...}}。

    daily_metrics 按任务规定只有 ccu / most_played 两类榜位，畅销与新品榜位
    只能回 app_metrics 取（debut 判定要用）。
    """
    out = {}
    if not day:
        return out
    for r in db.metrics_of_day(day):
        appid = int(r["appid"])
        slot = out.setdefault(appid, {"rank_top_seller": None,
                                      "rank_new_trending": None})
        for key in ("rank_top_seller", "rank_new_trending"):
            if r.get(key) is not None:
                slot[key] = r[key]
    return out


# ---------------------------------------------------------------- 异动判定

def _on_any_chart(row):
    """该行是否有任何榜位（池内被补全但没上榜的行榜位全为 None）。"""
    return any(row.get(k) is not None for k in
               ("best_rank_ccu", "best_rank_most_played",
                "rank_top_seller", "rank_new_trending"))


def detect_events(day, base_day, cur_aligned, base_aligned, hours):
    """对比基线与当天 → 事件列表（未落库）。"""
    if not base_day:
        return []
    cur_items = {int(r["appid"]): r for r in db.daily_metrics_of_day(day)}
    base_items = {int(r["appid"]): r for r in db.daily_metrics_of_day(base_day)}
    if not cur_items or not base_items:
        return []

    tracked = db.tracked_map()
    cur_charts = _chart_ranks(day)
    base_charts = _chart_ranks(base_day)
    events = []

    for appid, cur in cur_items.items():
        base = base_items.get(appid)
        name = cur.get("name") or (base or {}).get("name")
        if not name:
            name = f"App {appid}"

        cur_ccu = (cur_aligned.get(appid) or {}).get("ccu")
        base_ccu = (base_aligned.get(appid) or {}).get("ccu")
        growth = _pct(cur_ccu, base_ccu)

        cur_rank = (cur_aligned.get(appid) or {}).get("rank_most_played")
        base_rank = (base_aligned.get(appid) or {}).get("rank_most_played")
        rank_gain = (base_rank - cur_rank) if (base_rank and cur_rank) else None

        discount = cur.get("discount_percent")
        cur_chart = cur_charts.get(appid) or {}
        base_chart = base_charts.get(appid) or {}
        detail = {
            "aligned_hours": hours,
            "ccu_cur": cur_ccu,
            "ccu_base": base_ccu,
            "rank_cur": cur_rank,
            "rank_base": base_rank,
            "rank_ccu_cur": cur.get("best_rank_ccu"),
            "rank_ccu_base": (base or {}).get("best_rank_ccu"),
            "rank_top_seller_cur": cur_chart.get("rank_top_seller"),
            "rank_new_trending_cur": cur_chart.get("rank_new_trending"),
        }

        def add(event_type, reason):
            events.append({
                "appid": appid,
                "name": name,
                "event_type": event_type,
                "score_delta": rank_gain,
                "ccu_baseline": base_ccu,
                "ccu_current": cur_ccu,
                "growth_rate": (growth / 100.0
                                if growth is not None else None),
                "discount_percent": discount,
                "baseline_day": base_day,
                "detail": dict(detail, reason=reason),
            })

        # ① 飙升（折扣带动的情况单独归到 ③，同一涨幅不该在雷达里出现两次）
        discount_driven = bool(
            discount is not None and discount >= DISCOUNT_MIN_PCT
            and ((growth is not None and growth >= DISCOUNT_GROWTH_PCT)
                 or (rank_gain is not None and rank_gain >= DISCOUNT_RANK_GAIN)))
        surge_ccu = (base_ccu is not None and base_ccu >= SURGE_BASE_CCU
                     and growth is not None and growth >= SURGE_GROWTH_PCT)
        surge_rank = rank_gain is not None and rank_gain >= SURGE_RANK_GAIN
        if (surge_ccu or surge_rank) and not discount_driven:
            bits = []
            if surge_ccu:
                bits.append(f"CCU {base_ccu:,} → {cur_ccu:,}（{growth:+.1f}%）")
            if surge_rank:
                bits.append(f"综合热玩榜 {base_rank} → {cur_rank}（↑{rank_gain} 位）")
            add("surging", "；".join(bits))

        # ② 空降 / 新晋：基线日不在任何榜单，今天进并发/热玩 Top100 或畅销/新品前列
        debut_hit = (
            (cur.get("best_rank_ccu") is not None
             and cur["best_rank_ccu"] <= DEBUT_TOP_CCU)
            or (cur.get("best_rank_most_played") is not None
                and cur["best_rank_most_played"] <= DEBUT_TOP_MOST)
            or (cur_chart.get("rank_top_seller") is not None
                and cur_chart["rank_top_seller"] <= DEBUT_TOP_SELLER)
            or (cur_chart.get("rank_new_trending") is not None
                and cur_chart["rank_new_trending"] <= DEBUT_TOP_NEW)
        )
        base_on_chart = bool(
            base and (_on_any_chart(base)
                      or base_chart.get("rank_top_seller") is not None
                      or base_chart.get("rank_new_trending") is not None))
        if debut_hit and not base_on_chart:
            t = tracked.get(appid) or {}
            first_seen = (t.get("added_at") or "")[:10]
            if not base:
                tail = "基线日没有任何记录"
            elif first_seen == day:
                tail = "今天首次入池"
            else:
                tail = "基线日不在任何榜单"
            add("debut", f"{tail}；今日并发第 {cur.get('best_rank_ccu') or '—'}、"
                         f"热玩第 {cur.get('best_rank_most_played') or '—'}")

        # ③ 折扣带动
        if discount_driven:
            bits = [f"折扣 {discount}%"]
            if growth is not None and growth >= DISCOUNT_GROWTH_PCT:
                bits.append(f"CCU {base_ccu:,} → {cur_ccu:,}（{growth:+.1f}%）")
            if rank_gain is not None and rank_gain >= DISCOUNT_RANK_GAIN:
                bits.append(f"热玩榜 {base_rank} → {cur_rank}（↑{rank_gain} 位）")
            add("discount_spike", "；".join(bits))

        # ④ 回落
        if (base_ccu is not None and base_ccu >= COOLING_BASE_CCU
                and growth is not None and growth <= COOLING_GROWTH_PCT):
            add("cooling", f"CCU {base_ccu:,} → {cur_ccu:,}（{growth:+.1f}%）")

    events.sort(key=lambda e: (-(e["growth_rate"] or -9), e["appid"]))
    return events


def aggregate_and_detect(day=None, verbose=True):
    """一轮采集后的收尾：日聚合 → 异动判定 → 落库。返回摘要 dict。"""
    day = day or db.today_cn()
    apps = aggregate_day(day)
    base_day = pick_baseline_day(day)
    # 基线日可能只有轮次快照、还没聚合过（历史库 / 补跑某天）。
    # 判定读的是 daily_metrics，缺了就现场补算，否则所有事件都会判定不出来。
    if base_day and not db.daily_metrics_of_day(base_day):
        if verbose:
            print(f"[聚合] 基线 {base_day} 无日指标，现场补算")
        aggregate_day(base_day)

    cur_aligned, base_aligned, hours = align_pair(day, base_day)
    if base_day and not hours:
        # 两天采样时段完全不重叠：任何涨幅都只是在比时段，不出结论。
        # 仍然走一次 replace_day_events(空)，清掉上一轮可能写下的假事件。
        events = []
        if verbose:
            print(f"[异动] {day}：与基线 {base_day} 采样时段无重叠，跳过判定")
    else:
        events = detect_events(day, base_day, cur_aligned, base_aligned, hours)

    with db.connect() as conn:
        written = db.replace_day_events(conn, day, events)

    if verbose:
        print(f"[异动] {day}：{written} 条（基线 {base_day or '无'}，"
              f"对齐时段 {hours}）")
    return {"day": day, "apps": apps, "events": written, "baseline_day": base_day}


# ---------------------------------------------------------------- CLI

def main(argv=None):
    argv = argv or sys.argv[1:]
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    db.init_db()
    days = argv or [r["day"] for r in db.recent_snapshots(limit=1)] or [db.today_cn()]
    for day in days:
        summary = aggregate_and_detect(day, verbose=True)
        print(f"  {summary['day']}: {summary['apps']} 款 · {summary['events']} 条异动")
    return 0


if __name__ == "__main__":
    sys.exit(main())