# -*- coding: utf-8 -*-
"""
steam-heat-radar / collector.py
===============================
Steam 免 Key 公开接口的串行采集与归一化。

四个榜单入口 + 一个批量详情补全 + 按需单游戏详情 + 按名搜索：

  入口 1  ISteamChartsService/GetGamesByConcurrentPlayers   实时并发 Top100
  入口 2  ISteamChartsService/GetMostPlayedGames             综合热玩 Top100
  入口 3  IStoreQueryService/Query                           商业热度头部 (sort=10)
  入口 4  store.steampowered.com/api/featuredcategories       国区畅销 / 特惠 / 新品

  补全    IStoreBrowseService/GetItems                        批量详情（每批 20 个 appid）
  按需    GetItems + D1 在线人数 + D2 appdetails + D5 公告
  搜索    store.steampowered.com/api/storesearch

防风控是硬约束（不要为了"更快"改这些参数或并发展开）：
  * 全局串行，并发严格 1，禁止线程池；
  * 每次 HTTP 请求后随机休眠 SLEEP_MIN~SLEEP_MAX 秒；
  * 超时 15s，常规桌面 Chrome UA；
  * 5xx / 网络异常最多退避重试 1 次，4xx / 3xx 直接记录跳过（不绕过任何反爬）。

不调用已实测失效的接口：`appreviews`（302 → 商店首页）、SteamSpy（403）。
"""

import json
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

import db

BASE_DIR = db.BASE_DIR

# ------------------------------------------------------------------ 防风控参数
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
TIMEOUT = 15
SLEEP_MIN, SLEEP_MAX = 0.5, 1.2
MAX_RETRY = 1                 # 失败后最多再试 1 次
RETRY_BACKOFF = (1.5, 3.0)    # 重试前的退避休眠

# 单批 GetItems 的 appid 数量。实测 20 个一批稳定，别为了减少请求数往上抬。
DETAIL_BATCH = 20

# 连续多少天没出现在任何榜单就退池（is_active=0，历史数据保留）
OUT_OF_CHART_DAYS = 14

# ------------------------------------------------------------------ 接口地址
URL_CCU = "https://api.steampowered.com/ISteamChartsService/GetGamesByConcurrentPlayers/v1/"
URL_MOST_PLAYED = "https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/"
URL_STORE_QUERY = "https://api.steampowered.com/IStoreQueryService/Query/v1/"
URL_FEATURED = "https://store.steampowered.com/api/featuredcategories/"
URL_ITEMS = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
URL_PLAYER_COUNT = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
URL_APPDETAILS = "https://store.steampowered.com/api/appdetails"
URL_NEWS = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
URL_SEARCH = "https://store.steampowered.com/api/storesearch/"
URL_TAGS_POPULAR = "https://store.steampowered.com/tagdata/populartags/schinese"
URL_TAG_LIST = "https://api.steampowered.com/IStoreService/GetTagList/v1/"

# 封面图：老路径直链（无需请求），但新上架 AppID 在旧 CDN 返回 404，
# 必须优先使用 K1 `assets` / D2 `header_image` 返回的真实图床直链（带哈希路径）。
URL_COVER = "https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/library_600x900.jpg"
URL_HEADER = "https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg"
# Steam 新图床前缀：K1 assets 的 asset_url_format 形如
# "steam/apps/4433840/${FILENAME}?t=1797890656"，把 ${FILENAME} 换成具体文件即可。
URL_STORE_ITEM_ASSETS = "https://shared.akamai.steamstatic.com/store_item_assets/"

# 按需详情的并发参数。
# **只对用户手动点开的单游戏详情生效**：榜单 / 批量采集那条路径必须继续走
# polite_get 的全局串行 + 随机休眠，绝不能复用这里的并发逻辑。
DETAIL_WORKERS = 4
DETAIL_TIMEOUT = 10
TAG_MAP_TTL = 24 * 3600       # 标签映射表 24 小时刷新一次

# ------------------------------------------------------------------ 轮级统计
# 全项目唯一的"本轮发了多少个请求"计数器。必须在 run_collection 开头清零，
# 否则长期运行会跨轮累加。
REQUEST_COUNT = 0
_SESSION = None
_SESSION_LOCK = threading.Lock()
# 采集全局串行锁：即使有人从两个入口同时触发，也不会有两轮请求交错
_COLLECT_LOCK = threading.Lock()


class UpstreamError(Exception):
    """上游返回了不可用结果（4xx / 3xx / 非 JSON）。已被记录的跳过，不再重试。"""


def _session():
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = requests.Session()
        return _SESSION


def polite_get(url, params=None, retry=MAX_RETRY):
    """串行 GET：限速 + 有限重试。

    返回 (data, error)：
      * 成功 → (解析后的 JSON, None)
      * 4xx / 3xx / 非 JSON → (None, 原因字符串)，不重试
      * 5xx / 超时 / 网络异常 → 重试至多 retry 次，仍失败返回 (None, 原因)
    """
    global REQUEST_COUNT
    attempt = 0
    while attempt <= retry:
        attempt += 1
        REQUEST_COUNT += 1
        try:
            resp = _session().get(url, params=params, headers=HEADERS,
                                  timeout=TIMEOUT, allow_redirects=True)
        except requests.exceptions.Timeout:
            err = f"超时（>{TIMEOUT}s）"
        except requests.exceptions.SSLError as exc:
            err = f"SSL 异常: {str(exc)[:120]}"
        except requests.exceptions.ConnectionError as exc:
            err = f"连接异常: {str(exc)[:120]}"
        except requests.exceptions.RequestException as exc:
            err = f"请求异常 {type(exc).__name__}: {str(exc)[:120]}"
        else:
            status = resp.status_code
            if resp.history:
                # 3xx 落地：按约束直接跳过，不追
                err = f"HTTP {status}（发生 {len(resp.history)} 次重定向到 {resp.url}）"
            elif status >= 500:
                err = f"HTTP {status}"
            elif status >= 400:
                err = f"HTTP {status}"
            else:
                try:
                    data = resp.json()
                except ValueError:
                    err = f"响应不是合法 JSON（Content-Type: {resp.headers.get('Content-Type', '未提供')}）"
                else:
                    _sleep_between()
                    return data, None
            # 5xx / 网络异常才值得重试；4xx / 3xx 直接放弃
            if status < 500 and status > 0:
                _sleep_between()
                return None, err
        if attempt > retry:
            _sleep_between()
            return None, err
        time.sleep(random.uniform(*RETRY_BACKOFF))
    return None, "未知失败"


