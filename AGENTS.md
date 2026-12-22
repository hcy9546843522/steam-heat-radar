# AGENTS.md — steam-heat-radar

指令式项目说明。改代码前先读本文件；与 README 冲突时以本文件的「红线 / 反直觉决策」为准。

## 是什么

串行采集 Steam 免 Key 公开接口 → 按天聚合 → 与基线日同时段对齐判异动（飙升 / 空降 / 折扣带动 / 回落）→ FastAPI 出接口 + 单文件看板。另支持按中英文名搜索任意 Steam 游戏（含未入池的），查看实时在线、三套口径好评率、国区价格折扣、历史轨迹与最新公告。

技术栈：Python 3.11+、FastAPI 0.115.6、uvicorn、SQLite（WAL）、requests；前端 `static/index.html` 原生 JS + 手写 SVG，**零外部依赖、无构建步骤**。依赖只有 `requirements.txt` 三项。

## 常用命令

```bash
pip install -r requirements.txt
python server.py                                  # 默认 127.0.0.1:8766
python server.py --host 0.0.0.0 --port 8766        # 对外监听（Docker / 小主机）
python collector.py                               # 一轮采集 + 日聚合 + 异动判定
python daily.py [YYYY-MM-DD]                      # 只重算某天聚合与异动
docker compose up -d --build                      # 数据挂载 ./data:/app/data
```

本机 Python 用 `C:\Users\95468\AppData\Local\Programs\Python\Python313\python.exe`（PATH 里的 `python` 是 WindowsApps 占位符，不可用）。

## 架构红线

1. **防风控是硬约束**（`collector.py`）：全局串行（并发 1，禁止线程池）、**每次 HTTP 请求后**随机休眠 `SLEEP_MIN~SLEEP_MAX = 0.5~1.2s`、`TIMEOUT=15`、桌面 Chrome UA、`polite_get` 对网络异常 / 5xx 退避重试 `MAX_RETRY=1`（退避 1.5/3.0s），4xx/3xx 直接记录跳过。不要为「更快」调这些参数或并发展开。
2. **时间一律东八区**：`db.TZ_CN = timezone(timedelta(hours=8))` 是唯一来源，SQLite 存 UTC+8 ISO8601 字符串。容器靠 `TZ=Asia/Shanghai`（Dockerfile + compose 已设），**缺这个变量定时调度会整体偏 8 小时**。
3. **数据目录 `data/` 不入库**：`steam_radar.db`（WAL，另有 -wal/-shm）、`schedule.json`。备份只需拷贝 `.db` 一个文件。禁止提交外传。
4. **SQLite 连接策略**（`db.connect()`）：每次操作新建连接（WAL + `busy_timeout=15000` + `foreign_keys=ON`），禁止跨线程共享 —— FastAPI 请求是多线程的，采集又在后台线程。写入一律走 `with db.connect()`（成功 commit、异常 rollback）。
5. **改表结构必须走 `db.MIGRATIONS`**：`CREATE TABLE IF NOT EXISTS` 不给旧库补列；依赖新列的索引要在补列之后建。读新列时用 `"col" in row.keys()` 兼容旧库。
6. **上游接口口径固定，不要换**（全部实测免 Key）：
   - 入口 1 `ISteamChartsService/GetGamesByConcurrentPlayers/v1/` → 并发 Top 100（`rank` / `concurrent_in_game` / `peak_in_game`）。
   - 入口 2 `ISteamChartsService/GetMostPlayedGames/v1/` → 综合热玩 Top 100（`rank` / `last_week_rank`）。
   - 入口 3 `IStoreQueryService/Query/v1/?sort=10` → 商业热度头部。**`sort=1` 返回 name 全空，禁止使用**；`sort=11` 是当前在线热门。
   - 入口 4 `store.steampowered.com/api/featuredcategories/?cc=cn&l=schinese` → 畅销 / 特惠 / 新品，**无 rank 字段，以数组顺序当榜位**。
   - 批量详情 `IStoreBrowseService/GetItems/v1/` 每批 `DETAIL_BATCH=20` 个 appid，**必须 GET**（POST 405），key 非必需。
   - 按需详情 K1 + D1（`ISteamUserStats/GetNumberOfCurrentPlayers`）+ D2（`store.steampowered.com/api/appdetails` 的 `recommendations.total`）+ D5（`ISteamNews/GetNewsForApp/v2/` 5 条）。
   - **禁止调用** `appreviews`（匿名 302 到商店首页）与 SteamSpy（403 Cloudflare 质询），已实测失效。
