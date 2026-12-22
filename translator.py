# -*- coding: utf-8 -*-
"""
steam-heat-radar / translator.py
================================
Steam 英文公告的**免费**中文翻译（不调用任何付费大模型）。

三条硬约束：
  * 只用免 Key 的 Google 翻译 Web 接口（gtx），不读环境变量、不硬编码任何凭据；
  * 结果按源文本 sha256 落 `translation_cache` 表，同一段文字永不重复翻译；
  * 任何异常（超时 / 连不上 / 返回格式变了）都**优雅降级返回原文**，
    绝不抛给调用方导致接口 500 —— 翻译只是锦上添花，不能成为故障点。

接口形态（实测）：
    GET https://translate.googleapis.com/translate_a/single
        ?client=gtx&sl=auto&tl=zh-CN&dt=t&q=<urlencoded>
    返回嵌套数组：[ [ ["译文","原文",null,null,10], ... ], null, "en", ... ]
"""

import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import db

URL_TRANSLATE = "https://translate.googleapis.com/translate_a/single"
TRANSLATE_TIMEOUT = 6
MAX_CHUNK = 600                # 单次请求的最大字符数，超出按句子切段
TRANSLATE_WORKERS = 8          # 公告批量翻译的并发数（仅按需详情路径）
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept": "*/*"}

# 汉字 / 英文统计用的字符区间
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")

# 翻译失败后短暂静默，避免每条公告都去撞同一个坏掉的上游
_FAIL_COOLDOWN = 60.0
_fail_until = 0.0


def is_mostly_english(text):
    """判断是否「明显是英文」——需要翻译。

    规则（宁可漏翻，也不要把中文硬翻一遍）：
      * 无汉字且字母数 >= 8          → 英文
      * 字母数 >= 20 且 字母 > 汉字*3 → 英文为主的混排
      * 其余（含纯中文、短标签、数字） → 不是
    """
    if not text:
        return False
    s = str(text)
    han = len(_HAN_RE.findall(s))
    latin = len(_LATIN_RE.findall(s))
    if han == 0:
        return latin >= 8
    return latin >= 20 and latin > han * 3


def _hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _split_chunks(text, limit=MAX_CHUNK):
    """按句子边界切段，每段不超过 limit 字符。超长无标点的硬切。"""
    text = text.strip()
    if len(text) <= limit:
        return [text]
    sentences = re.split(r"(?<=[.!?。！？\n])\s*", text)
    chunks, buf = [], ""
    for sent in sentences:
        if not sent:
            continue
        if len(buf) + len(sent) + 1 <= limit:
            buf = f"{buf} {sent}".strip()
            continue
        if buf:
            chunks.append(buf)
        # 单句本身超限 → 硬切
        while len(sent) > limit:
            chunks.append(sent[:limit])
            sent = sent[limit:]
        buf = sent
    if buf:
        chunks.append(buf)
    return [c for c in chunks if c]


def _translate_chunk(chunk):
    """翻译单段。成功返回译文，失败返回 None。"""
    try:
        resp = requests.get(
            URL_TRANSLATE,
            params={"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": chunk},
            headers=HEADERS,
            timeout=TRANSLATE_TIMEOUT,
        )
    except requests.exceptions.RequestException:
        return None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
        segments = payload[0] or []
    except (ValueError, TypeError, IndexError, KeyError):
        return None
    parts = []
    for seg in segments:
        if isinstance(seg, list) and seg and isinstance(seg[0], str):
            parts.append(seg[0])
    text = "".join(parts).strip()
    return text or None


def translate_to_zh(text):
    """英文 → 中文。返回 (译文, 是否真的翻译了)。

    命中 SQLite 缓存直接返回；上游异常时返回原文并标记 False，绝不抛异常。
    """
    global _fail_until
    if not text:
        return text, False

    src = str(text).strip()
    if not src:
        return src, False

    # 已经是中文 / 没必要翻的短串
    if not is_mostly_english(src):
        return src, False

    key = _hash(src)
    try:
        cached = db.translation_get(key)
    except Exception:                                  # noqa: BLE001
        cached = None
    if cached:
        return cached, True

    # 刚失败过，冷却期内不再打上游（避免每条公告都等 6 秒超时）
    if time.time() < _fail_until:
        return src, False

    chunks = _split_chunks(src)
    out = []
    for chunk in chunks:
        zh = _translate_chunk(chunk)
        if zh is None:
            _fail_until = time.time() + _FAIL_COOLDOWN
            return src, False
        out.append(zh)
    result = " ".join(out).strip()
    if not result:
        _fail_until = time.time() + _FAIL_COOLDOWN
        return src, False

    try:
        db.translation_set(key, src, result)
    except Exception:                                  # noqa: BLE001
        pass                                           # 缓存写失败不影响本次返回
    return result, True


def translate_news(items):
    """给公告列表补 title_zh / contents_zh / is_translated。

    不改动原字段：title / contents 保留英文原文，前端做「查看原文/译文」切换。

    **并发翻译**：5 条公告 = 10 段文本，单次翻译固定 ~2 秒（Google 侧延迟，
    与本机无关），串行就是 20 秒白等。这里用 8 线程并发压到 ~4 秒。
    注意：这属于「用户手动点开的单游戏详情」路径，任务允许并发；
    采集轮次不走这里。
    """
    if not items:
        return items

    jobs = []
    for it in items:
        title = it.get("title") or ""
        contents = it.get("contents") or ""
        jobs.append(title if title and is_mostly_english(title) else None)
        jobs.append(contents if contents and is_mostly_english(contents) else None)

    # 去重后只翻真正需要翻的文本；同一段出现两次只请求一次
    pending = [t for t in jobs if t]
    unique = list(dict.fromkeys(pending))

    results = {}
    if unique:
        with ThreadPoolExecutor(max_workers=TRANSLATE_WORKERS,
                                thread_name_prefix="translate") as pool:
            for text, res in zip(unique, pool.map(translate_to_zh, unique)):
                results[text] = res

    for it in items:
        title = it.get("title") or ""
        contents = it.get("contents") or ""
        title_zh, t_done = results.get(title, (title, False)) if title else ("", False)
        contents_zh, c_done = (results.get(contents, (contents, False))
                               if contents else ("", False))
        it["title_zh"] = title_zh or title
        it["contents_zh"] = contents_zh or contents
        it["is_translated"] = bool(t_done or c_done)
    return items


if __name__ == "__main__":                             # 手动冒烟
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    samples = [
        "Black Myth: Wukong Winter Sale — 30% Off",
        "游戏更新公告：新增两个头目",
        "We have released a new patch that fixes several crash issues.",
    ]
    for s in samples:
        eng = is_mostly_english(s)
        zh, done = translate_to_zh(s) if eng else (s, False)
        print(f"[{ 'EN' if eng else 'ZH' }] {s}\n   -> {zh}  (translated={done})")