def _sleep_between():
    """每次请求之后都随机休眠，重试路径同样受限速约束。"""
    time.sleep(random.uniform(SLEEP_MIN, SLEEP_MAX))


def fast_get(url, params=None, timeout=DETAIL_TIMEOUT):
    """按需详情专用：**不休眠、短超时**，供 ThreadPoolExecutor 并发调用。

    与 polite_get 的分工必须分清：
      * polite_get  —— 榜单 / 批量采集，全局串行 + 0.5~1.2s 休眠 + 15s 超时；
      * fast_get    —— 用户手动点开的单游戏详情，4 个接口并发、10s 超时。

    这里不做重试也不休眠：用户正盯着页面等，多等一轮退避只会更慢；
    失败就把原因带回 out["errors"]，由前端提示，绝不阻塞。

    每线程独立 Session：共享 Session 的 cookie jar / 连接池在并发下有竞争，
    而这里只需要一次性 GET，独立会话更安全也够快。
    """
    global REQUEST_COUNT
    REQUEST_COUNT += 1
    try:
        resp = requests.get(url, params=params, headers=HEADERS,
                            timeout=timeout, allow_redirects=True)
    except requests.exceptions.Timeout:
        return None, f"超时（>{timeout}s）"
    except requests.exceptions.SSLError as exc:
        return None, f"SSL 异常: {str(exc)[:120]}"
    except requests.exceptions.ConnectionError as exc:
        return None, f"连接异常: {str(exc)[:120]}"
    except requests.exceptions.RequestException as exc:
        return None, f"请求异常 {type(exc).__name__}: {str(exc)[:120]}"
    if resp.history:
        return None, f"HTTP {resp.status_code}（发生 {len(resp.history)} 次重定向）"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    try:
        return resp.json(), None
    except ValueError:
        return None, f"响应不是合法 JSON（Content-Type: {resp.headers.get('Content-Type', '未提供')}）"


# ------------------------------------------------------------------ 小工具

def _to_int(value):
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value):
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _cents_to_cny(cents):
    """Steam 价格单位是「分」，落库统一换算成「元」。"""
    val = _to_int(cents)
    return None if val is None else round(val / 100.0, 2)


def _ts_to_day(ts):
    """Unix 时间戳 → 东八区自然日 YYYY-MM-DD。"""
    val = _to_int(ts)
    if not val:
        return None
    try:
        return datetime.fromtimestamp(val, db.TZ_CN).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return None


def _pick_reviews(item):
    """从 GetItems 条目里取三套好评率口径。

    summary_filtered     按界面语言/地区过滤后的口径
    summary_unfiltered   全球口径
    summary_language_specific  仅当前界面语言（简中）口径
    """
    reviews = item.get("reviews") or {}
    filtered = reviews.get("summary_filtered") or {}
    unfiltered = reviews.get("summary_unfiltered") or {}
    language = reviews.get("summary_language_specific") or {}
    return {
        "review_pct_filtered": _to_int(filtered.get("percent_positive")),
        "review_pct_global": _to_int(unfiltered.get("percent_positive")),
        "review_pct_schinese": _to_int(language.get("percent_positive")),
        # 评价总数优先取过滤口径（区间最贴近国区实际），回退全球
        "review_total": _to_int(filtered.get("review_count"))
                        or _to_int(unfiltered.get("review_count")),
        "review_desc_zh": filtered.get("review_score_label")
                          or language.get("review_score_label")
                          or unfiltered.get("review_score_label"),
    }


def _pick_price(item):
    """取国区价格 / 折扣。免费游戏没有 best_purchase_option。

    `is_free` 的判定依据（实测 K1 行为）：
      * 免费游戏（如 Dota 2 / CS2）返回 ``is_free: true`` 且**没有** best_purchase_option；
      * 付费游戏（如 Rust）不返回 is_free，价格挂在 best_purchase_option 上。
    另外兜底：final 为 0 且无折扣也算免费；final 为 None（锁区 / 未发售）**不算**免费。
    """
    bpo = item.get("best_purchase_option") or {}
    final = _cents_to_cny(bpo.get("final_price_in_cents"))
    initial = _cents_to_cny(bpo.get("original_price_in_cents"))
    discount = _to_int(bpo.get("discount_pct")) or (0 if bpo else None)
    return {
        "price_final_cny": final,
        "price_initial_cny": initial,
        "discount_percent": discount,
        "is_free": bool(item.get("is_free")) or (final == 0 and not discount),
    }


def derive_is_free(final, initial, discount, tags_zh=None):
    """统一口径的「免费游戏」判定（供 server 端复用，避免两处各写一套）。

    * 有正价（final > 0）→ 一定不是免费；
    * final == 0 且无折扣 → 免费（Steam 对免费品常给 0 而非 null）；
    * final 为 None 时看标签：中文标签含「免费开玩」才算免费，
      否则是锁区 / 未发售，前端应显示「—」而不是「免费」。
    """
    if final is not None and final > 0:
        return False
    if final == 0 and not discount:
        return True
    return bool(tags_zh) and "免费开玩" in tags_zh


