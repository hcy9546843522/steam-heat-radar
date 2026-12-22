# -*- coding: utf-8 -*-
"""
steam-heat-radar / server.py
============================
FastAPI 后端：读 data/steam_radar.db 出榜，托管 static/ 单文件前端，提供采集与调度控制。

接口：
  GET  /api/rankings?type=ccu|most_played|top_seller|new_trending   实时榜单
  GET  /api/movers?days=7&event_type=all                            异动事件流
  GET  /api/search?q=黑神话                                          按名搜索（10 分钟缓存）
  GET  /api/app/{appid}                                             单游戏详情（本地历史 + 实时补全）
  POST /api/collect/trigger                                         手动触发一轮（防重入 409）
  GET  /api/collect/status                                          采集状态
  GET  /api/schedule                                                读调度配置
  POST /api/schedule                                                写调度配置
  GET  /                                                            看板

启动：uvicorn server:app --host 127.0.0.1 --port 8766
      python server.py --host 0.0.0.0 --port 8766
"""

import json
import os
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import collector
import db
import scheduler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 榜单类型 → app_metrics 的榜位列 / 昨日对比列
RANK_COLUMN = {
    "ccu": "rank_ccu",
    "most_played": "rank_most_played",
    "top_seller": "rank_top_seller",
    "new_trending": "rank_new_trending",
}
RANK_LABEL = dict(db.RANK_LABEL)

# 近 7 日走势在榜单里做迷你 sparkline 用
SPARK_DAYS = 7

# 按需详情缓存 TTL 的唯一实现在 collector（detail:{appid}，10 分钟）。
# 这里只做别名引用，避免 server 层再叠一层语义不同的缓存（两层 TTL 会让
# 「刷新实时」到底穿了几层变得说不清）。
DETAIL_TTL = collector.DETAIL_CACHE_TTL
SEARCH_TTL = 600          # 任务规定：按名搜索走 10 分钟缓存

# fast=1（本地秒开）允许从 detail: 旧缓存里捞简介 / 头图 / 公告这类
# 本地表根本没存的字段。7 天宽松 TTL —— 只用于「让秒开画面完整」，
# 不参与任何实时判定，过期了前端异步补全会立刻覆盖。
LOCAL_FILL_TTL = 7 * 24 * 3600


# ---------------------------------------------------------------- 采集状态与防重入

_collect_lock = threading.Lock()
_collect_state = {
    "running": False,
    "trigger": None,
    "started_at": None,
    "finished_at": None,
    "ok": None,
    "error": None,
    "snapshot_id": None,
    "apps_count": None,
    "requests_count": None,
    "duration_ms": None,
}


def _collect_worker(trigger):
    """后台跑一轮采集。异常必须吞掉并记进 status —— 后台线程抛异常没人接。"""
    try:
        result = collector.run_collection(trigger_type=trigger)
        if result is None:
            # collector 自己的串行锁被占用（理论上与上面那把锁重叠，属双保险）
            _collect_state.update({
                "ok": False, "error": "采集器正忙（串行锁被占用），本轮跳过",
            })
        else:
            _collect_state.update({
                "ok": True,
                "error": None,
                "snapshot_id": result["snapshot_id"],
                "apps_count": result["apps_count"],
                "requests_count": result["requests_count"],
                "duration_ms": result["duration_ms"],
            })
    except Exception as exc:                       # noqa: BLE001
        traceback.print_exc()
        _collect_state.update({"ok": False,
                               "error": f"{type(exc).__name__}: {exc}"})
    finally:
        _collect_state["running"] = False
        _collect_state["finished_at"] = db.now_iso()
        try:
            _collect_lock.release()
        except RuntimeError:
            pass


def start_collection(trigger="manual"):
    """尝试启动一轮采集，返回 False 表示已有一轮在跑。

    手动按钮与定时调度**共用这一处**，不要另建第二条采集入口 ——
    否则「定时到点时用户也点了手动」会并发打两轮，请求量直接翻倍。
    """
    if not _collect_lock.acquire(blocking=False):
        return False
    _collect_state.update({
        "running": True,
        "trigger": trigger,
        "started_at": db.now_iso(),
        "finished_at": None,
        "ok": None,
        "error": None,
        "snapshot_id": None,
        "apps_count": None,
        "requests_count": None,
        "duration_ms": None,
    })
    threading.Thread(target=_collect_worker, args=(trigger,),
                     name="steam-collect", daemon=True).start()
    return True


