# -*- coding: utf-8 -*-
"""
steam-heat-radar / db.py
========================
SQLite 时序库 `data/steam_radar.db` 的建表与读写封装。

七张业务表 + 两张 AI 预留表：
  * tracked_apps      监控池（appid → 中文名 / 活跃状态 / 连续掉榜天数）
  * snapshots         每轮采集的元信息（时间、触发方式、请求数、耗时、成败）
  * app_metrics       每轮每款游戏的全部观测值（榜位 / CCU / 价格 / 好评率三口径）
  * daily_metrics     按天聚合的日指标（中位数 CCU、峰值、最佳榜位、评价增量）
  * anomaly_events    按天判定的异动事件（飙升 / 空降 / 折扣带动 / 回落）
  * search_cache      按需搜索与按需详情的外部响应短缓存（避免重复打上游）
  * ai_explanations   AI 归因报告缓存（预留，当前不启用）
  * ai_usage          AI token 费用流水（预留，每次调用一行、永不覆盖）

设计要点（与参考项目一致，是本项目的架构红线）：
  * 每次操作新建连接，避免 FastAPI 多线程共享 sqlite3 连接；
  * WAL 模式 + busy_timeout=15000，让「后台采集写」与「前端查询读」互不阻塞；
  * 全部时间用 ISO8601 字符串（UTC+8）存储，字符串排序即时间排序；
  * 改表结构必须走 MIGRATIONS：CREATE TABLE IF NOT EXISTS 不会给旧库补列。
"""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "steam_radar.db")

# 全项目唯一时区来源：东八区。脚本与容器都按它判断「今天」「几小时」。
TZ_CN = timezone(timedelta(hours=8))

# 异动类型（daily.py 是判定方，这里只提供枚举与中文标签的唯一来源）
EVENT_TYPES = ("surging", "debut", "discount_spike", "cooling")
EVENT_LABEL = {
    "surging": "飙升",
    "debut": "空降",
    "discount_spike": "折扣带动",
    "cooling": "回落",
}
EVENT_COLOR = {
    "surging": "#2ee6a8",
    "debut": "#3b9dff",
    "discount_spike": "#ffb020",
    "cooling": "#ff5d73",
}

# 榜单来源码 → 中文名。app_metrics 的 rank_* 列与 tracked_apps.source_tags 都用这套码。
RANK_SOURCES = ("ccu", "most_played", "top_seller", "new_trending")
RANK_LABEL = {
    "ccu": "实时并发榜",
    "most_played": "综合热玩榜",
    "top_seller": "国区畅销榜",
    "new_trending": "热门新品榜",
}


