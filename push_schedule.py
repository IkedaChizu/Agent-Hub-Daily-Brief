"""自动推送的纯函数辅助：解析时间、目标去重、计算当前应触发的时间点。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Iterable

DEFAULT_PUSH_TIMES = ("16:05",)
_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def parse_push_times(values: Any) -> list[str]:
    """把配置中的时间列表规范化为 HH:MM，去重并排序。

    支持 list/tuple/set，也允许 WebUI 以逗号、空格或换行分隔的字符串。
    非法时间会被忽略。
    """

    if values is None:
        return []
    if isinstance(values, str):
        raw_values: Iterable[Any] = re.split(r"[,，\s]+", values)
    elif isinstance(values, (list, tuple, set)):
        raw_values = values
    else:
        return []

    result: set[str] = set()
    for value in raw_values:
        if not isinstance(value, str):
            continue
        match = _TIME_RE.fullmatch(value)
        if not match:
            continue
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour < 24 and 0 <= minute < 60:
            result.add(f"{hour:02d}:{minute:02d}")
    return sorted(result)


def normalize_targets(values: Any) -> list[str]:
    """去重并清理 unified_msg_origin 目标列表。"""

    if values is None:
        return []
    if isinstance(values, str):
        raw_values: Iterable[Any] = [values]
    elif isinstance(values, (list, tuple, set)):
        raw_values = values
    else:
        return []

    targets: list[str] = []
    for value in raw_values:
        if not isinstance(value, str):
            continue
        target = value.strip()
        if target and target not in targets:
            targets.append(target)
    return targets


def due_push_slots(
    times: list[str],
    now: datetime,
    sent_times: Iterable[str] | None = None,
    grace_minutes: int = 10,
) -> list[str]:
    """返回当前应触发且今天尚未推送的时间点。

    只有 ``定时点 <= now < 定时点 + grace_minutes`` 才会触发，用于吸收调度循环
    的时间误差，也允许 AstrBot 在定时点后短时间内启动时补发。已经推送过的
    时间点不会重复返回。
    """

    sent = set(sent_times or [])
    grace = timedelta(minutes=max(1, int(grace_minutes)))
    due: list[str] = []
    for time_text in times:
        if time_text in sent:
            continue
        parsed = _parse_time(time_text)
        if parsed is None:
            continue
        hour, minute = parsed
        scheduled = now.replace(
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0,
        )
        if scheduled <= now < scheduled + grace:
            due.append(time_text)
    return due


def _parse_time(value: str) -> tuple[int, int] | None:
    match = _TIME_RE.fullmatch(value)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return hour, minute
