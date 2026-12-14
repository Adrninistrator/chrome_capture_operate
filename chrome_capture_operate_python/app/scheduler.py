"""定时执行脚本：任务持久化 + 秒级调度循环 + 执行日志。

任务两种触发方式（prompt 需求"定时执行脚本"节）：
- at（在指定时间执行）：每天 / 每个星期x / 每个月第x天 + 多个 时:分:秒
- interval（每隔一段时间执行）：从指定时间开始，每隔 N 秒执行一次；
  可指定星期x（可多选，不选=每天）与允许执行的时间段——全部时间段（默认）
  或多个 起止 时:分:秒 时间段（调度点落在任一允许星期且任一时间段内才
  执行；区间按自然日 00:00~24:00 理解，start<=end 为当天区间，
  start>end 视为跨零点区间）

任务保存在全局配置文件（global_conf.json key=schedules）；新增后默认启动；
暂停/恢复/删除/编辑只操作任务本身，不删除对应的 Python 脚本。

执行日志写到 log/scripts/{脚本所在子目录名}/{当前年份}/{脚本文件名}_{执行时间}.log，
每次执行生成单独的日志文件（stdout/stderr 逐行写入，含起止/退出码/耗时）。
执行日志按任务配置的保留天数（log_retention_days，默认 30 天）超期自动删除
（服务启动与每次执行完毕时清理，按文件修改时间判断）。

调度语义：每秒 tick 一次，计算每个启动中任务的"<= 当前时刻的最近一次调度点"，
若该点晚于上次已触发的调度点（last_fired）且落在允许时间段内则触发——错过
多个周期只补触发最近一个（服务重启不重复执行历史任务），编辑任务后
last_fired 重置为当前时刻，只有未来的调度点会触发。
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta

from . import globalconf
from .config import SCRIPT_LOG_DIR
from .executor import venv_python, validate_script_path

log = logging.getLogger("app.sched")

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 执行日志保留天数（任务级字段 log_retention_days，需求"定时执行脚本-
# 编辑-执行日志保留天数"）：默认 30 天，超过时删除对应的执行日志
DEFAULT_LOG_RETENTION_DAYS = 30
MAX_LOG_RETENTION_DAYS = 3650


def validate_log_retention_days(days):
    """校验执行日志保留天数；None/空串按默认值 30。

    返回 (天数, 错误)：合法时错误为 None；非法时天数为 None。
    """
    if days is None or days == "":
        return DEFAULT_LOG_RETENTION_DAYS, None
    try:
        d = int(days)
    except (TypeError, ValueError):
        return None, "执行日志保留天数需为 1~%d 的整数" % MAX_LOG_RETENTION_DAYS
    if d < 1 or d > MAX_LOG_RETENTION_DAYS:
        return None, "执行日志保留天数需为 1~%d 的整数" % MAX_LOG_RETENTION_DAYS
    return d, None


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def validate_schedule(sch):
    """校验 schedule 结构，返回错误信息（None 表示合法）。"""
    if not isinstance(sch, dict):
        return "定时配置不能为空"
    stype = sch.get("type")
    if stype == "at":
        mode = sch.get("mode")
        if mode not in ("daily", "weekly", "monthly"):
            return "指定时间执行的频率必须为 每天/每周/每月"
        if mode == "weekly":
            days = sch.get("weekdays") or []
            if not days or any(not isinstance(d, int) or d < 0 or d > 6
                               for d in days):
                return "每周执行需要选择星期几（周一~周日）"
        if mode == "monthly":
            days = sch.get("month_days") or []
            if not days or any(not isinstance(d, int) or d < 1 or d > 31
                               for d in days):
                return "每月执行需要指定 1~31 的日期"
        times = sch.get("times") or []
        if not times:
            return "至少指定一个执行时间（时:分:秒）"
        for t in times:
            if _parse_time(t) is None:
                return "执行时间格式需为 HH:MM:SS"
        return None
    if stype == "interval":
        if _parse(sch.get("start_at")) is None:
            return "开始时间格式需为 YYYY-MM-DD HH:MM:SS"
        try:
            iv = int(sch.get("interval_sec"))
        except (TypeError, ValueError):
            return "间隔时间必须为正整数秒"
        if iv <= 0:
            return "间隔时间必须为正整数秒"
        wd = sch.get("weekdays")
        if wd is not None:
            if not isinstance(wd, list) or any(
                    not isinstance(d, int) or d < 0 or d > 6 for d in wd):
                return "指定星期x执行的格式非法（0=周一 … 6=周日）"
        err = _validate_windows(sch)
        if err:
            return err
        return None
    return "定时方式必须为 指定时间执行 或 每隔一段时间执行"


def _validate_windows(sch):
    """校验允许执行的时间段（仅 interval 方式）。"""
    windows = sch.get("time_windows")
    if windows is None:
        return None  # 未配置 = 全部时间段
    if not isinstance(windows, list):
        return "允许执行的时间段格式非法"
    for w in windows:
        if not isinstance(w, dict):
            return "允许执行的时间段格式非法"
        if _parse_time(w.get("start")) is None \
                or _parse_time(w.get("end")) is None:
            return "时间段起止格式需为 HH:MM:SS"
    return None


def _parse_windows(sch):
    """时间段配置 -> [(start_time, end_time), ...]；None 表示全部时间段。"""
    windows = sch.get("time_windows")
    if windows is None:
        return None
    out = []
    for w in windows:
        s, e = _parse_time(w.get("start")), _parse_time(w.get("end"))
        if s and e:
            out.append((s, e))
    return out


def _parse_time(t):
    try:
        return datetime.strptime(t, "%H:%M:%S").time()
    except (TypeError, ValueError):
        return None


# ---------- interval 调度点计算（支持指定星期x + 允许时间段） ----------
# 调度点固定在 start_at + k*interval_sec；星期限制与时间段只决定该点是否
# 执行，不改变点序列本身。实现按“天”推进并用整数微秒计算，避免小间隔
# （如 1 秒）逐点遍历造成的大量循环。

def _interval_params(sch):
    """interval 配置 -> (start, interval_sec)；非法返回 (None, 0)。"""
    start = _parse(sch.get("start_at"))
    try:
        iv = int(sch.get("interval_sec"))
    except (TypeError, ValueError):
        iv = 0
    if start is None or iv <= 0:
        return None, 0
    return start, iv


def _interval_weekdays(sch):
    """指定星期x（0=周一）集合；未配置/空表示每天。"""
    wd = sch.get("weekdays")
    if not wd:
        return None
    return {d for d in wd if isinstance(d, int) and 0 <= d <= 6}


def _day_windows(day, windows):
    """某一天允许执行的时间区间列表 [(start_dt, end_dt)]（含端点）。

    windows 为 None 表示全天；跨零点区间按“当天 00:00~end”与
    “start~次日 00:00”两段展开（按时刻判断，窗口每天重复）。
    """
    midnight = datetime.combine(day, datetime.min.time())
    # 次日 00:00 属于下一天（星期限制按点所在日期判断），当天区间用它
    # 的前一微秒作为闭区间上界
    day_end = midnight + timedelta(days=1) - timedelta(microseconds=1)
    if windows is None:
        return [(midnight, day_end)]
    spans = []
    for s, e in windows:
        a = datetime.combine(day, s)
        b = datetime.combine(day, e)
        if s <= e:
            spans.append((a, b))
        else:
            spans.append((midnight, b))
            spans.append((a, day_end))
    spans.sort()
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _point_at_or_after(start, iv, t):
    """调度点序列中 >= t 的第一个点。"""
    if t <= start:
        return start
    delta_us = (t - start) // timedelta(microseconds=1)
    iv_us = iv * 1000000
    k = (delta_us + iv_us - 1) // iv_us
    return start + timedelta(seconds=k * iv)


def _point_at_or_before(start, iv, t):
    """调度点序列中 <= t 的最后一个点；t < start 返回 None。"""
    if t < start:
        return None
    delta_us = (t - start) // timedelta(microseconds=1)
    k = delta_us // (iv * 1000000)
    return start + timedelta(seconds=k * iv)


def _lookahead_days(iv):
    """按天推进的最大天数：星期限制 7 天一轮；超大间隔按间隔天数放宽。"""
    if iv < 86400:
        return 370
    return min(3700, iv // 86400 + 8)


def _next_interval_point(sch, now):
    """interval 的下一个调度点（> now）；受星期x与允许时间段限制。"""
    start, iv = _interval_params(sch)
    if start is None:
        return None
    first = _point_at_or_after(
        start, iv, now + timedelta(microseconds=1))
    weekdays = _interval_weekdays(sch)
    windows = _parse_windows(sch)
    day = first.date()
    for offset in range(_lookahead_days(iv)):
        d = day + timedelta(days=offset)
        if weekdays is not None and d.weekday() not in weekdays:
            continue
        for a, b in _day_windows(d, windows):
            t = max(a, first) if d == first.date() else a
            p = _point_at_or_after(start, iv, t)
            if p <= b:
                return p
    return None


def _latest_interval_point(sch, now):
    """interval 的最近一个调度点（<= now）；受星期x与允许时间段限制。"""
    start, iv = _interval_params(sch)
    if start is None or now < start:
        return None
    last = _point_at_or_before(start, iv, now)
    if last is None:
        return None
    weekdays = _interval_weekdays(sch)
    windows = _parse_windows(sch)
    day = last.date()
    for offset in range(_lookahead_days(iv)):
        d = day - timedelta(days=offset)
        if d < start.date():
            break
        if weekdays is not None and d.weekday() not in weekdays:
            continue
        for a, b in reversed(_day_windows(d, windows)):
            t = min(b, last) if d == last.date() else b
            p = _point_at_or_before(start, iv, t)
            if p is not None and p >= a:
                return p
    return None


def _day_matches(d, sch):
    mode = sch.get("mode")
    if mode == "weekly":
        return d.weekday() in (sch.get("weekdays") or [])
    if mode == "monthly":
        return d.day in (sch.get("month_days") or [])
    return True  # daily


def next_run(task, now):
    """计算任务的下次执行时刻；暂停或配置非法返回 None。"""
    if not task.get("enabled"):
        return None
    sch = task.get("schedule") or {}
    if sch.get("type") == "interval":
        return _next_interval_point(sch, now)
    times = sorted(sch.get("times") or [])
    if not times:
        return None
    # 最多向后找一年（monthly 最坏 62 天无命中，370 天足够）
    for offset in range(0, 370):
        d = now.date() + timedelta(days=offset)
        if not _day_matches(d, sch):
            continue
        for t in times:
            tm = _parse_time(t)
            if tm is None:
                continue
            dt = datetime.combine(d, tm)
            if dt > now:
                return dt
    return None


def latest_due(task, now):
    """<= now 的最近一次调度点（用于判断是否需要触发）；无则 None。

    interval 带时间段限制时：向前找最近一个落在允许时间段内的调度点——
    时间段外的调度点视为"不存在"（不触发也不推进 last_fired，等进入
    时间段后从窗口内的下一个点继续）。
    """
    sch = task.get("schedule") or {}
    if sch.get("type") == "interval":
        return _latest_interval_point(sch, now)
    times = sorted(sch.get("times") or [], reverse=True)
    if not times:
        return None
    # 向前找最近一个命中的调度日（含当天已过的时间点）
    for offset in range(0, 370):
        d = now.date() - timedelta(days=offset)
        if not _day_matches(d, sch):
            continue
        for t in times:
            tm = _parse_time(t)
            if tm is None:
                continue
            dt = datetime.combine(d, tm)
            if dt <= now:
                return dt
    return None


def describe_schedule(sch):
    """任务的定时方式描述（列表展示用）。"""
    if not isinstance(sch, dict):
        return ""
    if sch.get("type") == "interval":
        start = sch.get("start_at", "")
        desc = "从 %s 起，每隔 %s 执行一次" % (
            start, _fmt_interval(sch.get("interval_sec")))
        parts = []
        weekdays = _interval_weekdays(sch)
        if weekdays:
            parts.append("仅 " + "、".join(
                WEEKDAY_NAMES[d] for d in sorted(weekdays)))
        windows = sch.get("time_windows")
        if windows:
            parts.append("时间段 " + "、".join(
                "%s~%s" % (w.get("start"), w.get("end")) for w in windows))
        elif not weekdays:
            parts.append("全部时间段")
        if parts:
            desc += "（%s）" % "；".join(parts)
        return desc
    mode = sch.get("mode")
    times = "、".join(sch.get("times") or [])
    if mode == "weekly":
        days = "、".join(WEEKDAY_NAMES[d] for d in sorted(sch.get("weekdays") or []))
        return "每%s %s 执行" % (days or "?", times or "?")
    if mode == "monthly":
        days = "、".join("%d日" % d for d in sorted(sch.get("month_days") or []))
        return "每月%s %s 执行" % (days or "?", times or "?")
    return "每天 %s 执行" % (times or "?")


def _fmt_interval(sec):
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "?"
    if sec % 86400 == 0:
        return "%d 天" % (sec // 86400)
    if sec % 3600 == 0:
        return "%d 小时" % (sec // 3600)
    if sec % 60 == 0:
        return "%d 分钟" % (sec // 60)
    return "%d 秒" % sec


class Scheduler:
    """任务存储 + 调度循环。线程安全（读写锁），执行不阻塞 tick。

    任务保存在全局配置文件 global_conf.json 的 schedules key 中（prompt 需求
    "定时执行任务存储位置"），与脚本保存目录等全局参数同文件；conf_key
    可覆盖（测试隔离用）。
    """

    def __init__(self, config, conf_path=None, log_root=None,
                 conf_key=None):
        self.config = config
        self.conf_path = conf_path or globalconf.GLOBAL_CONF_PATH
        self.conf_key = conf_key or globalconf.KEY_SCHEDULES
        self.log_root = log_root or SCRIPT_LOG_DIR
        self.tasks = {}          # id -> task dict
        self.last_fired = {}     # id -> "YYYY-MM-DD HH:MM:SS"（最近触发的调度点）
        self._running = set()    # 正在执行的 task id
        self._results = {}       # id -> {last_run, last_result}
        self._lock = threading.Lock()
        self._loop_task = None
        self.load()

    # ---------- 持久化 ----------
    def _read_conf(self):
        """读取全局配置文件的 schedules 结构。"""
        try:
            with open(self.conf_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        sched = data.get(self.conf_key)
        return sched if isinstance(sched, dict) else {}

    def load(self):
        data = self._read_conf()
        with self._lock:
            self.tasks = {t["id"]: t for t in data.get("tasks", [])
                          if isinstance(t, dict) and t.get("id")}
            self.last_fired = {k: v for k, v in
                               (data.get("last_fired") or {}).items()
                               if k in self.tasks}
            self._results = {k: v for k, v in
                             (data.get("results") or {}).items()
                             if k in self.tasks}
        # 服务启动时清理各任务超期执行日志（暂停的任务也能被清理；
        # load 仅在 __init__ 调用一次，无重复开销）
        for task in list(self.tasks.values()):
            try:
                self._cleanup_old_logs(task)
            except Exception as e:
                log.warning("启动清理执行日志失败（任务 %s）: %s",
                            task.get("id"), e)

    def save(self):
        with self._lock:
            data = {"tasks": list(self.tasks.values()),
                    "last_fired": dict(self.last_fired),
                    "results": self._results}
        try:
            with globalconf._lock:  # 与标量配置写入共用一把文件锁
                all_conf = globalconf._read_all(self.conf_path)
                all_conf[self.conf_key] = data
                globalconf._write_all(self.conf_path, all_conf)
        except OSError as e:
            log.error("保存定时任务失败: %s", e)

    # ---------- 任务管理 ----------
    def list_tasks(self, now=None):
        """任务列表（含运行状态/下次执行/最近执行结果）。"""
        now = now or datetime.now()
        with self._lock:
            ids = list(self.tasks.keys())
        out = []
        for tid in ids:
            with self._lock:
                t = dict(self.tasks.get(tid) or {})
                t["running"] = tid in self._running
                t["next_run"] = (_fmt(next_run(t, now))
                                 if t.get("enabled") else "")
                res = self._results.get(tid) or {}
                if not res:
                    res = self._result_from_log(t)
                t.update(res)
            out.append(t)
        return out

    def _result_from_log(self, task):
        """内存里没有执行结果时（服务重启后），从最新一次执行日志末尾解析 exit 码。

        说明：需求「上次执行失败时在页面显示执行按钮」需要在重启后依然生效，
        而 _results 只在内存里，所以这里用一个轻量兜底。
        """
        try:
            script = str(task.get("script_path") or "")
            subdir = os.path.basename(os.path.dirname(os.path.abspath(script)))
            root = os.path.join(self.log_root, subdir)
            if not os.path.isdir(root):
                return {}
            newest, newest_mtime = "", 0.0
            for dirpath, _dirs, names in os.walk(root):
                for n in names:
                    if not n.endswith(".log"):
                        continue
                    p = os.path.join(dirpath, n)
                    try:
                        mtime = os.path.getmtime(p)
                    except OSError:
                        continue
                    if mtime > newest_mtime:
                        newest, newest_mtime = p, mtime
            if not newest:
                return {}
            with open(newest, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - 4096))
                tail = f.read().decode("utf-8", "replace")
            last = None
            for last in re.finditer(r"\[结束: [^\]]+\] \[exit=(-?\d+)\]", tail):
                pass
            if last is None:
                return {}
            code = int(last.group(1))
            return {
                "last_run": _fmt(datetime.fromtimestamp(newest_mtime)),
                "last_result": "success" if code == 0 else "failed",
            }
        except Exception:
            return {}

    def run_now(self, tid):
        """人工手动触发一次（页面「执行」按钮）。返回 (ok, err)。

        只对已存在的任务生效；正在执行时拒绝，避免同一任务重叠执行。
        """
        with self._lock:
            task = self.tasks.get(tid)
            if not task:
                return False, "任务不存在"
            if tid in self._running:
                return False, "该任务正在执行中，请稍后再试"
            self._running.add(tid)
            snap = dict(task)
        log.info("定时任务人工触发: %s 脚本=%s", snap.get("name") or tid,
                 snap.get("script_path"))
        asyncio.create_task(self._fire_wrapped(tid, snap, datetime.now()))
        return True, ""

    def add(self, script_path, schedule, log_retention_days=None):
        err = validate_schedule(schedule)
        if err:
            return None, err
        p = validate_script_path(script_path)
        if not p:
            return None, "脚本不存在或不在允许的脚本目录内"
        days, err = validate_log_retention_days(log_retention_days)
        if err:
            return None, err
        task = {"id": uuid.uuid4().hex[:8],
                "script_path": p,
                "schedule": schedule,
                "log_retention_days": days,   # 执行日志保留天数（默认30）
                "enabled": True,   # 新增后默认启动
                "created_at": _fmt(datetime.now())}
        now = _fmt(datetime.now())
        with self._lock:
            self.tasks[task["id"]] = task
            # 新任务从当前时刻起算，只有未来的调度点触发（不补跑历史）
            self.last_fired[task["id"]] = now
        self.save()
        return task, None

    def update(self, tid, script_path, schedule, log_retention_days=None):
        with self._lock:
            task = self.tasks.get(tid)
        if not task:
            return None, "任务不存在"
        err = validate_schedule(schedule)
        if err:
            return None, err
        p = validate_script_path(script_path)
        if not p:
            return None, "脚本不存在或不在允许的脚本目录内"
        # 保留天数：显式传值则更新校验后的值；未传（None）保持任务原值
        # （旧任务无该字段时按默认值 30 落地）
        if log_retention_days is None:
            days = task.get("log_retention_days",
                            DEFAULT_LOG_RETENTION_DAYS)
        else:
            days, err = validate_log_retention_days(log_retention_days)
            if err:
                return None, err
        now = _fmt(datetime.now())
        with self._lock:
            task["script_path"] = p
            task["schedule"] = schedule
            task["log_retention_days"] = days
            # 编辑后重置触发基准：只触发未来的调度点
            self.last_fired[tid] = now
        self.save()
        return task, None

    # ---------- 执行日志保留天数（超期清理） ----------
    def _cleanup_old_logs(self, task):
        """删除该任务超过保留天数的执行日志（需求：执行日志保留天数）。

        按日志文件修改时间判断（日志写入完成于执行结束时刻，语义即
        "日志生成时间"）；保留天数非法/缺失按默认 30。仅扫描本任务
        脚本对应的 log/scripts/{子目录}/ 目录。返回删除的文件数。
        调用时机：服务启动（load）与每次执行完毕（_fire）。
        """
        try:
            days = int(task.get("log_retention_days")
                       or DEFAULT_LOG_RETENTION_DAYS)
        except (TypeError, ValueError):
            days = DEFAULT_LOG_RETENTION_DAYS
        if days < 1:
            return 0
        cutoff = time.time() - days * 86400
        subdir = os.path.basename(os.path.dirname(
            os.path.abspath(task["script_path"])))
        root = os.path.join(self.log_root, subdir)
        if not os.path.isdir(root):
            return 0
        removed = 0
        for year in os.listdir(root):
            ydir = os.path.join(root, year)
            if not os.path.isdir(ydir):
                continue
            for name in os.listdir(ydir):
                if not name.endswith(".log"):
                    continue
                fp = os.path.join(ydir, name)
                try:
                    if os.path.getmtime(fp) < cutoff:
                        os.remove(fp)
                        removed += 1
                except OSError:
                    continue
        if removed:
            log.info("定时任务 %s 清理超期执行日志（保留%d天）: 删除 %d 个",
                     task.get("id"), days, removed)
        return removed

    def delete(self, tid):
        with self._lock:
            if tid not in self.tasks:
                return False
            del self.tasks[tid]
            self.last_fired.pop(tid, None)
            self._results.pop(tid, None)
        self.save()
        return True

    def pause(self, tid):
        with self._lock:
            task = self.tasks.get(tid)
            if not task:
                return None, "任务不存在"
            task["enabled"] = False
        self.save()
        return task, None

    def resume(self, tid):
        with self._lock:
            task = self.tasks.get(tid)
            if not task:
                return None, "任务不存在"
            task["enabled"] = True
            # 恢复时以当前时刻为基准，避免立即补跑暂停期间错过的调度点
            self.last_fired[tid] = _fmt(datetime.now())
        self.save()
        return task, None

    # ---------- 调度循环 ----------
    async def run_loop(self):
        while True:
            try:
                await self.tick()
            except Exception as e:  # 单次异常不终止循环
                log.exception("定时调度 tick 异常: %s", e)
            await asyncio.sleep(1)

    async def tick(self, now=None):
        now = now or datetime.now()
        with self._lock:
            due = [(tid, dict(t)) for tid, t in self.tasks.items()
                   if t.get("enabled") and tid not in self._running]
        for tid, task in due:
            point = latest_due(task, now)
            if point is None:
                continue
            with self._lock:
                last = _parse(self.last_fired.get(tid))
            if last is not None and point <= last:
                continue
            with self._lock:
                if tid in self._running:
                    continue
                self._running.add(tid)
                self.last_fired[tid] = _fmt(point)
            # 后台执行不阻塞调度循环（长脚本运行期间其他任务照常触发）
            asyncio.create_task(self._fire_wrapped(tid, task, point))

    async def _fire_wrapped(self, tid, task, point):
        try:
            await self._fire(tid, task, point)
        except Exception as e:
            log.exception("定时任务 %s 执行异常: %s", tid, e)
            self._set_result(tid, time.time(), "error")
        finally:
            with self._lock:
                self._running.discard(tid)
                # 执行期间已过去的调度点不再补触发（上一次未结束则跳过）
                self.last_fired[tid] = _fmt(datetime.now())
            self.save()

    # ---------- 执行 ----------
    def log_path(self, script_path, when):
        """log/scripts/{子目录名}/{年份}/{脚本文件名}_{执行时间}.log"""
        subdir = os.path.basename(os.path.dirname(os.path.abspath(script_path)))
        stem = os.path.splitext(os.path.basename(script_path))[0]
        name = "%s_%s.log" % (stem, when.strftime("%Y%m%d_%H%M%S"))
        return os.path.join(self.log_root, subdir, str(when.year), name)

    def _timeout(self):
        try:
            return int(self.config.get("exec_timeout_sec", 300))
        except (TypeError, ValueError):
            return 300

    async def _fire(self, tid, task, point):
        script = task["script_path"]
        log_path = self.log_path(script, datetime.now())
        started = time.time()
        # prompt 需求 执行日志要求：触发定时执行时在主日志中打印
        # （任务名/脚本路径/独立日志文件路径）
        log.info("定时任务触发: %s 脚本=%s 日志=%s",
                 task.get("name") or tid, script, log_path)
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
        except OSError as e:
            log.error("创建日志目录失败 %s: %s", log_path, e)
            self._set_result(tid, started, "error")
            return

        def w(line):
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

        w("[任务 %s] 脚本: %s" % (tid, script))
        w("[触发时刻: %s] [开始执行: %s]" % (_fmt(point), _fmt(datetime.now())))
        p = validate_script_path(script)
        if not p:
            w("[错误] 脚本不存在或不在允许的脚本目录内，跳过执行")
            log.warning("定时任务 %s 脚本失效: %s", tid, script)
            self._set_result(tid, started, "error")
            return
        # UTF-8 输出 + 屏蔽告警（InsecureRequestWarning 等，见 executor._run）
        env = dict(os.environ, PYTHONIOENCODING="utf-8",
                   PYTHONWARNINGS="ignore")
        try:
            proc = await asyncio.create_subprocess_exec(
                venv_python(), "-u", p,
                cwd=os.path.dirname(p), env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # 同 executor：pythonw 父进程执行 console 程序时
                # 防止弹出控制台黑框（输出仍走管道）
                creationflags=subprocess.CREATE_NO_WINDOW)
        except Exception as e:
            w("[错误] 启动失败: %s" % e)
            self._set_result(tid, started, "error")
            return

        async def drain(stream, prefix):
            while True:
                line = await stream.readline()
                if not line:
                    break
                w(prefix + line.decode("utf-8", "replace").rstrip("\n"))

        readers = asyncio.gather(drain(proc.stdout, ""),
                                 drain(proc.stderr, "[stderr] "))
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout=self._timeout())
        except asyncio.TimeoutError:
            timed_out = True
            # 无人值守场景：超时即终止进程，避免僵尸进程堆积
            proc.kill()
            await proc.wait()
            w("[超时] 执行超过 %d 秒，已终止进程" % self._timeout())
        await readers
        elapsed = int((time.time() - started) * 1000)
        w("[结束: %s] [exit=%s] [耗时 %dms]" % (
            _fmt(datetime.now()), proc.returncode, elapsed))
        if timed_out:
            result = "timeout"
        elif proc.returncode == 0:
            result = "success"
        else:
            result = "failed"
        log.info("定时任务 %s 执行完成: %s result=%s exit=%s 耗时%dms",
                 tid, script, result, proc.returncode, elapsed)
        self._set_result(tid, started, result)
        # 执行完毕清理该任务超期的执行日志（执行日志保留天数，需求）
        try:
            self._cleanup_old_logs(task)
        except Exception as e:
            log.warning("清理执行日志失败（任务 %s）: %s", tid, e)

    def _set_result(self, tid, started_ts, result):
        with self._lock:
            self._results[tid] = {
                "last_run": _fmt(datetime.now()),
                "elapsed_ms": int((time.time() - started_ts) * 1000),
                "last_result": result,
            }

    # ---------- 日志查询 ----------
    def list_logs(self, subdir, date=None):
        """列出某脚本子目录的全部执行日志（按日期可选过滤，新在前）。

        date: "YYYY-MM-DD"，按文件名中的执行时间戳过滤。
        """
        import re
        out = []
        root = os.path.join(self.log_root, subdir)
        if not os.path.isdir(root):
            return out
        for year in os.listdir(root):
            ydir = os.path.join(root, year)
            if not os.path.isdir(ydir):
                continue
            try:
                names = os.listdir(ydir)
            except OSError:
                continue
            for name in names:
                if not name.endswith(".log"):
                    continue
                # {脚本名}_{YYYYMMDD_HHMMSS}.log：取最后一段时间戳
                m = re.search(r"_(\d{8}_\d{6})\.log$", name)
                if not m:
                    continue
                if date and not m.group(1).startswith(
                        date.replace("-", "")):
                    continue
                fp = os.path.join(ydir, name)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                out.append({"name": name, "path": fp,
                            "time": m.group(1), "year": year,
                            "size": st.st_size,
                            "mtime": time.strftime(
                                "%Y-%m-%d %H:%M:%S",
                                time.localtime(st.st_mtime))})
        out.sort(key=lambda x: x["time"], reverse=True)
        return out