7. **三套好评率口径**（`collector._pick_reviews`）：`summary_filtered` → `review_pct_filtered`，`summary_unfiltered` → `review_pct_global`，`summary_language_specific` → `review_pct_schinese`。
   **`summary_unfiltered` 上游只对部分应用返回（实测仅约 8% 的行有值），是数据源行为，不是解析缺陷** —— 不要为了「补全」退回 appreviews 或臆造数值。
   `review_total` 优先取 filtered 的 `review_count`，回退 unfiltered。
8. **按天判异动且必须同时段对齐**（`daily.py`）：`aggregate_and_detect` 先确保基线日已聚合（缺了现场补算），再用 `align_pair` 只取**两天共有的 hour_bucket**。两天采样时段无重叠 → **当天不出结论**（宁可空，也不产出假异动）。`replace_day_events` 先删当天旧事件再写入（一天只留一份结论，重算幂等）。
   阈值常量都在 `daily.py` 顶部（`SURGE_* / DEBUT_* / DISCOUNT_* / COOLING_*`），`server.py` 不得另行硬编码。
   折扣带动优先于飙升：同一涨幅命中折扣带动时**不再重复计入 surging**。
9. **调度用「回看最近已到点 + 容差 + last_fired」**（`scheduler.due`），不是 `now >= next_run`：回看今天已过的最晚一档（今天还没到第一档时回看昨天最后一档），须在 `TRIGGER_GRACE_MINUTES=10` 内且 `!= last_fired`。这样重启晚几分钟能补上、也不会重复触发。不要改回定时器写法。
10. **采集防重入唯一入口**：手动 `/api/collect/trigger` 与调度 fire 共用 `server.start_collection(trigger)` 的非阻塞锁，已有采集在跑时返回 False（接口 409、调度记跳过）。`collector.run_collection` 内部另有 `_COLLECT_LOCK` 兜底 CLI 并发。不要另建第二条采集启动路径。
11. **监控池进出**：四入口出现的新 appid 写 `tracked_apps`（`is_active=1`）；连续 14 天未出现在任何榜单 → `is_active=0`，**历史数据不删除**（`db.bump_out_of_chart`）。
12. **缓存 TTL 与两条路径**：按名搜索 `SEARCH_TTL=600`（10 分钟，含空结果 —— 否则查不到的词会反复打上游）；按需详情 `collector.DETAIL_CACHE_TTL = 600`（10 分钟，缓存键 `detail:{appid}`，**TTL 唯一实现在 collector**，`server.DETAIL_TTL` 只是别名）；上游全挂时**不写缓存**，避免把故障固化。
    `/api/app/{appid}` 有两个正交开关，不要混：
      * `fast=1` → `server._local_live()` 只用本地 SQLite 拼快照（`is_local_fast=true`），**零上游请求**，毫秒级；本地表没存的简介/头图/公告从 `detail:` 旧缓存里捞（`LOCAL_FILL_TTL=7 天`，只影响观感不影响判定）。
      * `refresh=1` → 穿透 `detail:` 缓存强制实时拉取。
    前端固定「先 `fast=1` 秒开、再后台静默 `fast=0` 补全」，靠 `appSeq` 丢弃过期响应。
