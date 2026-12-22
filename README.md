# steam-heat-radar

Steam 游戏热度雷达：串行采集 Steam 公开免 Key 接口 → 按天聚合 → 与基线日同时段对齐判异动（飙升 / 空降 / 折扣带动 / 回落）→ FastAPI 出接口 + 单文件看板。另支持按中英文名搜索任意 Steam 游戏，查看实时在线人数、三套口径好评率、国区价格折扣、历史轨迹与最新公告。

技术栈：Python 3.11+、FastAPI、uvicorn、SQLite（WAL）、requests；前端为 `static/index.html` 原生 JS + 手写 SVG，**零外部依赖、无构建步骤**。依赖只有 `requirements.txt` 三项。

## 快速开始

```bash
pip install -r requirements.txt

python server.py                                   # 默认 http://127.0.0.1:8766
python server.py --host 0.0.0.0 --port 8766         # 对外监听（Docker / 小主机）

python collector.py                                # 单独跑一轮采集 + 日聚合 + 异动判定
```

打开 <http://127.0.0.1:8766> 即为看板。首次启动数据库为空，点「系统设置 → 立即采集」或直接 `python collector.py` 灌入第一轮数据。

Docker：

```bash
docker compose up -d --build
```

数据全部挂在宿主机 `./data`，备份只需拷贝 `data/steam_radar.db`。

## 部署（Docker / 1Panel）

镜像只装 Python 运行时，`data/` 不打包进镜像，数据库与调度配置全部走 bind mount。

`docker-compose.yml` 关键配置：

| 项 | 值 | 说明 |
|---|---|---|
| `container_name` | `steam-heat-radar` | 固定容器名，1Panel「容器」列表直接可见可管理 |
| `ports` | `'8766:8766'` | 宿主机:容器。换宿主机端口只改冒号左边（容器内固定 8766） |
| `environment.TZ` | `Asia/Shanghai` | **必设**，缺了定时调度整体偏 8 小时 |
| `volumes` | `./data:/app/data` | 库文件、`schedule.json` 落宿主机，容器重建不丢历史 |
| `restart` | `unless-stopped` | 宿主重启自动拉起 |
| `mem_limit` | `512m` | 采集全程串行，正常占用不到 200MB |

1Panel 部署（Debian 13 实测）：

```bash
# 1. 传代码到小主机（本机无 rsync，用 tar over ssh）
tar czf - --exclude=data --exclude=__pycache__ . | ssh <host> "mkdir -p /opt/steam-heat-radar && tar xzf - -C /opt/steam-heat-radar"

# 2. 查宿主机空闲端口（本机 8766 若被占就顺延 8767/8768）
ss -lntp | grep -E ':(876[0-9])\b' || echo free

# 3. 起容器
cd /opt/steam-heat-radar && docker compose up -d --build

# 4. 验证
curl -s localhost:8766/api/collect/status
docker ps --filter name=steam-heat-radar --format '{{.Names}}\t{{.Status}}\t{{.Ports}}'
```

1Panel 面板里容器会以 `steam-heat-radar` 出现，可直接在「容器 → 容器」列表查看日志、重启、改端口映射；健康检查每 60 秒打一次 `/api/collect/status`。

## 采集口径

四个入口，全部实测免 Key、无需登录，**全局串行（并发 1，无线程池）**，每次请求后随机休眠 0.5–1.2 秒，超时 15 秒，桌面 Chrome UA，5xx / 网络异常最多退避重试 1 次，4xx / 3xx 直接记录跳过。

| 入口 | 接口 | 用途 |
|---|---|---|
| 1 | `ISteamChartsService/GetGamesByConcurrentPlayers/v1/` | 实时并发 Top 100（`rank`、`concurrent_in_game`、`peak_in_game`） |
| 2 | `ISteamChartsService/GetMostPlayedGames/v1/` | 综合热玩 Top 100（`rank`、`last_week_rank`） |
| 3 | `IStoreQueryService/Query/v1/`（`sort=10`） | 商业热度头部：只用于发现新 appid 与补全名称/价格/好评率，**不占榜位**（无官方 rank 字段；`sort=11` 为当前在线热门；**不要用 `sort=1`，name 全空**） |
| 4 | `store.steampowered.com/api/featuredcategories/?cc=cn&l=schinese` | 国区畅销 / 特惠 / 新品（无 rank，数组顺序即榜位；新品序写入 `rank_new_trending`） |