def _pick_tags(item):
    tags = item.get("tags") or []
    out = []
    for t in tags:
        if isinstance(t, dict) and t.get("tagid") is not None:
            out.append({"tagid": _to_int(t.get("tagid")),
                        "weight": _to_int(t.get("weight"))})
    return out


# ------------------------------------------------------------------ 中文标签

# 常驻内存的 tagid → 中文名。由 load_or_sync_tag_map() 填充，之后所有请求直接读内存。
_TAG_MAP = {}
_TAG_MAP_LOCK = threading.Lock()
_TAG_MAP_AT = 0.0                 # 上次成功加载的时间戳，用于 TTL 判断

# 官方接口不可用时的兜底字典（Steam 最常见的官方中文标签）。
_FALLBACK_TAG_MAP = {
    9: "策略", 19: "动作", 21: "冒险", 122: "角色扮演", 387: "多人在线",
    492: "独立", 493: "抢先体验", 597: "休闲", 599: "模拟", 699: "竞速",
    701: "体育", 113: "免费开玩", 1664: "解谜", 1708: "恐怖", 1742: "平台游戏",
    1774: "射击", 21978: "VR", 3859: "多人", 4182: "单人", 4305: "电竞",
    4166: "益智", 7178: "合作", 1681: "像素图形", 1695: "开放世界", 4231: "动作冒险",
}


def _parse_tag_payload(data):
    """把两种官方标签响应统一成 {tagid: name}。

    populartags  → [{"tagid":492,"name":"独立"}, ...]
    GetTagList   → {"response":{"tags":[{"tagid":9,"name":"策略"}, ...]}}
    """
    if not data:
        return {}
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = (data.get("response") or {}).get("tags") or []
    else:
        return {}
    out = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        tid = _to_int(it.get("tagid"))
        name = (it.get("name") or "").strip()
        if tid and name:
            out[tid] = name
    return out


def load_or_sync_tag_map(force=False):
    """加载 tagid → 中文名映射到内存：SQLite → 官方接口 → 内置兜底。

    调用时机只有两处：服务启动时预热一次、resolve_tag_names 首次发现内存为空时。
    **不参与采集轮次**，所以不会打乱 polite_get 的串行节奏。
    """
    global _TAG_MAP, _TAG_MAP_AT
    now = time.time()
    with _TAG_MAP_LOCK:
        if _TAG_MAP and not force and (now - _TAG_MAP_AT) < TAG_MAP_TTL:
            return _TAG_MAP

        mapping = db.tag_map_all() or {}
        stale = not mapping or force or (now - _TAG_MAP_AT) >= TAG_MAP_TTL

        # 表里还没数据（或显式强制刷新）才去上游拉一次。
        if stale:
            fetched = {}
            for label, url, params in (
                ("populartags", URL_TAGS_POPULAR, None),
                ("GetTagList", URL_TAG_LIST, {"language": "schinese"}),
            ):
                data, err = polite_get(url, params=params, retry=0)
                if data is None:
                    print(f"  [标签] {label} 失败：{err}")
                    continue
                fetched = _parse_tag_payload(data)
                if fetched:
                    print(f"  [标签] {label} 拉到 {len(fetched)} 个中文标签")
                    break
            if fetched:
                db.tag_map_save(fetched)     # 官方结果优先落库
                merged = dict(mapping)
                merged.update(fetched)       # 键是 int，不能用 dict(**kwargs)
                mapping = merged

        # 官方没覆盖到的（或整体拉取失败）用内置字典补齐，不覆盖已有值。
        for tid, name in _FALLBACK_TAG_MAP.items():
            mapping.setdefault(tid, name)

        _TAG_MAP = mapping
        _TAG_MAP_AT = now
        return _TAG_MAP


def tag_map():
    """取当前映射（内存为空时自动加载）。"""
    if not _TAG_MAP:
        return load_or_sync_tag_map()
    return _TAG_MAP


def resolve_tag_names(tag_ids, limit=None):
    """tagid 列表 → 中文标签名列表。无映射的冷门 tagid 直接跳过。

    入参既可以是 [1664, 3859]，也可以是 [{"tagid":1664,"weight":9}, ...]。
    """
    mapping = tag_map()
    out = []
    for t in (tag_ids or []):
        tid = _to_int(t.get("tagid")) if isinstance(t, dict) else _to_int(t)
        if not tid:
            continue
        name = mapping.get(tid)
        if name and name not in out:
            out.append(name)
        if limit and len(out) >= limit:
            break
    return out


def tags_zh_from_json(tags_json, limit=5):
    """app_metrics.tags_json → 前 N 个中文标签。解析失败返回 []。"""
    if not tags_json:
        return []
    try:
        parsed = json.loads(tags_json) if isinstance(tags_json, str) else tags_json
    except (TypeError, ValueError):
        return []
    return resolve_tag_names(parsed, limit=limit)


def cover_urls(appid, header_url=None, cover_url=None):
    """封面图直链（不请求接口）。

    优先使用接口返回的真实图床直链（新上架 AppID 在旧 cdn.cloudflare 拼法上
    返回 404）；仅当接口未返回时才回退到旧拼法。前端 onerror 仍会 cover→header
    回退，再失败就整块隐藏（不留破图）。
    """
    appid = int(appid)
    return {
        "cover_url": cover_url or URL_COVER.format(appid=appid),
        "header_url": header_url or URL_HEADER.format(appid=appid),
    }