13. **按需详情是防风控的唯一例外**（`collector.fast_get`）：只有用户手动点开的单游戏详情走 `ThreadPoolExecutor(4)` 并发、10s 超时、**不休眠不重试**。榜单 / 批量采集 / 标签表拉取仍必须 `polite_get` 串行 + 休眠。改 collector 时别把 `fast_get` 用到采集路径上，也别把 `polite_get` 的休眠塞回详情路径。
14. **公告翻译只用免费接口**（`translator.py`）：Google gtx web 接口，6s 超时、600 字符切段、按源文本 sha256 落 `translation_cache` 表。**任何异常都降级返回原文**（`is_translated=false`），失败后 60s 冷却，绝不能把翻译变成接口 500 或阻塞点。禁止为了翻译质量接入付费大模型 API。
15. **中文标签映射**（`collector.load_or_sync_tag_map` / `resolve_tag_names`）：优先级 SQLite `steam_tags` → 官方免 Key 接口（`tagdata/populartags/schinese`，实测 429 条；`IStoreService/GetTagList` 备用）→ 内置 `_FALLBACK_TAG_MAP` 兜底。内存字典常驻，TTL 24h。**前端不要显示 `tag 1664` 这种数字编号**，一律用 `tags_zh`；冷门 tagid 无映射就跳过。
16. **封面图：真实图床直链优先，旧拼法回退**（`collector.cover_urls` / `_pick_asset_urls`）：新上架 AppID 在旧拼法 `cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg` / `library_600x900.jpg` 上全部 404（实测 4433840、4634150、5028130、5154680、5457150、5575170、5677060），Steam 已迁移到带哈希路径的 `shared.akamai.steamstatic.com/store_item_assets/...`。因此：`tracked_apps.header_url` / `cover_url` 落库（`MIGRATIONS` 幂等补列，`upsert_tracked_app` 仅拿到新值才覆盖）；K1 `GetItems` 必须带 `include_assets: True`，从 `assets.asset_url_format`（含 `${FILENAME}`）+ `header_2x/header/library_capsule_2x/library_capsule` 拼直链；按需详情用 D2 `header_image` 兜底；接口都没返回才回退旧拼法。前端必须三级回退：`cover_url` → `header_url` → 隐藏，不留破图。**不要退回「永远拼旧路径」或硬编码哈希**。
17. **不硬编码任何 API Key**。当前全部接口免 Key；若日后扩展鉴权只从环境变量读，并进 `.gitignore` 的 `.env`。
18. **详情页是独立可达 URL `/?app={appid}`**（`static/index.html`）：榜单行 / 异动卡 / 搜索结果三处点击一律走 `openAppInNewTab()` → `window.open("/?app="+appid, "_blank", "noopener")`，**不要改回同页 `openApp()`** —— 同页会冲掉列表的滚动位置与筛选状态。`boot()` 读 `URLSearchParams` 的 `app`，命中即 `openApp(deepAppid)`（沿用 `fast=1` 秒开 + 后台 `fast=0` 补全）。新增第四处列表入口时同样走 `openAppInNewTab`。
19. **四榜单口径写死在两个常量里**（`static/index.html`）：`RANK_DESC`（按钮 tooltip + 切换条下方说明行，由 `renderRankDesc` 渲染）与 `RANK_EMPTY`（各榜空态原因）。改榜单含义时**两处一起改**，别只改 HTML 里的 `title`。四个 `type` 与上游映射见 README「看板交互」，不要混用入口 3 的「商业热度」和入口 4 的 `top_sellers`。
20. **容器部署口径**：`container_name` 固定 `steam-heat-radar`（1Panel 容器列表按名字管理）；宿主机端口只改 `ports` 冒号左边，容器内固定 8766；`TZ=Asia/Shanghai` 与 `./data:/app/data` 缺一不可。小主机**无 rsync**，传代码用 `tar czf - --exclude=data --exclude=__pycache__ . | ssh <host> "tar xzf - -C <dir>"`。
21. **「是否免费」只有唯一口径**：`collector.derive_is_free(final, initial, discount, tags_zh)`。判定顺序是——有正价必不免费 → `final == 0 且无折扣` 算免费 → `final is None` 时看中文标签是否含「免费开玩」。**锁区 / 未发售（无价且无标签）不算免费**，前端必须显示「—」而不是「免费」。榜单、搜索、`_local_live`、`/api/app` 四处都调它，**禁止在前端用 `price_final_cny === 0` 自己判**（分不清免费与锁区）。详情里 `live.is_free` 一律由 `price_stats.is_free` 覆盖，保证两条渲染路径结论一致。
22. **价格历史只来自本地 `daily_metrics`**：`server._price_history` 按 day 升序读 `day / price_final_cny / price_initial_cny / discount_percent`，**价格全空的天必须跳过**（画进阶梯图就是断点空洞）；免费游戏的 0 是有效值要保留。`daily_metrics.price_initial_cny` 是阶梯图画「原价虚线」的前提，删了它图就只剩一条线。
23. **全网史低改用 CheapShark（USD 口径），替代原本地史低**（`collector.fetch_cheapshark_low` / `server._price_stats`）：
    - 两跳：先 `games?steamAppID={id}&limit=5` 精确匹配，未命中且有英文名时 `games?title={name}&limit=5` 并校验 `steamAppID`，再 `games?id={gameID}` 取 `cheapestPriceEver.price/date` 与 `deals[]` 最小 `price`（`current_lowest_usd`）。date 是 Unix 时间戳，按东八区转 `YYYY-MM-DD`。
    - **CheapShark 拒绝通用浏览器 UA**（400 "Missing or generic User-Agent header"），用独立的 `CHEAPSHARK_UA`，不要改成采集的 `HEADERS`。8 秒超时、不重试；对不存在的 steamAppID 返回 HTTP 404 + `[]`，按「未收录」处理。
    - 复用 `search_cache` 缓存 24 小时（`cheapshark:{appid}`；未收录也缓存，`title_tried` 记录已试标题，带新 title 才重查）；上游故障不写缓存。任何异常吞掉返回 `None`，绝不让 `/api/app` 报错。`fast=1` 只读 `cheapshark_cached`，零上游请求。
    - `price_stats` 输出：`historical_low_usd` / `historical_low_day` / `historical_low_source`（`"cheapshark"` 或 `"none"`）/ `historical_low_currency: "USD"` / `current_lowest_usd`。**旧字段 `historical_low` / `historical_low_day` 的本地口径 / `is_historical_low` / `low_label` 已移除**——本地采样天数太短会误标史低。USD 与本地 CNY 不同轴，详情页阶梯图不再画史低参考线与平/新史低徽章；SteamDB 价格历史按钮常驻右上角。