SCHEMA = """
-- 监控池：任何榜单出现过的新 appid 都会进来，历史永不删除
CREATE TABLE IF NOT EXISTS tracked_apps (
    appid             INTEGER PRIMARY KEY,
    name              TEXT,
    added_at          TEXT NOT NULL,
    last_seen_at      TEXT,
    source_tags       TEXT,                      -- 逗号分隔的榜单来源码，如 "ccu,most_played"
    is_active         INTEGER NOT NULL DEFAULT 1,
    out_of_chart_days INTEGER NOT NULL DEFAULT 0,
    header_url        TEXT,                      -- 接口返回的真实横版头图 URL（新图床带哈希）
    cover_url         TEXT                       -- 接口返回的真实竖版封面 URL（新图床带哈希）
);

-- 采集轮次
CREATE TABLE IF NOT EXISTS snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    collected_at   TEXT NOT NULL,
    day            TEXT NOT NULL,                -- 东八区自然日 YYYY-MM-DD
    hour_bucket    INTEGER NOT NULL,             -- 整点 0..23，用于跨天同时段对齐
    trigger_type   TEXT NOT NULL DEFAULT 'manual',
    apps_count     INTEGER NOT NULL DEFAULT 0,
    requests_count INTEGER NOT NULL DEFAULT 0,
    duration_ms    INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'running',  -- running | ok | error
    error_msg      TEXT
);

-- 每轮每游戏的观测值
CREATE TABLE IF NOT EXISTS app_metrics (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id        INTEGER NOT NULL,
    appid              INTEGER NOT NULL,
    concurrent_in_game INTEGER,
    rank_ccu           INTEGER,
    rank_most_played   INTEGER,
    last_week_rank     INTEGER,
    rank_top_seller    INTEGER,
    rank_new_trending  INTEGER,
    price_final_cny    REAL,                     -- 元（已从"分"换算）
    price_initial_cny  REAL,
    discount_percent   INTEGER,
    review_total       INTEGER,
    review_pct_global  INTEGER,                  -- summary_unfiltered
    review_pct_filtered INTEGER,                 -- summary_filtered
    review_pct_schinese INTEGER,                 -- summary_language_specific
    review_desc_zh     TEXT,
    tags_json          TEXT,                     -- [{"tagid":..,"weight":..}]
    release_date       TEXT,                     -- YYYY-MM-DD
    FOREIGN KEY (snapshot_id) REFERENCES snapshots(id) ON DELETE CASCADE
);

-- 日聚合
CREATE TABLE IF NOT EXISTS daily_metrics (
    day                TEXT NOT NULL,
    appid              INTEGER NOT NULL,
    name               TEXT,
    ccu_median         INTEGER,
    ccu_peak           INTEGER,
    best_rank_ccu      INTEGER,
    best_rank_most_played INTEGER,
    last_week_rank     INTEGER,
    review_total       INTEGER,
    review_delta       INTEGER,
    review_pct_global  INTEGER,
    review_pct_schinese INTEGER,
    discount_percent   INTEGER,
    price_final_cny    REAL,
    price_initial_cny  REAL,
    valid_slots        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, appid)
);

-- 异动事件（一天只保留一份结论：重算前先删当天）
CREATE TABLE IF NOT EXISTS anomaly_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    day            TEXT NOT NULL,
    baseline_day   TEXT,
    appid          INTEGER NOT NULL,
    name           TEXT,
    event_type     TEXT NOT NULL,
    score_delta    REAL,                         -- 排名位次差（正=上升）
    ccu_baseline   INTEGER,
    ccu_current    INTEGER,
    growth_rate    REAL,                         -- CCU 涨幅（0.35 = +35%）
    discount_percent INTEGER,
    detail_json    TEXT,
    created_at     TEXT NOT NULL
);

-- 上游响应短缓存（按需搜索 / 按需详情用，避免短时间重复请求）
CREATE TABLE IF NOT EXISTS search_cache (
    cache_key   TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    cached_at   TEXT NOT NULL
);

-- AI 归因（预留，未接入前不会写入）
CREATE TABLE IF NOT EXISTS ai_explanations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    appid       INTEGER NOT NULL,
    name        TEXT,
    day         TEXT NOT NULL,
    body        TEXT,
    created_at  TEXT NOT NULL
);

-- AI 用量流水（每次调用一行，永不覆盖；累计统计从流水求和）
CREATE TABLE IF NOT EXISTS ai_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    appid             INTEGER,
    model             TEXT,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    cached_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_cny          REAL NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL
);

-- Steam 官方中文标签映射（tagid → 中文名）。启动时预热，冷门 tagid 允许缺行。
CREATE TABLE IF NOT EXISTS steam_tags (
    tagid      INTEGER PRIMARY KEY,
    name_zh    TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 免费翻译结果持久缓存：同一段英文公告只翻一次，hash_key = sha256(src_text)
CREATE TABLE IF NOT EXISTS translation_cache (
    hash_key   TEXT PRIMARY KEY,
    src_text   TEXT NOT NULL,
    zh_text    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_snapshots_slot
    ON snapshots(day, hour_bucket, collected_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_day ON snapshots(day);
CREATE UNIQUE INDEX IF NOT EXISTS ux_app_metrics
    ON app_metrics(snapshot_id, appid);
CREATE INDEX IF NOT EXISTS idx_app_metrics_appid ON app_metrics(appid);
CREATE INDEX IF NOT EXISTS idx_daily_metrics_day ON daily_metrics(day);
CREATE INDEX IF NOT EXISTS idx_anomaly_day ON anomaly_events(day, event_type);
CREATE INDEX IF NOT EXISTS idx_anomaly_appid ON anomaly_events(appid);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ai_expl_day ON ai_explanations(appid, day);
"""