def _pick_asset_urls(item):
    """从 K1 `assets` 里取真实图床直链：横版 header（优先 2x）+ 竖版 library_capsule。

    asset_url_format 是相对模板（不含域名），形如 "steam/apps/{appid}/${FILENAME}?t=..."。
    字段缺失或格式异常一律返回 None，由 cover_urls() 回退旧拼法，绝不让调用方报错。
    """
    appid = _to_int(item.get("appid"))
    assets = item.get("assets")
    if not isinstance(assets, dict) or not assets:
        return {"header_url": None, "cover_url": None}
    fmt = assets.get("asset_url_format") or ""
    if isinstance(fmt, str) and fmt:
        fmt = fmt.lstrip("/")
    def build(key):
        name = assets.get(key)
        if not isinstance(name, str) or not name.strip():
            return None
        name = name.strip()
        if name.startswith("http://") or name.startswith("https://"):
            return name
        if fmt and "${FILENAME}" in fmt:
            return URL_STORE_ITEM_ASSETS + fmt.replace("${FILENAME}", name)
        if appid:
            return f"{URL_STORE_ITEM_ASSETS}steam/apps/{appid}/{name}"
        return None
    return {
        "header_url": build("header_2x") or build("header") or build("main_capsule"),
        "cover_url": build("library_capsule_2x") or build("library_capsule"),
    }