24. **价格列两行排版不许改回单行拼接**（`static/index.html` 的 `.pcol` / `fmtPrice` / `fmtCny`）：第一行现价 + `.disc2` 折扣徽章，第二行 `.l2` 灰色删除线原价。`.pcol` 的 `flex` + `white-space: nowrap` + 明确 `gap` 是修掉「¥88¥70.40」粘连与徽章乱换行的**关键**，合并成一行文本必然复现旧 bug。金额格式统一 `fmtCny`：整数不带 `.00`，小数两位。无价「—」的 `.pcol` 必须保留 `title="未返回国区价格（可能为合集启动器、国区锁区或暂未发售）"`。
25. **价格阶梯图是独立绘制函数 `drawPriceChart`，不要复用 `drawChart`**：价格形状是「同价横移 + 换价竖直跳变」，`drawChart` 的连续折线会把折扣断点画歪。step path 用 `H`（水平）与 `V`（垂直）指令构造；缺价日必须断开（不插值）。样本 < 2 天走兜底文案，SteamDB 价格历史按钮常驻卡片右上角。resize 重绘要同时处理 `state.chartSpec` 与 `state.priceSpec`。
26. **榜单排序 / 筛选 / 收藏全部在前端对 `state.rkRows` 就地做**（`renderRankTable`），不改 `/api/rankings` 口径：
    - 排序 `state.rkSort = {key, dir}`：`applyRankSort`，点击表头在 降序 → 升序 → 默认榜位（`key=null`）之间循环；`rankSortValue` 返回 `null` 表示缺失，**无论升降序始终沉底**；免费游戏价格按 0 元、折扣按 0%；好评率走 `effectivePct`（过滤后优先，回退全球）。
    - 价格/折扣表头拆成两个独立 `data-sort` 按钮（`price` / `discount`），用 `.th-pair` 包；`#rkHead .th-sort .arr` 显示 ▲/▼。
    - 快捷筛选胶囊 `state.rkCaps`（AND 组合，`all` 即清空）：`discount`（折扣>0）/ `deal50`（≥50%）/ `free`（`is_free`）/ `paid`（非免费且有价）/ `good`（有效好评率≥80%）/ `watched`（`isWatched`）。
    - 标签过滤 `state.rkTag`（单选，点同一标签取消；切换榜单时清空）：行内 `.tagsline i[data-tag]` 与筛选栏 `#rkTagChip` 的「× 清除」；事件监听在每次 `renderRankTable` 重绘后重新绑定。
    - 关注星标只存浏览器 `localStorage`：`steam_radar.watchlist.v1`（appid 数组），`watchSet` + `toggleWatch` + `refreshWatchButtons`；榜单行 `.star[data-watch]` 与详情页头部 `#btnWatch` 共用 `data-watch`，点击 `stopPropagation` 不触发整行跳详情；「已关注」胶囊开着时取消关注立即重绘列表。**不改后端、不进数据库**。