# 后加的列一律登记在这里，migrate() 幂等补列。
# 依赖新列的索引必须等补列之后再建，否则旧库首次启动会报 no such column。
MIGRATIONS = {
    "app_metrics": [
        ("review_pct_filtered", "INTEGER"),
        ("tags_json", "TEXT"),
        ("release_date", "TEXT"),
    ],
    "tracked_apps": [
        ("out_of_chart_days", "INTEGER NOT NULL DEFAULT 0"),
        # 新游在旧 cdn.cloudflare 路径上 404，封面改为接口返回的真实图床直链落库。
        ("header_url", "TEXT"),
        ("cover_url", "TEXT"),
    ],
    # 价格阶梯图要画「现价 / 原价」两条，日聚合必须把原价也留下来。
    "daily_metrics": [
        ("price_initial_cny", "REAL"),
    ],
}


def migrate(conn):
    """幂等地给旧库补齐后加的列。"""
    for table, cols in MIGRATIONS.items():
        have = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            continue
        for name, decl in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


@contextmanager
def connect():
    """每次操作独立连接；WAL 让读写并发不互相阻塞。

    不要跨线程共享连接 —— FastAPI 的请求处理是多线程的，采集又跑在后台线程里。
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with connect() as conn:
        conn.executescript(SCHEMA)
        migrate(conn)
    return DB_PATH


# ---------------------------------------------------------------- 时间工具

def now_cn():
    """东八区当前时间（带时区）。"""
    return datetime.now(TZ_CN)


def now_iso():
    return now_cn().isoformat(timespec="seconds")


def today_cn():
    """东八区自然日 YYYY-MM-DD。"""
    return now_cn().strftime("%Y-%m-%d")


def day_of(iso_or_dt):
    """把 ISO 字符串 / datetime 归一成东八区自然日。"""
    if isinstance(iso_or_dt, datetime):
        dt = iso_or_dt
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_CN)
        return dt.astimezone(TZ_CN).strftime("%Y-%m-%d")
    try:
        return day_of(datetime.fromisoformat(str(iso_or_dt)))
    except (TypeError, ValueError):
        return None


def hour_bucket_of(iso_or_dt=None):
    """整点小时 0..23（东八区）。"""
    if iso_or_dt is None:
        return now_cn().hour
    if isinstance(iso_or_dt, datetime):
        dt = iso_or_dt
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_CN)
        return dt.astimezone(TZ_CN).hour
    try:
        return hour_bucket_of(datetime.fromisoformat(str(iso_or_dt)))
    except (TypeError, ValueError):
        return now_cn().hour


# ---------------------------------------------------------------- 采集轮次

def start_snapshot(trigger_type="manual", collected_at=None):
    """开启一轮采集，返回 snapshot_id（status=running）。"""
    collected_at = collected_at or now_iso()
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO snapshots
               (collected_at, day, hour_bucket, trigger_type, status)
               VALUES (?,?,?,?,'running')""",
            (collected_at, day_of(collected_at), hour_bucket_of(collected_at),
             trigger_type),
        )
        return cur.lastrowid


def finish_snapshot(snapshot_id, apps_count=0, requests_count=0,
                    duration_ms=0, status="ok", error_msg=None):
    with connect() as conn:
        conn.execute(
            """UPDATE snapshots
               SET apps_count=?, requests_count=?, duration_ms=?, status=?, error_msg=?
               WHERE id=?""",
            (apps_count, requests_count, duration_ms, status, error_msg, snapshot_id),
        )


def latest_snapshot():
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM snapshots WHERE status='ok' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


def recent_snapshots(limit=20):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM snapshots ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def snapshots_of_day(day):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM snapshots WHERE day=? AND status='ok' ORDER BY id",
            (day,),
        ).fetchall()
        return [dict(r) for r in rows]