_scheduler = scheduler.Scheduler(fire=start_collection)


@asynccontextmanager
async def lifespan(_app):
    """启动：建表 + 拉起调度线程 + 预热标签映射；关闭：停调度。"""
    db.init_db()
    _scheduler.start()
    cfg = scheduler.load()
    print(f"[调度] {'已启用' if cfg['enabled'] else '未启用'} · 模式 {cfg['mode']} · "
          f"时刻 {','.join(cfg['times'])}", flush=True)
    print(f"[库] {db.DB_PATH}", flush=True)

    # 标签映射预热：放后台线程，绝不阻塞启动。
    # 首次运行会去上游拉一次 schinese 标签表（约 1-2s），失败则由内置字典兜底。
    def _prewarm_tags():
        try:
            mapping = collector.load_or_sync_tag_map()
            print(f"[标签] 中文标签映射就绪：{len(mapping)} 条", flush=True)
        except Exception as exc:                       # noqa: BLE001
            print(f"[标签] 预热失败（不影响使用）：{type(exc).__name__}: {exc}",
                  flush=True)

    threading.Thread(target=_prewarm_tags, name="tag-prewarm", daemon=True).start()
    try:
        yield
    finally:
        _scheduler.stop()


app = FastAPI(title="Steam 热度雷达", version="1.0", lifespan=lifespan)


# ---------------------------------------------------------------- 工具