## 核心文件索引

| 文件 | 职责 |
|---|---|
| `db.py` | `SCHEMA` / `MIGRATIONS` / `connect()` / `migrate()` / `init_db()`；时间工具 `now_cn` `now_iso` `today_cn` `day_of` `hour_bucket_of`；快照 `start_snapshot` `finish_snapshot` `latest_snapshot`；`insert_app_metrics` `upsert_daily_metrics` `replace_day_events`；缓存 `cache_get` `cache_set`；标签表 `load_tag_map` `save_tag_map`；翻译缓存 `get_translation_cache` `put_translation_cache`；AI 预留 `ai_explanation` `add_ai_usage` |
| `collector.py` | `polite_get`（串行 + 休眠 + 退避）、`fast_get`（详情专用并发无休眠）、四入口 `collect_ccu_top` `collect_most_played` `collect_store_query` `collect_featured_categories`、`fetch_items_batch`、`run_collection`、`fetch_app_detail_on_demand`、`cover_urls` / `_pick_asset_urls`（真实图床直链）、`fetch_cheapshark_low` / `cheapshark_cached`（全网史低 24h 缓存）、`load_or_sync_tag_map` / `resolve_tag_names`、`search_steam_apps`；`python collector.py` 跑一轮 |
| `translator.py` | `is_mostly_english` / `translate_to_zh`：Google gtx 免费机翻，sha256 落 `translation_cache`，异常降级原文 |
| `daily.py` | `align_pair`（同时段对齐）、`build_day_metrics` / `aggregate_day`、`pick_baseline_day`、`detect_events`、`aggregate_and_detect`（收尾入口） |
| `scheduler.py` | `due()` 到点判定、`next_run()`、`load/save/update`（`data/schedule.json`）、`Scheduler` 后台线程、`status()` |
| `server.py` | `RANK_COLUMN`/`RANK_LABEL`、`_local_live`（`fast=1` 本地快照）、`_price_history`（本地价格序列）、`_price_stats`（现价/原价/折扣 + CheapShark 全网史低 USD 口径）、`start_collection` 非阻塞锁、7 组 `/api/*` 路由、lifespan 里 `db.init_db()` + 启调度 + 预热标签表、托管 `static/` |
| `static/index.html` | 四视图（实时榜单 / 异动雷达 / 单游戏详情 / 系统设置）、全局搜索、`fmtCny`/`fmtPrice`（两行折扣排版）、`drawChart` 手写 SVG 折线、`drawPriceChart` 价格阶梯图、`sparkline`、三口径对比条、`openAppInNewTab`（新标签页详情）、`RANK_DESC` / `RANK_EMPTY`、`applyRankSort` / `applyRankFilter` / `renderRankTable`（表头排序 + 快捷筛选胶囊 + 标签过滤）、`WATCHLIST_KEY` / `toggleWatch`（localStorage 关注星标） |

## 反直觉决策

- **入口 3 的 `sort=10` 叫「商业热度头部」，不是「畅销榜」**：真正带榜位的畅销数据在入口 4 的 `top_sellers`，两者不能混用列。
- **入口 4 无 rank 字段**，榜位由数组下标 +1 得到；`rank_new_trending` 与 `rank_top_seller` 来自同一响应的不同数组。
- **入口 3 不写 `rank_new_trending`**：它没有官方 rank 字段，数组顺序只是热度序。早期版本让入口 3 与入口 4 同时写这一列，导致 1..40 与 1..30 两套序号混在一起（实测快照 4 里 30 个名次重复）。`rank_new_trending` 的唯一来源是入口 4 的 `new_releases`，语义就是「新品榜位」（前端标签：新品榜）。
- **`app_metrics` 没有 name 列**：中文名以 `tracked_apps.name` 为准（详情接口写入的是 schinese 名），日聚合时从 `tracked_map()` 取名。
- **`review_delta` 从基线日的 `app_metrics` 算**，不读 `daily_metrics` —— 否则基线日尚未聚合时整列为空（补跑历史必踩）。
- **`ux_snapshots_slot` 是 `(day, hour_bucket, collected_at)` 唯一索引**：同一小时内多轮采集必须落在不同秒，否则写快照会 IntegrityError（造测试数据时会踩）。
- **`due()` 跨零点回看昨天最后一档**：否则凌晨重启会整天不采。