def _strip_html(text, limit=400):
    """极简去标签 + 压缩空白。D2 的 short_description 偶尔带 <br> 之类。"""
    if not text:
        return None
    import re
    cleaned = re.sub(r"<[^>]+>", " ", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return (cleaned[:limit] or None) if cleaned else None


def _items_input_json(appids):
    """GetItems 的 input_json。**必须用 GET**：POST 会返回 405。"""
    return {
        "ids": [{"appid": int(a)} for a in appids],
        "context": {"language": "schinese", "country_code": "CN"},
        "data_request": {
            "include_basic_info": True,
            "include_reviews": True,
            "include_tag_count": 10,
            "include_release": True,
            # 新上架 AppID 旧 CDN 拼法 404，必须拿 assets 里的真实图床直链
            "include_assets": True,
        },
    }


def _query_input_json(count=40, sort=10):
    """IStoreQueryService 的 input_json。

    sort=10 商业热度头部（本项用它）；sort=11 当前在线热门；
    **不要用 sort=1** —— 实测返回的 name 全是空字符串。
    """
    return {
        "context": {"language": "schinese", "country_code": "CN"},
        "data_request": {"include_basic_info": True, "include_reviews": True},
        "query": {
            "count": count,
            "sort": sort,
            "filters": {"type_filters": {"include_games": True}},
        },
    }


# ------------------------------------------------------------------ 四个榜单入口

def collect_ccu_top():
    """入口 1：实时并发 Top 100。返回 {appid: {...}}，失败返回空 dict。"""
    data, err = polite_get(URL_CCU)
    if data is None:
        print(f"  [入口1] 失败：{err}")
        return {}
    ranks = (data.get("response") or {}).get("ranks") or []
    out = {}
    for row in ranks:
        appid = _to_int(row.get("appid"))
        if not appid:
            continue
        out[appid] = {
            "rank_ccu": _to_int(row.get("rank")),
            "concurrent_in_game": _to_int(row.get("concurrent_in_game")),
        }
    print(f"  [入口1] 实时并发榜 {len(out)} 款")
    return out


def collect_most_played():
    """入口 2：综合热玩 Top 100（含上周位次，是唯一官方周基线）。"""
    data, err = polite_get(URL_MOST_PLAYED)
    if data is None:
        print(f"  [入口2] 失败：{err}")
        return {}
    ranks = (data.get("response") or {}).get("ranks") or []
    out = {}
    for row in ranks:
        appid = _to_int(row.get("appid"))
        if not appid:
            continue
        out[appid] = {
            "rank_most_played": _to_int(row.get("rank")),
            "last_week_rank": _to_int(row.get("last_week_rank")),
        }
    print(f"  [入口2] 综合热玩榜 {len(out)} 款")
    return out


def collect_store_query(count=40, sort=10):
    """入口 3：IStoreQueryService 商业热度头部 / 热门新品。

    一次请求同时拿到「中文名 + 价格 + 折扣 + 好评率」，无需再补详情。

    **不写 rank_new_trending**：本接口没有官方 rank 字段，数组顺序只是热度序；
    而 rank_new_trending 的语义是「新品榜位」，由入口 4 的 new_releases 提供。
    两个来源写同一列会让 1..40 与 1..30 两套序号混在一起、出现重复名次。
    """
    payload = json.dumps(_query_input_json(count=count, sort=sort),
                         ensure_ascii=False, separators=(",", ":"))
    data, err = polite_get(URL_STORE_QUERY, params={"input_json": payload})
    if data is None:
        print(f"  [入口3] 失败：{err}")
        return {}
    items = (data.get("response") or {}).get("store_items") or []
    out = {}
    for item in items:
        appid = _to_int(item.get("appid"))
        if not appid:
            continue
        row = {
            "name": item.get("name"),
            "release_date": _ts_to_day((item.get("release") or {}).get("steam_release_date")),
            "tags": _pick_tags(item),
        }
        row.update(_pick_price(item))
        row.update(_pick_reviews(item))
        out[appid] = row
    print(f"  [入口3] 商业热度头部 sort={sort} {len(out)} 款（只入池，不占榜位）")
    return out


def collect_featured_categories():
    """入口 4：国区畅销 / 特惠 / 新品。无 rank 字段，以数组顺序当榜位。"""
    data, err = polite_get(URL_FEATURED, params={"cc": "cn", "l": "schinese"})
    if data is None:
        print(f"  [入口4] 失败：{err}")
        return {}
    out = {}

    def merge(items, rank_key):
        for idx, item in enumerate(items or [], start=1):
            appid = _to_int(item.get("id"))
            if not appid:
                continue
            row = out.setdefault(appid, {})
            row.setdefault("name", item.get("name"))
            # 同一款可能同时出现在畅销与特惠，保留更靠前的榜位
            if rank_key and (row.get(rank_key) is None or idx < row[rank_key]):
                row[rank_key] = idx
            if row.get("price_final_cny") is None:
                row["price_final_cny"] = _cents_to_cny(item.get("final_price"))
                row["price_initial_cny"] = _cents_to_cny(item.get("original_price"))
                row["discount_percent"] = _to_int(item.get("discount_percent"))

    # 畅销榜是"榜位"语义；特惠 / 新品只用于发现新 appid，不给榜位
    merge((data.get("top_sellers") or {}).get("items"), "rank_top_seller")
    merge((data.get("specials") or {}).get("items"), None)
    merge((data.get("new_releases") or {}).get("items"), "rank_new_trending")
    print(f"  [入口4] 畅销/特惠/新品 {len(out)} 款")
    return out


# ------------------------------------------------------------------ 批量详情

def fetch_items_batch(appids):
    """批量详情（GET，每批 DETAIL_BATCH 个）。返回 {appid: {...}}。

    这是拿「中文名 / 国区价格折扣 / 发售日 / 标签 / 三套好评率」的核心接口。
    key 非必需（带不带响应体一致），因此全程不传 key。
    """
    out = {}
    appids = [int(a) for a in appids]
    for start in range(0, len(appids), DETAIL_BATCH):
        chunk = appids[start:start + DETAIL_BATCH]
        payload = json.dumps(_items_input_json(chunk), ensure_ascii=False,
                             separators=(",", ":"))
        data, err = polite_get(URL_ITEMS, params={"input_json": payload})
        if data is None:
            print(f"  [批量详情] 第 {start // DETAIL_BATCH + 1} 批失败：{err}")
            continue
        for item in (data.get("response") or {}).get("store_items") or []:
            if not item.get("success"):
                continue
            appid = _to_int(item.get("appid"))
            if not appid:
                continue
            row = {
                "name": item.get("name"),
                "release_date": _ts_to_day((item.get("release") or {}).get("steam_release_date")),
                "tags": _pick_tags(item),
            }
            row.update(_pick_asset_urls(item))
            row.update(_pick_price(item))
            row.update(_pick_reviews(item))
            out[appid] = row
    return out


# ------------------------------------------------------------------ 主流程

def run_collection(trigger_type="manual"):
    """跑一轮完整采集：4 入口 → 入池/退池 → 批量详情 → 落库 → 日聚合 + 异动判定。"""
    global REQUEST_COUNT
    if not _COLLECT_LOCK.acquire(blocking=False):
        print("[跳过] 已有一轮采集在进行")
        return None
    try:
        REQUEST_COUNT = 0
        started = time.perf_counter()
        collected_at = db.now_iso()
        print(f"[采集] 开始 {collected_at} 触发方式={trigger_type}")

        snapshot_id = db.start_snapshot(trigger_type, collected_at)
        try:
            # 1) 四个入口
            sources = {
                "ccu": collect_ccu_top(),
                "most_played": collect_most_played(),
                "top_seller_new": collect_featured_categories(),
                "commercial": collect_store_query(count=40, sort=10),
            }

            # 2) 合并成 appid -> 指标，并记录每个 appid 出现在哪些榜
            merged = {}
            tags_of = {}
            for source, rows in sources.items():
                for appid, payload in rows.items():
                    bucket = merged.setdefault(appid, {})
                    for key, val in payload.items():
                        if key in ("name", "tags", "release_date"):
                            if val and not bucket.get(key):
                                bucket[key] = val
                        elif val is not None:
                            # 同一 appid 可能被多个入口覆盖同一列（如两份价格），
                            # 只有当前为空时才写入，避免后到的粗糙值覆盖详情值
                            if bucket.get(key) is None:
                                bucket[key] = val
                    code = {"top_seller_new": None}.get(source, source)
                    if source == "top_seller_new":
                        if payload.get("rank_top_seller") is not None:
                            tags_of.setdefault(appid, set()).add("top_seller")
                        if payload.get("rank_new_trending") is not None:
                            tags_of.setdefault(appid, set()).add("new_trending")
                    elif code:
                        tags_of.setdefault(appid, set()).add(code)

            if not merged:
                raise RuntimeError("四个入口全部失败，未获得任何 appid")

            # 3) 批量详情补全活跃池（含本轮新上榜与历史在池的）
            pool = set(db.active_appids()) | set(merged)
            print(f"  [批量详情] 活跃池 {len(pool)} 款，分 "
                  f"{(len(pool) + DETAIL_BATCH - 1) // DETAIL_BATCH} 批")
            details = fetch_items_batch(sorted(pool))
            for appid, det in details.items():
                bucket = merged.setdefault(appid, {})
                for key, val in det.items():
                    if key == "name":
                        if val:
                            bucket["name"] = val      # 中文名以详情为准
                    elif val is not None:
                        bucket[key] = val             # 详情值权威，覆盖榜单值

            # 4) 落库：入池 / 退池 / 每轮指标
            with db.connect() as conn:
                for appid, row in merged.items():
                    db.upsert_tracked_app(conn, appid, row.get("name"),
                                          collected_at, tags_of.get(appid),
                                          header_url=row.get("header_url"),
                                          cover_url=row.get("cover_url"))
                db.bump_out_of_chart(conn, merged.keys(), OUT_OF_CHART_DAYS)
                metric_rows = []
                for appid, row in merged.items():
                    item = dict(row)
                    item["appid"] = appid
                    metric_rows.append(item)
                written = db.insert_app_metrics(conn, snapshot_id, metric_rows)

            duration_ms = int((time.perf_counter() - started) * 1000)
            db.finish_snapshot(snapshot_id, apps_count=written,
                               requests_count=REQUEST_COUNT,
                               duration_ms=duration_ms, status="ok")
            print(f"[采集] 完成 写入 {written} 款 · 请求 {REQUEST_COUNT} 次 · "
                  f"{duration_ms} ms")

            # 5) 日聚合 + 异动判定（延迟 import 避免循环依赖）
            import daily
            summary = daily.aggregate_and_detect(db.today_cn())
            print(f"[聚合] {summary['day']} 日指标 {summary['apps']} 款 · "
                  f"异动 {summary['events']} 条")
            return {
                "snapshot_id": snapshot_id,
                "apps_count": written,
                "requests_count": REQUEST_COUNT,
                "duration_ms": duration_ms,
                "day_summary": summary,
            }
        except Exception as exc:                      # noqa: BLE001
            duration_ms = int((time.perf_counter() - started) * 1000)
            db.finish_snapshot(snapshot_id, requests_count=REQUEST_COUNT,
                               duration_ms=duration_ms, status="error",
                               error_msg=str(exc)[:500])
            print(f"[采集] 失败：{type(exc).__name__}: {exc}")
            raise
    finally:
        _COLLECT_LOCK.release()


# ------------------------------------------------------------------ 按需详情

DETAIL_CACHE_TTL = 600        # 按需详情缓存 10 分钟（任务要求）
DETAIL_CACHE_PREFIX = "detail:"


def _detail_k1(appid):
    """K1：GetItems —— 中文名 / 价格折扣 / 标签 / 三套好评率 / 真实图床直链。"""
    payload = json.dumps(_items_input_json([appid]), ensure_ascii=False,
                         separators=(",", ":"))
    data, err = fast_get(URL_ITEMS, params={"input_json": payload})
    if data is None:
        return {}, [f"GetItems: {err}"]
    items = (data.get("response") or {}).get("store_items") or []
    item = items[0] if items else None
    if not item:
        return {}, ["GetItems: store_items 为空"]
    row = {
        "name": item.get("name"),
        "release_date": _ts_to_day(
            (item.get("release") or {}).get("steam_release_date")),
        "tags": _pick_tags(item),
    }
    row.update(_pick_asset_urls(item))
    row.update(_pick_price(item))
    row.update(_pick_reviews(item))
    return row, []


def _detail_d1(appid):
    """D1：实时在线人数。"""
    data, err = fast_get(URL_PLAYER_COUNT, params={"appid": appid})
    if data is None:
        return {}, [f"GetNumberOfCurrentPlayers: {err}"]
    return {"player_count": _to_int(
        (data.get("response") or {}).get("player_count"))}, []


def _detail_d2(appid):
    """D2：appdetails —— 评价总数 / 简介 / 头图 / 名称兜底。"""
    data, err = fast_get(URL_APPDETAILS,
                         params={"appids": appid, "cc": "cn", "l": "schinese"})
    if data is None:
        return {}, [f"appdetails: {err}"]
    node = data.get(str(appid)) or {}
    if not node.get("success"):
        return {}, ["appdetails: success=false"]
    info = node.get("data") or {}
    return {
        "recommendations_total": _to_int(
            (info.get("recommendations") or {}).get("total")),
        "short_description": _strip_html(info.get("short_description")),
        "header_image": info.get("header_image"),
        # D2 返回的是新图床真实直链（带哈希路径）；作为 K1 assets 缺失时的回退
        "header_image_real": info.get("header_image"),
        "developers": (info.get("developers") or [])[:3],
        "publishers": (info.get("publishers") or [])[:3],
        "genres": [g.get("description") for g in (info.get("genres") or [])
                   if isinstance(g, dict) and g.get("description")],
        "name_fallback": info.get("name"),
    }, []


def _detail_d5(appid):
    """D5：最新 5 条公告（只取原文，翻译在外层统一做）。"""
    data, err = fast_get(URL_NEWS,
                         params={"appid": appid, "count": 5, "maxlength": 300})
    if data is None:
        return {}, [f"GetNewsForApp: {err}"]
    items = (data.get("appnews") or {}).get("newsitems") or []
    news = []
    for it in items[:5]:
        news.append({
            "title": it.get("title"),
            "url": it.get("url"),
            "date": _ts_to_day(it.get("date")),
            "ts": _to_int(it.get("date")),
            "feed": it.get("feedlabel"),
            "contents": (it.get("contents") or "")[:300],
        })
    return {"news": news}, []


def fetch_app_detail_on_demand(appid, refresh=False):
    """按需拉单个游戏的全量实时状态（供 /api/app 使用）。

    **与采集路径的关键区别**：这里 4 个接口并发、10 秒超时、不休眠。
    用户点开详情时盯着页面等，串行 4 次 × 0.5~1.2s 休眠就是 3~5 秒白等。

    流程：
      1. 命中 detail:{appid} 缓存（10 分钟）直接返回，除非 refresh=True；
      2. 否则 ThreadPoolExecutor(4) 并发打 K1 / D1 / D2 / D5；
      3. 合并 → 补封面直链 → 中文标签 → 公告翻译；
      4. 有实质数据才写缓存（上游全挂时不缓存，避免把故障固化 10 分钟）。
    """
    appid = int(appid)
    cache_key = f"{DETAIL_CACHE_PREFIX}{appid}"

    if not refresh:
        cached = db.cache_get(cache_key, ttl_seconds=DETAIL_CACHE_TTL)
        if cached is not None:
            cached["from_cache"] = True
            return cached

    out = {
        "appid": appid,
        "name": None,
        "release_date": None,
        "tags": [],
        "price_final_cny": None,
        "price_initial_cny": None,
        "discount_percent": None,
        "review_total": None,
        "review_pct_global": None,
        "review_pct_filtered": None,
        "review_pct_schinese": None,
        "review_desc_zh": None,
        "player_count": None,
        "recommendations_total": None,
        "short_description": None,
        "header_image": None,
        "developers": [],
        "publishers": [],
        "genres": [],
        "news": [],
        "errors": [],
        "from_cache": False,
    }

    # 并发 4 路：任何一个失败只记 errors，不影响其他三路的结果。
    results = {}
    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS,
                            thread_name_prefix="app-detail") as pool:
        futures = {
            "k1": pool.submit(_detail_k1, appid),
            "d1": pool.submit(_detail_d1, appid),
            "d2": pool.submit(_detail_d2, appid),
            "d5": pool.submit(_detail_d5, appid),
        }
        for key, fut in futures.items():
            try:
                results[key] = fut.result(timeout=DETAIL_TIMEOUT + 5)
            except Exception as exc:                   # noqa: BLE001
                results[key] = ({}, [f"{key}: {type(exc).__name__}: {exc}"])

    merged = {}
    for key in ("k1", "d1", "d2", "d5"):
        part, errs = results.get(key, ({}, []))
        merged.update(part)
        out["errors"].extend(errs)

    # D2 的 name 只在 K1 拿不到时兜底（K1 是 schinese，优先）
    name_fallback = merged.pop("name_fallback", None)
    header_image_real = merged.pop("header_image_real", None)
    out.update(merged)
    if not out.get("name"):
        out["name"] = name_fallback

    # 封面直链：优先用 K1 assets / D2 header_image 的真实图床直链（新游旧拼法 404），
    # 接口都没返回时才回退旧拼法。
    real_header = out.get("header_url") or header_image_real
    real_cover = out.get("cover_url")
    out.update(cover_urls(appid, header_url=real_header, cover_url=real_cover))
    if real_header:
        out["header_image"] = out.get("header_image") or real_header

    # tagid → 中文名
    out["tags_zh"] = resolve_tag_names(out.get("tags") or [])

    # 公告翻译：英文才翻，失败降级原文，绝不影响接口
    try:
        import translator
        translator.translate_news(out["news"])
    except Exception as exc:                           # noqa: BLE001
        out["errors"].append(f"translate: {type(exc).__name__}: {exc}")
        for it in out["news"]:
            it.setdefault("title_zh", it.get("title"))
            it.setdefault("contents_zh", it.get("contents"))
            it.setdefault("is_translated", False)

    # 有实质数据才缓存；上游全挂时不写，免得把一次故障固化 10 分钟
    if out.get("name") or out.get("player_count") is not None:
        db.cache_set(cache_key, out)
    return out


