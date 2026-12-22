# -*- coding: utf-8 -*-
"""
steam-heat-radar / scheduler.py
===============================
「什么时候采」从代码里搬出来，变成 data/schedule.json 里的可配置项。

为什么调度必须可配置、且每天固定时刻：
    daily.py 的同时段对齐只有在**两天采样时段有重叠**时才判异动。默认的四档
    时刻（02:00 / 12:00 / 18:00 / 21:00）跨越了 Steam 的全球低谷到夜间黄金档，
    每天结构一致，日对比才成立。

到点判定为什么不能写 `now >= next_run`：
    next_run 的语义是「下一次」，到点那一刻它自己已经滚到下一档，条件永远不成立，
    定时采集会一次都不触发。正确做法是**回头看最近的已到点时刻**，看它是否落在
    容差窗口（10 分钟）内，再用 last_fired 去重（落盘，重启后依然有效）。

调度线程只负责「判定 + 回调」，不 import collector / server：
    采集入口由 server 注入（fire），本模块不碰采集逻辑，也不自己加锁 ——
    防重入的唯一入口是 server.start_collection 里那把非阻塞锁。
"""

import json
import os
import threading
import traceback
from datetime import datetime, timedelta

import db

SCHEDULE_PATH = os.path.join(db.DATA_DIR, "schedule.json")

# 默认四档：全球低谷（02）/ 亚洲午间（12）/ 欧洲下午·亚洲傍晚（18）/ 夜间黄金档（21）
DEFAULT_TIMES = ["02:00", "12:00", "18:00", "21:00"]

# 到点后允许多久之内仍可补触发。服务重启 / 容器重建会错过整点，
# 10 分钟窗口既不会漏采这一档，也不会在下午启动时把上午的时刻全补一遍。
TRIGGER_GRACE_MINUTES = 10

DEFAULTS = {
    "enabled": True,
    "mode": "daily",            # daily | interval
    "times": DEFAULT_TIMES,
    "interval_hours": 6,
    "last_fired": None,         # 'YYYY-MM-DD HH:MM'（东八区）
    "last_result": None,        # {'at', 'ok', 'slot', 'error'}
}

_lock = threading.Lock()


# ---------------------------------------------------------------- 读写配置

def _parse_times(raw):
    """把前端/文件里的时刻洗成合法 'HH:MM'，排序去重。

    非法项丢弃而不报错（一个手滑的 '25:00' 不该让整份配置失效），
    但没补零的 '9:05' 要接受 —— 手工 curl 时很常见。
    """
    out = []
    for item in raw or []:
        parts = str(item).strip().split(":")
        if len(parts) != 2:
            continue
        try:
            hh, mm = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        norm = f"{hh:02d}:{mm:02d}"
        if norm not in out:
            out.append(norm)
    return sorted(out)


def load():
    """读配置；文件不存在或损坏时回落到默认值（配置坏了不能连服务都起不来）。"""
    cfg = dict(DEFAULTS)
    cfg["times"] = list(DEFAULT_TIMES)
    if not os.path.exists(SCHEDULE_PATH):
        return cfg
    try:
        with open(SCHEDULE_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return cfg
    if not isinstance(saved, dict):
        return cfg
    if isinstance(saved.get("enabled"), bool):
        cfg["enabled"] = saved["enabled"]
    if saved.get("mode") in ("daily", "interval"):
        cfg["mode"] = saved["mode"]
    times = _parse_times(saved.get("times"))
    if times:
        cfg["times"] = times
    try:
        hours = float(saved.get("interval_hours"))
        if 0.5 <= hours <= 168:
            cfg["interval_hours"] = hours
    except (TypeError, ValueError):
        pass
    for key in ("last_fired", "last_result"):
        if saved.get(key) is not None:
            cfg[key] = saved[key]
    return cfg


def save(cfg):
    """原子写：先写临时文件再 replace，避免重启时读到半截 JSON。"""
    os.makedirs(db.DATA_DIR, exist_ok=True)
    tmp = SCHEDULE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, SCHEDULE_PATH)
    return cfg


def update(patch):
    """合并提交的字段，返回 (新配置, 被忽略的字段列表)。

    白名单式：多传一个字段不该悄悄改动行为；全非法的 times 保留原值而不是清空。
    """
    with _lock:
        cfg = load()
        ignored = []
        # 白名单之外的键也算无效字段：server.py 会把 ignored 回给前端提示，
        # 静默吞掉会让用户以为配置生效了。
        known = {"enabled", "mode", "times", "interval_hours"}
        ignored.extend(k for k in patch if k not in known)
        if "enabled" in patch:
            cfg["enabled"] = bool(patch["enabled"])
        if "mode" in patch:
            if patch["mode"] in ("daily", "interval"):
                cfg["mode"] = patch["mode"]
            else:
                ignored.append("mode")
        if "times" in patch:
            times = _parse_times(patch["times"])
            if times:
                cfg["times"] = times
            else:
                ignored.append("times")
        if "interval_hours" in patch:
            try:
                hours = float(patch["interval_hours"])
                if 0.5 <= hours <= 168:
                    cfg["interval_hours"] = hours
                else:
                    ignored.append("interval_hours")
            except (TypeError, ValueError):
                ignored.append("interval_hours")
        save(cfg)
        return cfg, ignored