**批量详情补全（核心）**：`IStoreBrowseService/GetItems/v1/` 每批 20 个 appid，**必须 GET**（POST 返回 405，key 非必需）。一次拿中文名、国区价格与折扣、发售日、标签、评价等级、三套口径好评率（`summary_filtered` 过滤后 / `summary_unfiltered` 全球 / `summary_language_specific` 简中）。

**按需补齐（单游戏详情）**：K1（`IStoreBrowseService`）+ D1（`ISteamUserStats/GetNumberOfCurrentPlayers`）+ D2（`store.steampowered.com/api/appdetails` 取 `recommendations.total` / `short_description` / `header_image`）+ D5（`ISteamNews/GetNewsForApp/v2/` 最新 5 条）。

这是防风控的**唯一例外**：用户手动点开的单游戏详情用 `ThreadPoolExecutor(4)` 并发打 4 个接口、10 秒超时、**不休眠不重试**；结果按 `detail:{appid}` 缓存 10 分钟。榜单与批量采集仍严格串行 + 休眠，两条路径互不复用。
英文公告用免 Key 的 Google gtx 接口免费机翻（`translator.py`），结果按源文本 sha256 落 `translation_cache` 表；任何失败都降级显示原文，不阻塞接口。
标签 `tagid` 经 `steam_tags` 映射为中文名（官方 `tagdata/populartags/schinese` 拉取 + 内置常用标签兜底），前端不再显示数字编号。
封面走 CDN 直链（不请求接口），竖版 `library_600x900.jpg` 失败时回退横版 `header.jpg`。