## 修改后自检

```bash
PY="/c/Users/95468/AppData/Local/Programs/Python/Python313/python.exe"
"$PY" -m compileall -q .                      # 语法
"$PY" collector.py                            # 真实跑一轮（约 15-20s，13-14 次请求）
"$PY" server.py --port 8766 &                 # 起服务后逐个打接口
```

接口冒烟（全部应 200）：`/api/collect/status`、`/api/schedule`、`/api/rankings?type=ccu|most_played|top_seller|new_trending`、`/api/movers?days=7`、`/api/search?q=黑神话`（**URL 要 encode**）、`/api/app/2358720`。防重入：连续两次 `POST /api/collect/trigger`，第二次必须 409。

前端改动后：`node --check` 不能直接跑（HTML 内含 script），先抽出 `<script>` 内容再检查；页面必须无 CDN 引用（除 `SVG_NS` 命名空间字符串）。
`?app=` 直达要实测两条：① 打开 `http://127.0.0.1:8766/?app=587860` 必须直接落在详情视图并渲染封面/标签/简介/公告；② 在榜单页点任意一行必须**新开标签页**（URL 形如 `/?app=730`），原页面滚动位置与筛选不变。

价格相关改动（`is_free` / 价格列 / 阶梯图）额外三条：

```bash
# ① 榜单里免费 / 折扣 / 无价三类不重叠，且正价行 is_free 必须全 False
curl -s "http://127.0.0.1:8766/api/rankings?type=ccu&limit=200"      # 看 is_free 与 price_* 是否自洽
# ② 详情三件套齐全（price_history / price_stats / links.steamdb_price_url）
curl -s "http://127.0.0.1:8766/api/app/2358720?fast=1"
# ③ 页面真实渲染（headless 也能验证兜底分支）
chrome --headless=new --dump-dom "http://127.0.0.1:8766/?app=2358720"
```

判定要点：免费游戏（Dota 2 / CS2 / 漫威争锋）`is_free=true` 且价格字段全 `null`；锁区无价必须 `is_free=false` 显示「—」。`price_history` 只有 1 天时页面显示兜底文案属**正常**（价格随每日采样累积），不是 bug。
`price_stats` 现为 CheapShark 全网史低口径：`historical_low_usd` / `historical_low_day` / `historical_low_source`（`cheapshark` / `none`）/ `historical_low_currency: "USD"` / `current_lowest_usd`；`/api/app/1091500`、`/api/app/2358720` 都应拿到 `historical_low_source === "cheapshark"`，未收录时 `historical_low_usd: null` 且 `source: "none"`（优雅降级，不报错）。
新游封面：`/api/rankings?type=new_trending` 中 4433840 等新 AppID 的 `header_url` 应为 `https://shared.akamai.steamstatic.com/store_item_assets/...`（非旧拼法），且该 URL 返回 200。
榜单前端逻辑（排序/筛选/胶囊/标签/收藏）可在 Node 里抽取内联 JS 片段做纯函数测试（见 `$TMPDIR` 的 test_rank_logic2.js 思路：`vm.runInContext` 只加载 `esc` + `WATCHLIST_KEY` 到 `renderRankTable` 之前的片段，mock `localStorage`/`state`）。

容器改动后：

```bash
docker compose up -d --build
docker ps --filter name=steam-heat-radar --format '{{.Names}}\t{{.Status}}\t{{.Ports}}'
curl -s localhost:<宿主端口>/api/collect/status
docker exec steam-heat-radar python -c "import server;print('ok')"   # 容器内模块可导入
```