# ---------------------------------------------------------------- 时刻计算

def _today_at(now, hhmm):
    hh, mm = hhmm.split(":")
    return now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)


def _slot_key(dt):
    """分钟粒度去重键（东八区）。"""
    return dt.strftime("%Y-%m-%d %H:%M")


def _now(now=None):
    """统一取东八区当前时间；调用方传进来的 now 也必须带时区（或按东八区补）。"""
    if now is None:
        return db.now_cn()
    if now.tzinfo is None:
        return now.replace(tzinfo=db.TZ_CN)
    return now.astimezone(db.TZ_CN)


def next_run(cfg, now=None):
    """下一次该采的时刻（东八区 aware datetime）。未启用返回 None。"""
    if not cfg.get("enabled"):
        return None
    now = _now(now)

    if cfg.get("mode") == "interval":
        last = cfg.get("last_fired")
        if not last:
            return now
        try:
            last_dt = datetime.strptime(last, "%Y-%m-%d %H:%M").replace(tzinfo=db.TZ_CN)
        except ValueError:
            return now
        return last_dt + timedelta(hours=float(cfg.get("interval_hours") or 6))

    times = cfg.get("times") or DEFAULT_TIMES
    for hhmm in times:
        candidate = _today_at(now, hhmm)
        if candidate > now:
            return candidate
    return _today_at(now, times[0]) + timedelta(days=1)


def due(cfg, now=None):
    """现在该采了吗？返回该触发的档位键 'YYYY-MM-DD HH:MM'，否则 None。

    逻辑：回看今天**已经到点**的最晚一档（今天还没到第一档时回看昨天最后一档），
    它必须在容差窗口内，且不等于 last_fired。
    """
    if not cfg.get("enabled"):
        return None
    now = _now(now)

    if cfg.get("mode") == "interval":
        last = cfg.get("last_fired")
        if not last:
            return _slot_key(now)
        try:
            last_dt = datetime.strptime(last, "%Y-%m-%d %H:%M").replace(tzinfo=db.TZ_CN)
        except ValueError:
            return _slot_key(now)
        interval = timedelta(hours=float(cfg.get("interval_hours") or 6))
        return _slot_key(now) if now >= last_dt + interval else None

    times = cfg.get("times") or DEFAULT_TIMES
    past = [_today_at(now, t) for t in times if _today_at(now, t) <= now]
    if past:
        slot = max(past)
    else:
        # 今天还没到第一档：若凌晨且昨天最后一档仍在容差内，应补这一次，
        # 否则跨零点的重启会整天不采。
        slot = _today_at(now, times[-1]) - timedelta(days=1)

    if now - slot > timedelta(minutes=TRIGGER_GRACE_MINUTES):
        return None
    key = _slot_key(slot)
    if cfg.get("last_fired") == key:
        return None
    return key


# ---------------------------------------------------------------- 调度线程

class Scheduler:
    """后台线程：每 tick 秒检查一次是否到点，到点调用注入的 fire(trigger=...)。

    fire 返回 False 表示「已有一轮采集在跑、本次跳过」（非阻塞锁的语义），
    调度照常记录 last_fired，不重试 —— 这一档确实已经尝试过。
    """

    def __init__(self, fire, tick_seconds=30):
        self.fire = fire
        self.tick = tick_seconds
        self._stop = threading.Event()
        self._thread = None
        self._fired_slot = None       # 进程内兜底：同一档绝不在一次运行里触发两次

    # ---- 生命周期
    def start(self):
        if self._thread and self._thread.is_alive():
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="steam-scheduler",
                                        daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=2.0):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def _run(self):
        while not self._stop.wait(self.tick):
            try:
                self.tick_once()
            except Exception:                     # noqa: BLE001
                # 调度线程绝不能因单次异常退出，否则「观察几天」会中途静默断掉
                traceback.print_exc()

    # ---- 单次检查（抽出来便于用假时间验证）
    def tick_once(self, now=None):
        cfg = load()
        slot = due(cfg, now)
        if not slot:
            return None
        if slot == self._fired_slot:
            return None
        self._fired_slot = slot

        accepted = self.fire(trigger=f"schedule:{slot}")
        with _lock:
            cfg = load()
            cfg["last_fired"] = slot
            cfg["last_result"] = {
                "at": db.now_iso(),
                "slot": slot,
                "ok": None if accepted is None else bool(accepted),
                "error": None if accepted else "已有一轮采集在进行，本次跳过",
            }
            save(cfg)
        return slot


def status(scheduler=None):
    """给前端 / GET /api/schedule 用的完整状态。"""
    cfg = load()
    now = db.now_cn()
    nxt = next_run(cfg, now)
    return {
        "config": cfg,
        "now": now.isoformat(timespec="seconds"),
        "next_run": nxt.isoformat(timespec="seconds") if nxt else None,
        "next_run_display": nxt.strftime("%m-%d %H:%M") if nxt else None,
        "grace_minutes": TRIGGER_GRACE_MINUTES,
        "running": bool(scheduler and scheduler.running),
    }