# ------------------------------------------------------------------ CheapShark 全网史低

# CheapShark 免 Key 公开接口（两跳：steamAppID/title → gameID → 史低+deals）。
# 实测它拒绝通用浏览器 UA（400 "Missing or generic User-Agent header"），
# 必须带可识别的描述性 UA，所以这里独立于采集用的 HEADERS。
CHEAPSHARK_GAMES_URL = "https://www.cheapshark.com/api/1.0/games"
CHEAPSHARK_TIMEOUT = 8
CHEAPSHARK_CACHE_TTL = 24 * 3600
CHEAPSHARK_CACHE_PREFIX = "cheapshark:"
CHEAPSHARK_UA = ("SteamHeatRadar/1.0 (+https://github.com/hcy9546843522/"
                 "steam-heat-radar)")


def _cheapshark_get(params):
    """CheapShark 单次 GET：8s 超时、不重试、不抛异常，失败返回 None。

    对不存在的 steamAppID，CheapShark 返回 HTTP 404 + 空数组 `[]`：
    这是「未收录」而非网络故障，解析成 [] 交给上层走无匹配分支。
    """
    global REQUEST_COUNT
    REQUEST_COUNT += 1
    try:
        resp = requests.get(
            CHEAPSHARK_GAMES_URL, params=params,
            headers={"User-Agent": CHEAPSHARK_UA, "Accept": "application/json"},
            timeout=CHEAPSHARK_TIMEOUT,
        )
    except requests.exceptions.RequestException:
        return None
    if resp.status_code not in (200, 404):
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if resp.status_code == 404 and not isinstance(data, list):
        return None
    return data