**不要调用** `appreviews`（匿名请求 302 到商店首页）与 SteamSpy（403 Cloudflare 质询）——已实测失效。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/rankings?type=ccu\|most_played\|top_seller\|new_trending&limit=100` | 最新榜单，带折扣、`is_free`、三口径好评率、较上周/昨日变化 |
| GET | `/api/movers?days=7&event_type=all\|surging\|debut\|discount_spike\|cooling` | 近 N 天异动事件流 |
| GET | `/api/search?q=黑神话` | 按中英文名搜索 Steam 游戏（10 分钟缓存，带 `is_free`） |
| GET | `/api/app/{appid}?refresh=0&fast=0` | 单游戏详情：历史轨迹 + 实时在线人数 + 三套好评率 + 折扣 + 评价数 + 最新 5 条公告 + **`price_history` 价格序列 + `price_stats` 价格汇总** + SteamDB / 商店 / SteamDB 价格历史外链 |
| POST | `/api/collect/trigger` | 手动触发采集（已有采集在跑返回 409） |
| GET | `/api/collect/status` | 采集状态（进度、上一轮结果、下一轮时间） |
| GET / POST | `/api/schedule` | 读写定时采集配置 |

## 看板交互

### 四个榜单切换

顶部「实时榜单」右侧的切换条对应 `GET /api/rankings?type=...` 的四个取值，**数据源与口径完全不同，不要混用**：

| 按钮 | `type` | 数据源 | 口径说明 |
|---|---|---|---|
| 并发榜 | `ccu` | 入口 1 `ISteamChartsService/GetGamesByConcurrentPlayers/v1/` | Steam 官方实时同时在线人数 Top 100，最即时反映当下活跃度 |
| 热玩榜 | `most_played` | 入口 2 `ISteamChartsService/GetMostPlayedGames/v1/` | Steam 官方综合热玩 Top 100，自带较上周排名变化（`last_week_rank`），适合看周度趋势 |
| 畅销榜 | `top_seller` | 入口 4 `featuredcategories` 的 `top_sellers` 数组 | Steam 国区当前畅销榜，数组顺序即榜位，反映当下购买量/流水与折扣带动 |
| 新品榜 | `new_trending` | 入口 4 `featuredcategories` 的 `new_releases` 数组 | Steam 国区热门新品榜，数组顺序即榜位，专门捕捉刚上线且正在爬坡的新游戏 |

四个按钮都有悬停 tooltip（内容同上），切换条下方另有一行随榜单变化的说明文字。榜单为空时按榜单给出各自的空态原因，不再统一显示一句「上游没返回」。

### 详情页：新标签页 + URL 直达

点击「实时榜单」表格行、「异动雷达」事件卡或顶部搜索结果，都会在**新标签页**打开 `/?app={appid}`：

```js
window.open("/?app=" + appid, "_blank", "noopener");
```

页面初始化时读 `?app={appid}`，命中就直接切到「单游戏详情」视图并加载该 appid，沿用原有的 **`fast=1` 秒开 + 后台 `fast=0` 静默补全**两级加载。这样从列表点开不会冲掉原页面的滚动位置与筛选状态，详情页本身也是可收藏、可分享的独立 URL。

三口径好评率在 `summary_unfiltered` 缺失（全球口径为空）时直接回退展示过滤后数值，并标注「无异常刷评过滤，与过滤后口径一致」，不再显示干巴巴的「-」。

## 异动判定

以自然日（东八区）聚合当天采样点：`ccu_median`（中位数压时段波动）、`ccu_peak`。基线优先取昨天，缺数据退回最近有数据的一天；**只比较两天共有的 `hour_bucket`**，无重叠时段则跳过判定。

| 类型 | 条件 |
|---|---|
| `surging` 飙升 | 基线 CCU ≥ 500 且涨幅 ≥ 35%，或热玩榜排名上升 ≥ 15 位 |
| `debut` 空降 | 昨日不在任何榜单/未入池，今日首次进入并发 Top 100、热玩 Top 100 或畅销前列 |
| `discount_spike` 折扣带动 | 折扣 ≥ 50% 且（CCU 涨幅 ≥ 20% 或榜位上升 ≥ 10 位） |
| `cooling` 回落 | 基线 CCU ≥ 1000 且跌幅 ≥ 35% |

一天只留一份结论：重算时先删当天旧事件再写入。

## 监控池进出

四个入口出现的新 appid 自动写入 `tracked_apps`（`is_active=1`）；连续 14 天未出现在任何榜单的标为 `is_active=0`，**历史数据不删除**。

## 定时调度

配置在 `data/schedule.json`（也可由看板「系统设置」读写），默认 `mode=daily`、`times=["02:00","12:00","18:00","21:00"]`。

判定逻辑是「回看最近已到点时刻 + 10 分钟容差 + `last_fired` 去重」，不是 `now >= next_run`——这样服务重启晚了 3 分钟仍能补上，而不会错过整轮。手动触发与定时任务**共用同一把非阻塞锁**，防重入。

## 目录

```
db.py            SQLite 封装（每操作新建连接，WAL / busy_timeout=15000 / foreign_keys）+ 幂等迁移
collector.py     四入口串行采集、批量详情、按需详情、按名搜索；CLI 跑一轮
daily.py         日指标聚合 + 四类异动判定
scheduler.py     后台定时调度（到点回看 + 容差 + last_fired 去重）
server.py        FastAPI 路由 + 静态托管 + startup 启调度
static/index.html 单文件看板（原生 JS + 手写 SVG）
data/            运行期数据：steam_radar.db、schedule.json（不入库）
```

## 变更记录

### 2026-12-22 · 免费游戏识别、折扣两行排版、详情页历史价格阶梯图

后端

- 新增 `collector.derive_is_free(final, initial, discount, tags_zh)` 作为「是否免费」的**唯一口径**：有正价必不免费；`final == 0` 且无折扣算免费；`final is None` 时看中文标签是否含「免费开玩」（锁区 / 未发售不算免费，前端显示「—」）。`_pick_price` 同时输出 `is_free`。
- `/api/rankings`、`/api/search`、`_local_live`（`fast=1`）、`/api/app/{appid}` 全部输出 `is_free`；详情里 `live.is_free` 强制与 `price_stats.is_free` 同源，避免两条路径给出两种结论。
- `/api/app/{appid}` 新增两个字段：`price_history`（本地 `daily_metrics` 按 day 升序的 `day / price_final_cny / price_initial_cny / discount_percent`，**价格全空的天直接跳过**，不画断点空洞）与 `price_stats`（`current_price` / `initial_price` / `discount_percent` / `historical_low` / `historical_low_day` / `is_historical_low` / `low_label` / `is_free` / `samples`）。
- 史低统计**排除 0 元日**：免费游戏的 0 会永远压住所有折扣价，让「史低」失去意义。「平史低 / 新史低」只在**有折扣**时给徽章（等于史低=平史低，低于史低=新史低）。
- `links` 增加 `steamdb_price_url = https://steamdb.info/app/{appid}/#pricehistory`。
- `db.py` / `daily.py`：`daily_metrics` 新增 `price_initial_cny` 列（走 `MIGRATIONS` 幂等补列），日聚合把原价也落库——阶梯图要画「现价 / 原价」两条线。