def previous_days(day, limit=10):
    """列出 day 之前最近有成功采集的自然日（降序）。"""
    with connect() as conn:
        rows = conn.execute(
            """SELECT DISTINCT day FROM snapshots
               WHERE day < ? AND status='ok' ORDER BY day DESC LIMIT ?""",
            (day, limit),
        ).fetchall()
        return [r["day"] for r in rows]


# ---------------------------------------------------------------- 监控池

def upsert_tracked_app(conn, appid, name, seen_at, source_tags,
                       header_url=None, cover_url=None):
    """新 appid 入池 / 老 appid 刷新最近出现时间与来源标签。

    - 首次出现：is_active=1，out_of_chart_days 归零。
    - 重新上榜：把 is_active 拉回 1、掉榜天数归零（历史数据不删）。
    - header_url / cover_url：接口返回的真实图床直链（新游旧拼法 404）。
      只有本次拿到新值才覆盖，拿不到保留旧值，避免一次抖动清空封面。
    """
    source_tags = ",".join(sorted({t for t in (source_tags or []) if t}))
    row = conn.execute("SELECT appid FROM tracked_apps WHERE appid=?", (appid,)).fetchone()
    if row:
        conn.execute(
            """UPDATE tracked_apps
               SET name=COALESCE(?, name), last_seen_at=?, source_tags=?,
                   is_active=1, out_of_chart_days=0,
                   header_url=COALESCE(?, header_url),
                   cover_url=COALESCE(?, cover_url)
               WHERE appid=?""",
            (name, seen_at, source_tags, header_url, cover_url, appid),
        )
    else:
        conn.execute(
            """INSERT INTO tracked_apps
               (appid, name, added_at, last_seen_at, source_tags, is_active,
                out_of_chart_days, header_url, cover_url)
               VALUES (?,?,?,?,?,1,0,?,?)""",
            (appid, name, seen_at, seen_at, source_tags, header_url, cover_url),
        )


def bump_out_of_chart(conn, seen_appids, max_days=14):
    """本轮没出现的活跃 appid：掉榜天数 +1，满 max_days 标记退池。

    退池只是 is_active=0，历史快照与日聚合全部保留。
    """
    seen = set(seen_appids or [])
    rows = conn.execute(
        "SELECT appid, out_of_chart_days FROM tracked_apps WHERE is_active=1"
    ).fetchall()
    for row in rows:
        appid = row["appid"]
        if appid in seen:
            continue
        days = int(row["out_of_chart_days"] or 0) + 1
        active = 0 if days >= max_days else 1
        conn.execute(
            "UPDATE tracked_apps SET out_of_chart_days=?, is_active=? WHERE appid=?",
            (days, active, appid),
        )


def active_appids():
    with connect() as conn:
        rows = conn.execute(
            "SELECT appid FROM tracked_apps WHERE is_active=1"
        ).fetchall()
        return [r["appid"] for r in rows]


def tracked_map():
    """appid -> tracked_apps 行（详情页判断是否在监控池用）。"""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM tracked_apps").fetchall()
        return {r["appid"]: dict(r) for r in rows}


# ---------------------------------------------------------------- 每轮指标