def _cheapshark_payload(steam_appid, title=None):
    """两跳查询：先 steamAppID 精确匹配 → 未命中且有 title 时退回 title 搜索并校验
    steamAppID → 再查 `games?id={gameID}` 取 cheapestPriceEver 与 deals[] 当前最低价。

    返回 None 代表上游失败（不写缓存）；返回 {"found": False, ...} 代表确定未收录。
    """
    appid_s = str(int(steam_appid))
    game_id = None
    matched_title = None

    arr = _cheapshark_get({"steamAppID": appid_s, "limit": 5})
    if isinstance(arr, list):
        for g in arr:
            if (isinstance(g, dict) and g.get("gameID")
                    and str(g.get("steamAppID") or "") == appid_s):
                game_id = str(g.get("gameID"))
                matched_title = g.get("external")
                break

    if not game_id and title:
        arr = _cheapshark_get({"title": str(title), "limit": 5})
        if isinstance(arr, list):
            for g in arr:
                if (isinstance(g, dict) and g.get("gameID")
                        and str(g.get("steamAppID") or "") == appid_s):
                    game_id = str(g.get("gameID"))
                    matched_title = g.get("external")
                    break

    if not game_id:
        return {"found": False, "steam_appid": int(steam_appid)}

    detail = _cheapshark_get({"id": game_id})
    if not isinstance(detail, dict):
        return None

    ever = detail.get("cheapestPriceEver") or {}
    price_usd = None
    try:
        if ever.get("price") is not None:
            price_usd = round(float(ever.get("price")), 2)
    except (TypeError, ValueError):
        price_usd = None
    ts = _to_int(ever.get("date"))
    day = None
    if ts:
        try:
            day = datetime.fromtimestamp(ts, tz=db.TZ_CN).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            day = None

    cur_low = None
    for d in detail.get("deals") or []:
        if not isinstance(d, dict):
            continue
        try:
            p = float(d.get("price"))
        except (TypeError, ValueError):
            continue
        if cur_low is None or p < cur_low:
            cur_low = p
    info = detail.get("info") or {}
    return {
        "found": True,
        "steam_appid": int(steam_appid),
        "game_id": game_id,
        "title": matched_title or info.get("title"),
        "price_usd": price_usd,
        "date": day,
        "date_ts": ts,
        "current_lowest_usd": (round(cur_low, 2) if cur_low is not None else None),
    }