前端

- 价格列统一走 `fmtPrice` + `fmtCny`：整数不带 `.00`（`¥88`），小数保留两位（`¥70.40`）。
- 三种状态分开：`is_free` → 柔和绿字「免费」；无价且非免费（锁区 / 未发售）→「—」；有折扣 → **两行结构**（第一行现价 + 绿色 `-20%` 徽章，第二行灰色带删除线原价）。`.pcol` 用 `flex` 两行 + `white-space: nowrap` + 明确 `gap`，彻底修掉原价现价粘连成 `¥88¥70.40` 和徽章自行换行。
- 详情页新增「价格与折扣走势」卡片：顶部 KPI（当前现价 / 原价 / 当前折扣 / 本地史低 + 平新史低徽章），下方手写 SVG **阶梯折线图**（`drawPriceChart`，独立的 step path：同价横移、换价竖直跳变），虚线画出本地史低参考线，悬停显示日期 / 现价 / 原价 / 折扣的 Tooltip。
- 样本不足 2 天时图表区回落到「本地暂无足够历史价格记录，随每日采样自动累积」，卡片右上角常驻 **SteamDB 价格历史**按钮作为长期数据兜底。
- `resize` 时两张图各自按新宽度重绘（`state.chartSpec` / `state.priceSpec`）。

### 2026-12-22 · 详情页独立 URL、榜单口径说明、容器部署

前端

- 榜单表格行、异动事件卡、搜索结果三处点击统一改为**新标签页**打开 `/?app={appid}`（`openAppInNewTab` → `window.open(..., "_blank", "noopener")`），不再冲掉原页面的滚动位置与筛选状态。
- `boot()` 读取 `?app=` 查询参数，命中即切「单游戏详情」并按原两级加载（`fast=1` 秒开 → 后台 `fast=0` 补全）渲染；详情页因此可收藏、可分享。
- 四个榜单按钮补悬停 tooltip；切换条下方新增一行**随榜单变化的口径说明**（`RANK_DESC`），空态按榜单给各自的失败原因（`RANK_EMPTY`）。

文档与部署

- README 新增「部署（Docker / 1Panel）」与「看板交互」两节，明确四个榜单按钮到上游接口的映射关系。
- `docker-compose.yml` 补齐 `container_name: steam-heat-radar`、`TZ=Asia/Shanghai`、`./data:/app/data`、`restart: unless-stopped`、`mem_limit: 512m` 与 60 秒健康检查，方便 1Panel 容器列表直接管理。

### 2026-12-22 · 详情秒开、免费机翻、中文标签

- `/api/app/{appid}` 支持 `?fast=1`（只用本地 SQLite 拼快照，零上游请求）与 `?refresh=1`（穿透 10 分钟缓存）两个正交开关；按需详情改为 `ThreadPoolExecutor(4)` 并发、10 秒超时、不休眠不重试。
- 新增 `translator.py`：Google gtx 免费接口机翻英文公告，按源文本 sha256 落 `translation_cache`，失败降级原文。
- 新增 `steam_tags` 表与 `resolve_tag_names()`：tagid 映射中文标签名，榜单与详情统一输出 `tags_zh`。
- 详情页加竖版封面 + 中文简介 + 标签徽章；榜单加 76×36 横版封面列与前 3 个中文标签徽章。

## 注意

- 时间统一东八区。容器靠 `TZ=Asia/Shanghai`（Dockerfile 与 compose 已设），**缺这个环境变量定时调度会整体偏 8 小时**。
- 本机出口线路会影响部分 Steam 子域的可达性（连接重置 / SSL EOF 属本地网络因素）；部署到服务器后建议重测一轮。
- 不硬编码任何 API Key。当前所有接口均免 Key；若日后扩展需要鉴权，只从环境变量读取。