def insert_app_metrics(conn, snapshot_id, rows):
    """批量写入某轮的每游戏指标。rows 为 dict 列表。"""
    if not rows:
        return 0
    payload = []
    for r in rows:
        payload.append((
            snapshot_id,
            int(r["appid"]),
            r.get("concurrent_in_game"),
            r.get("rank_ccu"),
            r.get("rank_most_played"),
            r.get("last_week_rank"),
            r.get("rank_top_seller"),
            r.get("rank_new_trending"),
            r.get("price_final_cny"),
            r.get("price_initial_cny"),
            r.get("discount_percent"),
            r.get("review_total"),
            r.get("review_pct_global"),
            r.get("review_pct_filtered"),
            r.get("review_pct_schinese"),
            r.get("review_desc_zh"),
            json.dumps(r["tags"], ensure_ascii=False) if r.get("tags") else None,
            r.get("release_date"),
        ))
    conn.executemany(
        """INSERT OR REPLACE INTO app_metrics
           (snapshot_id, appid, concurrent_in_game,
            rank_ccu, rank_most_played, last_week_rank,
            rank_top_seller, rank_new_trending,
            price_final_cny, price_initial_cny, discount_percent,
            review_total, review_pct_global, review_pct_filtered, review_pct_schinese,
            review_desc_zh, tags_json, release_date)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        payload,
    )
    return len(payload)


def metrics_of_snapshot(snapshot_id):
    with connect() as conn:
        rows = conn.execute(
            """SELECT m.*, a.name AS tracked_name
               FROM app_metrics m
               LEFT JOIN tracked_apps a ON a.appid = m.appid
               WHERE m.snapshot_id=?""",
            (snapshot_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def metrics_of_day(day):
    with connect() as conn:
        rows = conn.execute(
            """SELECT m.*, s.collected_at, s.hour_bucket
               FROM app_metrics m
               JOIN snapshots s ON s.id = m.snapshot_id
               WHERE s.day=? AND s.status='ok'
               ORDER BY s.id""",
            (day,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- 日聚合

DAILY_COLUMNS = (
    "day", "appid", "name", "ccu_median", "ccu_peak",
    "best_rank_ccu", "best_rank_most_played", "last_week_rank",
    "review_total", "review_delta", "review_pct_global", "review_pct_schinese",
    "discount_percent", "price_final_cny", "price_initial_cny", "valid_slots",
)


def upsert_daily_metrics(conn, rows):
    if not rows:
        return 0
    payload = [tuple(r.get(c) for c in DAILY_COLUMNS) for r in rows]
    conn.executemany(
        f"""INSERT OR REPLACE INTO daily_metrics
            ({",".join(DAILY_COLUMNS)})
            VALUES ({",".join("?" for _ in DAILY_COLUMNS)})""",
        payload,
    )
    return len(payload)


def daily_metrics_of_day(day):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM daily_metrics WHERE day=? ORDER BY ccu_peak DESC NULLS LAST",
            (day,),
        ).fetchall()
        return [dict(r) for r in rows]


def daily_metrics_of_app(appid, limit_days=90):
    with connect() as conn:
        rows = conn.execute(
            """SELECT * FROM daily_metrics WHERE appid=?
               ORDER BY day DESC LIMIT ?""",
            (appid, limit_days),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]


# ---------------------------------------------------------------- 异动事件

def replace_day_events(conn, day, events):
    """先删当天旧事件再重算 —— 一天只留一份结论（重算幂等）。"""
    conn.execute("DELETE FROM anomaly_events WHERE day=?", (day,))
    if not events:
        return 0
    created_at = now_iso()
    payload = []
    for e in events:
        payload.append((
            day,
            e.get("baseline_day"),
            int(e["appid"]),
            e.get("name"),
            e["event_type"],
            e.get("score_delta"),
            e.get("ccu_baseline"),
            e.get("ccu_current"),
            e.get("growth_rate"),
            e.get("discount_percent"),
            json.dumps(e.get("detail") or {}, ensure_ascii=False),
            created_at,
        ))
    conn.executemany(
        """INSERT INTO anomaly_events
           (day, baseline_day, appid, name, event_type, score_delta,
            ccu_baseline, ccu_current, growth_rate, discount_percent,
            detail_json, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        payload,
    )
    return len(payload)


def events_between(days=7, event_type=None, limit=200):
    """近 N 天事件流。days 以「最近有数据的自然日」为基准向前回溯。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(day) AS d FROM anomaly_events"
        ).fetchone()
        latest = row["d"] if row else None
        if not latest:
            return [], None
        try:
            latest_dt = datetime.strptime(latest, "%Y-%m-%d")
        except ValueError:
            return [], latest
        since = (latest_dt - timedelta(days=max(1, int(days)) - 1)).strftime("%Y-%m-%d")
        sql = ("SELECT * FROM anomaly_events WHERE day >= ?"
               + (" AND event_type=?" if event_type and event_type != "all" else "")
               + " ORDER BY day DESC, growth_rate DESC, id DESC LIMIT ?")
        args = [since]
        if event_type and event_type != "all":
            args.append(event_type)
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows], latest


def events_of_day(day, event_type=None):
    with connect() as conn:
        sql = "SELECT * FROM anomaly_events WHERE day=?"
        args = [day]
        if event_type and event_type != "all":
            sql += " AND event_type=?"
            args.append(event_type)
        sql += " ORDER BY growth_rate DESC, id DESC"
        rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- 搜索缓存

def cache_get(cache_key, ttl_seconds=600):
    """命中且未过期则返回 payload（已解析对象），否则 None。"""
    with connect() as conn:
        row = conn.execute(
            "SELECT payload_json, cached_at FROM search_cache WHERE cache_key=?",
            (cache_key,),
        ).fetchone()
    if not row:
        return None
    try:
        cached_at = datetime.fromisoformat(row["cached_at"])
    except (TypeError, ValueError):
        return None
    if cached_at.tzinfo is None:
        cached_at = cached_at.replace(tzinfo=TZ_CN)
    if (now_cn() - cached_at).total_seconds() > ttl_seconds:
        return None
    try:
        return json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None


def cache_set(cache_key, payload):
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO search_cache (cache_key, payload_json, cached_at)
               VALUES (?,?,?)""",
            (cache_key, json.dumps(payload, ensure_ascii=False), now_iso()),
        )