def fetch_cheapshark_low(steam_appid, title=None, force=False):
    """CheapShark 全网历史最低价（USD，免 Key）。

    返回 dict：{"steam_appid", "game_id", "title", "price_usd", "date" (YYYY-MM-DD),
               "date_ts", "current_lowest_usd"}；
    未收录或上游失败返回 None。24 小时 SQLite 缓存（复用 search_cache，
    cache_key = f"cheapshark:{steam_appid}"）：未收录也会缓存，避免反复打上游；
    调用方带了新 title 时允许用 title 再回退查一次。任何异常都被吞掉，
    **绝不让 /api/app 详情接口因此报错**。
    """
    try:
        steam_appid = int(steam_appid)
    except (TypeError, ValueError):
        return None
    cache_key = f"{CHEAPSHARK_CACHE_PREFIX}{steam_appid}"

    if not force:
        try:
            cached = db.cache_get(cache_key, ttl_seconds=CHEAPSHARK_CACHE_TTL)
        except Exception:                              # noqa: BLE001
            cached = None
        if isinstance(cached, dict):
            if cached.get("found"):
                data = cached.get("data")
                return data if isinstance(data, dict) else None
            # 无收录缓存：本次没有新 title 可试就直接复用
            if not title or (cached.get("title_tried") or "") == str(title):
                return None

    try:
        payload = _cheapshark_payload(steam_appid, title=title)
    except Exception:                                  # noqa: BLE001
        payload = None
    if payload is None:
        return None                                    # 上游失败：不写缓存，下次重试

    try:
        if not payload.get("found"):
            db.cache_set(cache_key, {"found": False,
                                     "title_tried": str(title or "")})
            return None
        data = {
            "steam_appid": steam_appid,
            "game_id": payload.get("game_id"),
            "title": payload.get("title"),
            "price_usd": payload.get("price_usd"),
            "date": payload.get("date"),
            "date_ts": payload.get("date_ts"),
            "current_lowest_usd": payload.get("current_lowest_usd"),
        }
        db.cache_set(cache_key, {"found": True, "data": data})
        return data
    except Exception:                                  # noqa: BLE001
        # 缓存写入失败不影响返回值
        if payload.get("found"):
            return payload
        return None


def cheapshark_cached(steam_appid):
    """只读 24h 缓存（fast=1 零上游请求路径用）。未命中 / 未收录返回 None。"""
    try:
        cached = db.cache_get(f"{CHEAPSHARK_CACHE_PREFIX}{int(steam_appid)}",
                              ttl_seconds=CHEAPSHARK_CACHE_TTL)
    except Exception:                                  # noqa: BLE001
        return None
    if isinstance(cached, dict) and cached.get("found"):
        data = cached.get("data")
        return data if isinstance(data, dict) else None
    return None


def search_steam_apps(term):
    """按名搜索（中英文均可）。返回 [appid, 名称, 价格, 封面图]。"""
    term = (term or "").strip()
    if not term:
        return []
    data, err = polite_get(URL_SEARCH,
                           params={"term": term, "l": "schinese", "cc": "cn"})
    if data is None:
        print(f"  [搜索] 失败：{err}")
        return []
    out = []
    for item in data.get("items") or []:
        appid = _to_int(item.get("id"))
        if not appid or item.get("type") not in (None, "app"):
            continue
        price = item.get("price") or {}
        out.append({
            "appid": appid,
            "name": item.get("name"),
            "price_final_cny": _cents_to_cny(price.get("final")),
            "price_initial_cny": _cents_to_cny(price.get("initial")),
            "currency": price.get("currency"),
            "image": item.get("tiny_image"),
            "metascore": item.get("metascore") or None,
        })
    return out


# ------------------------------------------------------------------ CLI

def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    db.init_db()
    print(f"[i] 数据库：{db.DB_PATH}")
    try:
        result = run_collection(trigger_type="cli")
    except Exception as exc:                          # noqa: BLE001
        print(f"[x] 采集失败：{exc}")
        return 1
    if not result:
        print("[x] 已有一轮采集在进行，本次跳过")
        return 1
    print(f"[✓] snapshot #{result['snapshot_id']} · "
          f"{result['apps_count']} 款 · {result['requests_count']} 次请求 · "
          f"{result['duration_ms']} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())