def _day_before(day):
    """某自然日的前一天（YYYY-MM-DD）。"""
    try:
        return (datetime.strptime(day, "%Y-%m-%d")
                - db.timedelta(days=1)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _baseline_day(day):
    """对比基准日：优先昨天，昨天没数据时退回最近一个有成功采集的日。"""
    if not day:
        return None
    prev = db.previous_days(day, limit=10)
    if not prev:
        return None
    yesterday = _day_before(day)
    return yesterday if yesterday in prev else prev[0]


def _last_ranks(day):
    """某天每款游戏各榜单**最后一次非空**榜位 → {appid: {column: rank}}。

    不能只看最后一轮：畅销榜 / 新品榜不是每轮都采到同一批 appid，
    取「最后一次非空」才等价于「当天该榜的最终位置」。
    """
    out = {}
    if not day:
        return out
    for r in db.metrics_of_day(day):
        appid = int(r["appid"])
        slot = out.setdefault(appid, {})
        for col in RANK_COLUMN.values():
            if r.get(col) is not None:
                slot[col] = r[col]
    return out


def _ccu_series(appids, days=SPARK_DAYS):
    """近 N 个自然日指定 appid 的 ccu_median → {appid: [按天升序的序列]}。

    必须按 appid 过滤：daily_metrics 会逐日累积，全表扫再加 `day IN (...)` 子查询
    在库里攒几个月后就是几千行白读。
    """
    appids = [int(a) for a in appids]
    if not appids:
        return {}
    days = max(1, int(days))
    with db.connect() as conn:
        recent = [r["day"] for r in conn.execute(
            "SELECT DISTINCT day FROM daily_metrics ORDER BY day DESC LIMIT ?",
            (days,),
        ).fetchall()]
        if not recent:
            return {}
        q = ",".join("?" * len(appids))
        dq = ",".join("?" * len(recent))
        rows = conn.execute(
            f"""SELECT appid, day, ccu_median FROM daily_metrics
                WHERE appid IN ({q}) AND day IN ({dq})
                ORDER BY day ASC""",
            appids + recent,
        ).fetchall()
    out = {}
    for r in rows:
        out.setdefault(int(r["appid"]), []).append(r["ccu_median"])
    return out


def _tracked_flag(appid, tracked):
    row = tracked.get(int(appid))
    return bool(row and row.get("is_active"))


# ---------------------------------------------------------------- 榜单

@app.get("/api/rankings")
def api_rankings(
    type: str = Query("ccu"),                     # noqa: A002 - 对外参数名按任务约定
    limit: int = Query(100, ge=1, le=200),
):
    if type not in RANK_COLUMN:
        raise HTTPException(400, f"type 必须是 {'|'.join(RANK_COLUMN)} 之一")
    col = RANK_COLUMN[type]

    snap = db.latest_snapshot()
    if not snap:
        return JSONResponse({
            "meta": {"empty": True, "type": type, "label": RANK_LABEL[type],
                     "message": "还没有任何成功采集，请先点「立即采集」"},
            "rows": [], "count": 0,
        })

    day = snap["day"]
    base_day = _baseline_day(day)
    base_ranks = _last_ranks(base_day)
    base_daily = {int(r["appid"]): r
                  for r in (db.daily_metrics_of_day(base_day) if base_day else [])}
    tracked = db.tracked_map()

    rows = []
    for m in db.metrics_of_snapshot(snap["id"]):
        rank = m.get(col)
        if rank is None:
            continue
        appid = int(m["appid"])
        name = m.get("tracked_name")
        if not name:
            name = f"App {appid}"
        prev = base_ranks.get(appid, {}).get(col)
        daily = base_daily.get(appid) or {}
        ccu = m.get("concurrent_in_game")
        ccu_base = daily.get("ccu_median")
        ccu_growth = None
        if ccu is not None and ccu_base:
            ccu_growth = round((ccu - ccu_base) / ccu_base * 100, 1)
        week_rank = m.get("last_week_rank")
        tags_zh = collector.tags_zh_from_json(m.get("tags_json"), limit=5)
        row = {
            "appid": appid,
            "name": name,
            "rank": rank,
            "rank_prev": prev,
            "rank_delta": (prev - rank) if prev is not None else None,
            "concurrent_in_game": ccu,
            "ccu_prev": ccu_base,
            "ccu_growth": ccu_growth,
            "last_week_rank": week_rank,
            "week_delta": (week_rank - rank) if week_rank else None,
            "rank_ccu": m.get("rank_ccu"),
            "rank_most_played": m.get("rank_most_played"),
            "rank_top_seller": m.get("rank_top_seller"),
            "rank_new_trending": m.get("rank_new_trending"),
            "price_final_cny": m.get("price_final_cny"),
            "price_initial_cny": m.get("price_initial_cny"),
            "discount_percent": m.get("discount_percent"),
            # 免费 / 缺价必须由后端给结论：前端拿到的 price_final_cny 都是 None
            # 的话，免费游戏会跟「锁区 / 未发售」一起显示成「—」。
            "is_free": collector.derive_is_free(
                m.get("price_final_cny"), m.get("price_initial_cny"),
                m.get("discount_percent"), tags_zh),
            "review_total": m.get("review_total"),
            "review_pct_global": m.get("review_pct_global"),
            "review_pct_filtered": m.get("review_pct_filtered"),
            "review_pct_schinese": m.get("review_pct_schinese"),
            "review_desc_zh": m.get("review_desc_zh"),
            "release_date": m.get("release_date"),
            "in_pool": _tracked_flag(appid, tracked),
            "spark": [],
        }
        # 封面直链：优先用 tracked_apps 里落库的真实图床直链（新游旧拼法 404），
        # 没有时由 cover_urls 回退旧拼法 + tagid → 中文标签
        trk = tracked.get(appid) or {}
        row.update(collector.cover_urls(
            appid, header_url=trk.get("header_url"), cover_url=trk.get("cover_url")))
        row["tags_zh"] = tags_zh
        rows.append(row)

    rows.sort(key=lambda r: r["rank"])
    rows = rows[:limit]

    # sparkline 只给最终返回的这几十行取数；只有一天数据时退化成单点（前端会跳过绘制）
    spark = _ccu_series([r["appid"] for r in rows], SPARK_DAYS)
    for r in rows:
        series = spark.get(r["appid"])
        if not series and r["concurrent_in_game"] is not None:
            series = [r["concurrent_in_game"]]
        r["spark"] = series or []

    return {
        "meta": {
            "empty": False,
            "type": type,
            "label": RANK_LABEL[type],
            "snapshot_id": snap["id"],
            "collected_at": snap["collected_at"],
            "day": day,
            "baseline_day": base_day,
            "count": len(rows),
            "spark_days": SPARK_DAYS,
        },
        "rows": rows,
    }


# ---------------------------------------------------------------- 异动事件流

@app.get("/api/movers")
def api_movers(
    days: int = Query(7, ge=1, le=60),
    event_type: str = Query("all"),
):
    if event_type != "all" and event_type not in db.EVENT_TYPES:
        raise HTTPException(400, f"event_type 必须是 all|{'|'.join(db.EVENT_TYPES)}")

    rows, latest = db.events_between(days=days, event_type=event_type)
    out = []
    for r in rows:
        try:
            detail = json.loads(r.get("detail_json") or "{}")
        except ValueError:
            detail = {}
        out.append({
            "id": r["id"],
            "day": r["day"],
            "baseline_day": r["baseline_day"],
            "appid": r["appid"],
            "name": r["name"] or f"App {r['appid']}",
            "event_type": r["event_type"],
            "event_label": db.EVENT_LABEL.get(r["event_type"], r["event_type"]),
            "event_color": db.EVENT_COLOR.get(r["event_type"], "#8b98a9"),
            "score_delta": r["score_delta"],
            "ccu_baseline": r["ccu_baseline"],
            "ccu_current": r["ccu_current"],
            "growth_rate": r["growth_rate"],
            "discount_percent": r["discount_percent"],
            "reason": detail.get("reason"),
            "detail": detail,
            "created_at": r["created_at"],
        })

    # 分类计数必须是不带 filter 的全量口径 —— 否则前端在「只看飙升」时，
    # 其它三个筛选标签上的数字会全变成 0，看起来像没有事件。
    counts = {k: 0 for k in db.EVENT_TYPES}
    if latest:
        all_rows, _ = db.events_between(days=days, event_type=None, limit=5000)
        for r in all_rows:
            if r["event_type"] in counts:
                counts[r["event_type"]] += 1

    return {
        "meta": {
            "days": days,
            "event_type": event_type,
            "latest_day": latest,
            "count": len(out),
            "counts": counts,
            "labels": db.EVENT_LABEL,
            "colors": db.EVENT_COLOR,
            "empty": not out,
        },
        "rows": out,
    }


# ---------------------------------------------------------------- 搜索

@app.get("/api/search")
def api_search(q: str = Query("", min_length=0)):
    term = (q or "").strip()
    if not term:
        return {"q": "", "cached": False, "count": 0, "items": []}

    key = f"search:{term.lower()}"
    cached = db.cache_get(key, ttl_seconds=SEARCH_TTL)
    if cached is not None:
        items, is_cached = cached, True
    else:
        items, is_cached = collector.search_steam_apps(term), False
        # 空结果也缓存：否则一个查不到的词会被反复打上游
        db.cache_set(key, items)

    tracked = db.tracked_map()
    for it in items:
        it["in_pool"] = _tracked_flag(it["appid"], tracked)
        # 搜索项没有标签通道，只能按价格判定（免费品上游给 final=0）
        it["is_free"] = collector.derive_is_free(
            it.get("price_final_cny"), it.get("price_initial_cny"), None)
    return {"q": term, "cached": is_cached, "count": len(items), "items": items}


# ---------------------------------------------------------------- 单游戏详情

def _app_events(appid, limit_days=30):
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM anomaly_events WHERE appid=?
               ORDER BY day DESC, id DESC LIMIT ?""",
            (int(appid), limit_days),
        ).fetchall()
    return [{
        "day": r["day"],
        "baseline_day": r["baseline_day"],
        "event_type": r["event_type"],
        "event_label": db.EVENT_LABEL.get(r["event_type"], r["event_type"]),
        "event_color": db.EVENT_COLOR.get(r["event_type"], "#8b98a9"),
        "growth_rate": r["growth_rate"],
        "score_delta": r["score_delta"],
        "ccu_baseline": r["ccu_baseline"],
        "ccu_current": r["ccu_current"],
    } for r in rows]


def _app_now(appid, col_names=None):
    """最新一轮快照里该游戏的指标行（可能为 None：不在池里 / 本轮没采到）。"""
    snap = db.latest_snapshot()
    if not snap:
        return None
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM app_metrics WHERE snapshot_id=? AND appid=?",
            (snap["id"], int(appid)),
        ).fetchone()
    return dict(row) if row else None


def _cached_detail(appid, ttl):
    """读 collector 写的 detail:{appid} 缓存（不关心来源，只取已有内容）。"""
    try:
        return db.cache_get(f"{collector.DETAIL_CACHE_PREFIX}{appid}",
                            ttl_seconds=ttl)
    except Exception:                                  # noqa: BLE001
        return None


def _price_history(appid, limit_days=90):
    """本地 daily_metrics 的价格序列（按 day 升序）。

    只保留「有价格」的天：价格全空的行（锁区 / 未发售 / 早期还没采到价格）
    画在阶梯图上会变成断点空洞，直接跳过。免费游戏的 0 是有效值，要留着。
    """
    out = []
    for r in db.daily_metrics_of_app(appid, limit_days=limit_days):
        final = r.get("price_final_cny")
        initial = r.get("price_initial_cny")
        if final is None and initial is None:
            continue
        out.append({
            "day": r.get("day"),
            "price_final_cny": final,
            "price_initial_cny": initial,
            "discount_percent": r.get("discount_percent"),
        })
    return out


def _price_stats(price_history, live, tags_zh, cheapshark=None):
    """价格 KPI 汇总。

    current / initial / discount 优先用实时值；「全网史低」改用 CheapShark 的
    USD 口径（historical_low_usd / historical_low_day / historical_low_source），
    不再用本地 daily_metrics 算「本地史低」——本地采样天数太短，会误标史低。
    price_history 仍保留给详情页的本地价格阶梯图使用。
    """
    live = live or {}
    current = live.get("price_final_cny")
    initial = live.get("price_initial_cny")
    discount = live.get("discount_percent")

    low_usd = None
    low_day = None
    source = "none"
    current_lowest_usd = None
    if isinstance(cheapshark, dict):
        try:
            if cheapshark.get("price_usd") is not None:
                low_usd = round(float(cheapshark["price_usd"]), 2)
                low_day = cheapshark.get("date")
                source = "cheapshark"
        except (TypeError, ValueError):
            low_usd = None
            low_day = None
            source = "none"
        try:
            if cheapshark.get("current_lowest_usd") is not None:
                current_lowest_usd = round(float(cheapshark["current_lowest_usd"]), 2)
        except (TypeError, ValueError):
            current_lowest_usd = None

    return {
        "current_price": current,
        "initial_price": initial,
        "discount_percent": discount,
        # 全网史低（CheapShark，USD）：未收录 / 无数据时 historical_low_source="none"
        "historical_low_usd": low_usd,
        "historical_low_day": low_day,
        "historical_low_source": source,
        "historical_low_currency": "USD",
        # 当前各商店最低价（CheapShark deals[] 最小值，仅作参考）
        "current_lowest_usd": current_lowest_usd,
        "is_free": collector.derive_is_free(current, initial, discount, tags_zh),
        "samples": len(price_history),
    }


def _local_live(appid, now_row, tracked, snap):
    """fast=1 用：只拿本地 SQLite 已有数据拼一份 live 快照，**零上游请求**。

    字段名与 fetch_app_detail_on_demand 的返回结构逐一对齐，
    前端因此只需要一个 renderDetail，不必为「秒开」写第二套渲染逻辑。
    本地没有的一律 None / []，前端显示占位，随后由异步补全覆盖。

    简介 / 头图 / 公告这些本地表里根本没存，从 detail: 缓存的**旧结果**里捞
    （7 天宽松 TTL）：命中就顺手带上，让秒开画面也完整；捞不到也不发任何请求。
    """
    row = now_row or {}
    tags_zh = collector.tags_zh_from_json(row.get("tags_json"))
    out = {
        "appid": int(appid),
        "name": (tracked or {}).get("name"),
        "release_date": row.get("release_date"),
        "tags": [],
        "tags_zh": tags_zh,
        "price_final_cny": row.get("price_final_cny"),
        "price_initial_cny": row.get("price_initial_cny"),
        "discount_percent": row.get("discount_percent"),
        "is_free": collector.derive_is_free(
            row.get("price_final_cny"), row.get("price_initial_cny"),
            row.get("discount_percent"), tags_zh),
        "review_total": row.get("review_total"),
        "review_pct_global": row.get("review_pct_global"),
        "review_pct_filtered": row.get("review_pct_filtered"),
        "review_pct_schinese": row.get("review_pct_schinese"),
        "review_desc_zh": row.get("review_desc_zh"),
        "player_count": row.get("concurrent_in_game"),
        "recommendations_total": None,
        "short_description": None,
        "header_image": None,
        "developers": [],
        "publishers": [],
        "genres": [],
        "news": [],
        "errors": [],
        "from_cache": True,
        "is_local_fast": True,
        "fetched_at": (snap or {}).get("collected_at"),
    }
    out.update(collector.cover_urls(
        appid, header_url=(tracked or {}).get("header_url"),
        cover_url=(tracked or {}).get("cover_url")))

    stale = _cached_detail(appid, LOCAL_FILL_TTL)
    if stale:
        # 只补本地缺失的字段，不覆盖 app_metrics 里更新鲜的数值
        for key in ("name", "release_date", "short_description", "header_image",
                    "recommendations_total", "developers", "publishers", "genres",
                    "news", "errors"):
            if not out.get(key) and stale.get(key):
                out[key] = stale[key]
        if not out["tags_zh"] and stale.get("tags_zh"):
            out["tags_zh"] = stale["tags_zh"]
        if not out["tags"] and stale.get("tags"):
            out["tags"] = stale["tags"]
    return out


@app.get("/api/app/{appid}")
def api_app(appid: int, refresh: int = Query(0), fast: int = Query(0)):
    """单游戏详情。两条路径：

      * fast=1  —— 只用本地库拼快照立即返回（is_local_fast=true），毫秒级；
      * fast=0  —— 走 detail:{appid} 的 10 分钟缓存，未命中则并发无休眠实时拉取。

    前端用法：先 fast=1 渲染，再异步发一次 fast=0 静默补全；
    「刷新实时」按钮发 refresh=1 强制穿透缓存。
    """
    if appid <= 0:
        raise HTTPException(400, "appid 必须是正整数")

    tracked = db.tracked_map().get(appid)
    history = db.daily_metrics_of_app(appid, limit_days=90)
    now_row = _app_now(appid)
    latest_snap = db.latest_snapshot()

    cheapshark = None
    if fast:
        # 秒开路径零上游请求：CheapShark 只读 24h SQLite 缓存，未命中就是 None
        cheapshark = collector.cheapshark_cached(appid)
        live = _local_live(appid, now_row, tracked, latest_snap)
    else:
        title_hint = ((tracked or {}).get("name")
                      or (now_row or {}).get("name"))
        # CheapShark 与实时详情并发：命中 24h 缓存时只是一次 SQLite 读；
        # 未命中才走两跳免 Key 请求（8s 超时、失败降级 None），不拖慢详情主流程。
        with ThreadPoolExecutor(max_workers=1,
                                thread_name_prefix="cheapshark") as pool:
            cheap_fut = pool.submit(collector.fetch_cheapshark_low,
                                    appid, title_hint)
            try:
                live = collector.fetch_app_detail_on_demand(appid, refresh=bool(refresh))
            except Exception as exc:                       # noqa: BLE001
                # 详情接口绝不能因为上游异常 500：降级成「只有本地数据」
                print(f"[详情] appid={appid} 实时拉取异常：{type(exc).__name__}: {exc}",
                      flush=True)
                live = _local_live(appid, now_row, tracked, latest_snap)
                live["errors"] = [f"{type(exc).__name__}: {exc}"]
            try:
                cheapshark = cheap_fut.result(timeout=20)
            except Exception:                              # noqa: BLE001
                cheapshark = None
        live["fetched_at"] = db.now_iso()
        live["is_local_fast"] = False
        # 顺序上最后再补：实时接口没返回的字段用本地值兜底，避免整块空白
        for key in ("price_final_cny", "price_initial_cny", "discount_percent",
                    "review_total", "review_pct_global", "review_pct_filtered",
                    "review_pct_schinese", "review_desc_zh", "release_date"):
            if live.get(key) is None and (now_row or {}).get(key) is not None:
                live[key] = now_row[key]
        if not live.get("tags_zh"):
            live["tags_zh"] = collector.tags_zh_from_json(
                (now_row or {}).get("tags_json"))
        if not live.get("name") and tracked:
            live["name"] = tracked.get("name")

    name = (live or {}).get("name")
    if not name and tracked:
        name = tracked.get("name")
    if not name and history:
        name = history[-1].get("name")
    name = name or f"App {appid}"

    price_history = _price_history(appid)
    price_stats = _price_stats(
        price_history, live,
        (live or {}).get("tags_zh")
        or collector.tags_zh_from_json(
            (now_row or {}).get("tags_json")),
        cheapshark=cheapshark)
    # live.is_free 与 price_stats 必须是同一个结论：前端两处都会读，
    # 分别算的话实时路径（有 is_free）和本地路径（只有价格）会打出两种结果。
    live["is_free"] = price_stats["is_free"]

    return {
        "appid": appid,
        "name": name,
        "tracked": {
            "in_pool": bool(tracked),
            "is_active": bool(tracked and tracked.get("is_active")),
            "added_at": (tracked or {}).get("added_at"),
            "last_seen_at": (tracked or {}).get("last_seen_at"),
            "out_of_chart_days": (tracked or {}).get("out_of_chart_days"),
            "source_tags": (tracked or {}).get("source_tags"),
        },
        "now": {
            "snapshot_id": (latest_snap or {}).get("id"),
            "collected_at": (latest_snap or {}).get("collected_at"),
            "rank_ccu": (now_row or {}).get("rank_ccu"),
            "rank_most_played": (now_row or {}).get("rank_most_played"),
            "rank_top_seller": (now_row or {}).get("rank_top_seller"),
            "rank_new_trending": (now_row or {}).get("rank_new_trending"),
            "last_week_rank": (now_row or {}).get("last_week_rank"),
            "concurrent_in_game": (now_row or {}).get("concurrent_in_game"),
        },
        "live": live,
        "history": history,
        "price_history": price_history,
        "price_stats": price_stats,
        "events": _app_events(appid),
        "links": {
            "steam": f"https://store.steampowered.com/app/{appid}",
            "steamdb": f"https://steamdb.info/app/{appid}/",
            "steamdb_price_url": f"https://steamdb.info/app/{appid}/#pricehistory",
            "steamcharts": f"https://steamcharts.com/app/{appid}",
        },
    }


# ---------------------------------------------------------------- 采集控制

@app.post("/api/collect/trigger")
def api_collect_trigger():
    if not start_collection("manual"):
        return JSONResponse({
            "accepted": False,
            "reason": "已有一轮采集正在进行，请等待完成",
            "started_at": _collect_state["started_at"],
        }, status_code=409)
    return {
        "accepted": True,
        "started_at": _collect_state["started_at"],
        "note": "已开始串行采集（4 个榜单入口 + 详情补全），约 20-60 秒完成",
    }


@app.get("/api/collect/status")
def api_collect_status():
    state = dict(_collect_state)
    snaps = db.recent_snapshots(limit=5)
    state["recent_snapshots"] = snaps
    state["latest_ok"] = db.latest_snapshot()
    state["server_time"] = db.now_iso()
    if state["running"] and state["started_at"]:
        try:
            started = datetime.fromisoformat(state["started_at"])
            state["elapsed_seconds"] = int(
                (db.now_cn() - started).total_seconds())
        except (TypeError, ValueError):
            state["elapsed_seconds"] = None
    else:
        state["elapsed_seconds"] = None
    return state


# ---------------------------------------------------------------- 调度配置

@app.get("/api/schedule")
def api_schedule_get():
    data = scheduler.status(_scheduler)
    data["collect"] = dict(_collect_state)
    return data


@app.post("/api/schedule")
def api_schedule_post(payload: dict):
    cfg, ignored = scheduler.update(payload)
    out = scheduler.status(_scheduler)
    out["ignored"] = ignored
    if ignored:
        out["note"] = f"以下字段无效已忽略：{', '.join(ignored)}"
    return out


# ---------------------------------------------------------------- 静态托管

if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    page = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(page):
        raise HTTPException(503, "static/index.html 不存在")
    # 首页必须每次回源校验：没有 Cache-Control 的 HTML 会被浏览器做启发式缓存，
    # 改完前端后可能几小时内都还看到旧页面。
    return FileResponse(page, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    import uvicorn

    host, port = "127.0.0.1", 8766
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            port = int(argv[i + 1])
        elif a == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
    db.init_db()
    print(f"Steam 热度雷达 · FastAPI → http://{host}:{port}", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="info")