# ---------------------------------------------------------------- 标签映射

def tag_map_all():
    """读出全部 tagid → 中文名。返回 {int: str}；表空时返回 {}。"""
    with connect() as conn:
        rows = conn.execute("SELECT tagid, name_zh FROM steam_tags").fetchall()
    return {int(r["tagid"]): r["name_zh"] for r in rows if r["name_zh"]}


def tag_map_save(mapping):
    """批量写入 / 更新标签映射。mapping 为 {tagid: name_zh}。"""
    if not mapping:
        return 0
    ts = now_iso()
    payload = [(int(k), str(v), ts) for k, v in mapping.items() if v]
    if not payload:
        return 0
    with connect() as conn:
        conn.executemany(
            """INSERT INTO steam_tags (tagid, name_zh, updated_at) VALUES (?,?,?)
               ON CONFLICT(tagid) DO UPDATE SET
                 name_zh=excluded.name_zh, updated_at=excluded.updated_at""",
            payload,
        )
    return len(payload)


# ---------------------------------------------------------------- 翻译缓存

def translation_get(hash_key):
    with connect() as conn:
        row = conn.execute(
            "SELECT zh_text FROM translation_cache WHERE hash_key=?", (hash_key,)
        ).fetchone()
    return row["zh_text"] if row else None


def translation_set(hash_key, src_text, zh_text):
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO translation_cache
               (hash_key, src_text, zh_text, created_at) VALUES (?,?,?,?)""",
            (hash_key, src_text, zh_text, now_iso()),
        )


# ---------------------------------------------------------------- AI 预留

def ai_explanation(appid, day):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM ai_explanations WHERE appid=? AND day=?", (appid, day)
        ).fetchone()
        return dict(row) if row else None


def save_ai_explanation(appid, name, day, body):
    with connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO ai_explanations
               (appid, name, day, body, created_at) VALUES (?,?,?,?,?)""",
            (appid, name, day, body, now_iso()),
        )


def add_ai_usage(appid, model, prompt_tokens, cached_tokens, completion_tokens,
                 cost_cny):
    """每次调用一行，永不覆盖；累计统计从流水求和。"""
    with connect() as conn:
        conn.execute(
            """INSERT INTO ai_usage
               (appid, model, prompt_tokens, cached_tokens, completion_tokens,
                cost_cny, created_at) VALUES (?,?,?,?,?,?,?)""",
            (appid, model, int(prompt_tokens or 0), int(cached_tokens or 0),
             int(completion_tokens or 0), float(cost_cny or 0), now_iso()),
        )