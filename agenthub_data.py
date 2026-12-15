"""Agent Hub 数据获取与视图模型构建。

本模块不依赖 AstrBot，便于单独测试。网络数据来自 agenthub.fans 的公开静态 JSON：
- /static/shell_summary.json：当前恶化副本、征用商人补给箱、原型示意图
- /assets/loot/owned/world-drops.json：每日轮换时间与 weekly.missions 回退
- /assets/tasks/manhunt.json：当前赛季猎捕阶段、目标与活动日程
"""

from __future__ import annotations

import asyncio
import base64
import html
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

TZ = timezone(timedelta(hours=8))
SCHEDULE_HOUR = 16
SOURCE_LABEL = "agenthub.fans"
WORLD_DROPS_PATH = "/assets/loot/owned/world-drops.json"
MANHUNT_PATH = "/assets/tasks/manhunt.json"
SHELL_SUMMARY_PATH = "/static/shell_summary.json"

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ICON_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ICON_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")


class AgentHubDataError(RuntimeError):
    """数据获取或校验失败。"""


@dataclass(slots=True)
class FetchResult:
    """一次数据获取的结果。stale=True 表示回退到了上一次成功的缓存。"""

    data: dict[str, Any]
    stale: bool = False
    error: str = ""


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _html(value: Any) -> str:
    """转义为可以安全放进 HTML 文本节点的内容。

    官方文转图服务使用 Jinja2 SandboxedEnvironment（默认不自动转义），因此在这里统一转义。
    """

    return html.escape(_as_text(value), quote=False)


def _bilingual(value: Any, locale: str = "zh") -> str:
    """从 {"zh": "...", "en": "..."} 中取文本，缺失时回退到另一种语言。"""

    if isinstance(value, dict):
        return _as_text(value.get(locale)) or _as_text(value.get("en")) or _as_text(
            value.get("zh")
        )
    return _as_text(value)


def parse_datetime(value: Any) -> datetime | None:
    """解析 ISO/日期字符串并转换到 UTC+8。"""

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            if _DATE_RE.fullmatch(text[:10]):
                try:
                    parsed = datetime.strptime(text[:10], "%Y-%m-%d")
                except ValueError:
                    return None
            else:
                return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ)


def schedule_bounds(schedule: Any) -> tuple[datetime, datetime] | None:
    """解析猎捕排期。排期日期按北京时间 16:00 切换，结束时间不包含在内。"""

    if not isinstance(schedule, dict):
        return None
    start_text = _as_text(schedule.get("start"))
    end_text = _as_text(schedule.get("end"))
    if not _DATE_RE.fullmatch(start_text) or not _DATE_RE.fullmatch(end_text):
        return None
    if start_text >= end_text:
        return None
    try:
        start = datetime.strptime(start_text, "%Y-%m-%d").replace(
            hour=SCHEDULE_HOUR, tzinfo=TZ
        )
        end = datetime.strptime(end_text, "%Y-%m-%d").replace(
            hour=SCHEDULE_HOUR, tzinfo=TZ
        )
    except ValueError:
        return None
    return start, end


def schedule_status(schedule: Any, now: datetime) -> tuple[str, datetime, datetime | None]:
    """返回 (状态, 开始时间, 结束时间)。

    状态为 active / upcoming / ended / unknown，和 Agent Hub 网页的判断保持一致：
    开始时刻 <= now < 结束时刻 为进行中。
    """

    bounds = schedule_bounds(schedule)
    if bounds is None:
        return "unknown", now, None
    start, end = bounds
    if now < start:
        return "upcoming", start, end
    if now >= end:
        return "ended", start, end
    return "active", start, end


def _weekday(dt: datetime) -> str:
    return _WEEKDAYS[dt.weekday()]


def _fmt_date(dt: datetime, with_year: bool = False) -> str:
    if with_year:
        return f"{dt.year}年{dt.month}月{dt.day}日"
    return f"{dt.month}月{dt.day}日"


def _fmt_short(dt: datetime | None) -> str:
    if dt is None:
        return "时间待定"
    return f"{dt.month}月{dt.day}日 {dt:%H:%M}"


def _fmt_full(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def _fmt_range(start: datetime | None, end: datetime | None) -> str:
    if start is None or end is None:
        return "时间待定"
    if start.year != end.year:
        return f"{start.year}年{start.month}月{start.day}日 {start:%H:%M} — {end.year}年{end.month}月{end.day}日 {end:%H:%M}"
    return f"{start.month}月{start.day}日 {start:%H:%M} — {end.month}月{end.day}日 {end:%H:%M}"


def _duration(delta: timedelta) -> str:
    total_minutes = max(1, int(delta.total_seconds() // 60))
    days, rest = divmod(total_minutes, 1440)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分钟"
    return f"{minutes} 分钟"


def _remaining_label(end: datetime, now: datetime) -> str:
    if end <= now:
        return "已结束"
    return f"还剩 {_duration(end - now)}"


def _until_label(start: datetime, now: datetime, action: str = "后开始") -> str:
    if start <= now:
        return "即将开始"
    return f"{_duration(start - now)}{action}"


def loot_accent(category_zh: str, category_en: str = "") -> str:
    """把掉落分类映射为模板使用的颜色类。"""

    zh = _as_text(category_zh)
    en = _as_text(category_en).lower()
    if "奇特" in zh or en == "exotic":
        return "loot-exotic"
    if "武器" in zh or "weapon" in en:
        return "loot-weapon"
    if "品牌" in zh or "brand" in en:
        return "loot-brand"
    if "装备组" in zh or "gear set" in en:
        return "loot-set"
    if "部位" in zh or "gear slot" in en:
        return "loot-slot"
    if "插件" in zh or "mod" in en:
        return "loot-mod"
    return "loot-other"


def _to_webp(path: str) -> str:
    """站点的图标同时提供 png/webp，统一使用体积更小的 webp。"""

    directory, _, filename = path.rpartition("/")
    if "." in filename:
        filename = filename.rsplit(".", 1)[0] + ".webp"
    else:
        filename += ".webp"
    return f"{directory}/{filename}" if directory else filename


def _loot_icon_path(icon_value: Any) -> str:
    """把 shell_summary.loot.icons 的相对路径转换成站点根路径。"""

    raw = _as_text(icon_value)
    if not raw:
        return ""
    raw = raw.lstrip("/")
    if raw.startswith("assets/db/img/"):
        raw = raw[len("assets/db/img/") :]
    if not raw or ".." in raw.split("/") or not _ICON_PATH_RE.fullmatch(raw):
        return ""
    return "/assets/db/img/" + _to_webp(raw)


def _control_icon_path(icon_name: Any) -> str:
    name = _as_text(icon_name)
    if not name or not _ICON_NAME_RE.fullmatch(name):
        return ""
    return f"/assets/img/navigation/controls/{name}.webp"


def _objective_kind_label(kind: str) -> str:
    labels = {
        "ActivityKill": "击杀",
        "ActivityLivingWorldEncounter": "开放世界遭遇",
        "ActivityMission": "任务",
        "ActivityHVTBounty": "悬赏",
        "ActivitySellItem": "出售",
        "DonationControlPointResources": "捐献",
        "ActivityDarkZoneExtraction": "暗区撤离",
        "ActivityDarkZoneActivity": "暗区活动",
        "RetaliationComplete": "报复行动",
    }
    return labels.get(kind, kind or "目标")


def _escalation_item_view(
    mission: str,
    loot_name: str,
    category: str,
    category_en: str = "",
    mission_code: str = "",
    icon_path: str = "",
) -> dict[str, Any]:
    return {
        "code": _html(mission_code or "副本"),
        "mission": _html(mission or "未知副本"),
        "loot": _html(loot_name or "未知掉落"),
        "category": _html(category or "掉落"),
        "accent": loot_accent(category, category_en),
        "icon_path": icon_path,
    }


def _shell_escalation_views(loot: Any) -> list[dict[str, Any]]:
    """读取 Home 页“当前恶化掉落”（当前轮换的 5 个恶化副本）。"""

    if not isinstance(loot, dict) or not isinstance(loot.get("current"), list):
        return []
    icons = loot.get("icons") if isinstance(loot.get("icons"), dict) else {}
    views: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in loot["current"]:
        if not isinstance(item, dict):
            continue
        mission = (
            _as_text(item.get("mission"))
            or _as_text(item.get("mission_zh"))
            or _as_text(item.get("mission_en"))
        )
        loot_name = (
            _as_text(item.get("loot"))
            or _as_text(item.get("loot_zh"))
            or _as_text(item.get("loot_en"))
        )
        category = (
            _as_text(item.get("category"))
            or _as_text(item.get("category_zh"))
        )
        key = (mission, loot_name)
        if key in seen:
            continue
        seen.add(key)
        views.append(
            _escalation_item_view(
                mission=mission,
                loot_name=loot_name,
                category=category,
                category_en=_as_text(item.get("category_en")),
                mission_code=_as_text(item.get("mission_code")),
                icon_path=_loot_icon_path(icons.get(loot_name)),
            )
        )
    return views


def _world_weekly_escalation_views(world: Any) -> list[dict[str, Any]]:
    """没有 shell_summary 时，用 world-drops 的 weekly.missions 作为恶化副本回退。"""

    if not isinstance(world, dict):
        return []
    weekly = world.get("weekly") if isinstance(world.get("weekly"), dict) else {}
    missions = weekly.get("missions") if isinstance(weekly.get("missions"), list) else []
    views: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in missions:
        if not isinstance(entry, dict):
            continue
        loot = entry.get("loot") if isinstance(entry.get("loot"), dict) else {}
        mission = _as_text(entry.get("name_zh")) or _as_text(entry.get("name_en"))
        loot_name = _as_text(loot.get("name_zh")) or _as_text(loot.get("name_en"))
        category = (
            _as_text(loot.get("category_zh")) or _as_text(loot.get("category_en"))
        )
        key = (mission, loot_name)
        if key in seen:
            continue
        seen.add(key)
        views.append(
            _escalation_item_view(
                mission=mission,
                loot_name=loot_name,
                category=category,
                category_en=_as_text(loot.get("category_en")),
            )
        )
    return views


def _latest_vendor_date(loot: Any) -> str:
    if not isinstance(loot, dict) or not isinstance(loot.get("vendor"), list):
        return ""
    dates = {
        _as_text(entry[0])
        for entry in loot["vendor"]
        if isinstance(entry, list) and len(entry) >= 3 and _DATE_RE.fullmatch(_as_text(entry[0]))
    }
    return max(dates) if dates else ""


def _latest_schematic_date(loot: Any) -> str:
    if not isinstance(loot, dict):
        return ""
    caches = loot.get("schematic_caches")
    if not isinstance(caches, dict):
        return ""
    dates = {key for key in caches if _DATE_RE.fullmatch(_as_text(key))}
    return max(dates) if dates else ""


def _vendor_crate_views(loot: Any, snapshot_date: str) -> list[dict[str, Any]]:
    if not isinstance(loot, dict) or not isinstance(loot.get("vendor"), list):
        return []
    icons = loot.get("icons") if isinstance(loot.get("icons"), dict) else {}
    target_date = snapshot_date or _latest_vendor_date(loot)
    views: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in loot["vendor"]:
        if not isinstance(entry, list) or len(entry) < 3:
            continue
        date, kind, item_name = (_as_text(entry[index]) for index in range(3))
        if target_date and date != target_date:
            continue
        key = (kind, item_name)
        if key in seen:
            continue
        seen.add(key)
        if "武器" in kind:
            kind_key = "weapon"
        elif "装备" in kind:
            kind_key = "gear"
        else:
            kind_key = "other"
        views.append(
            {
                "kind": _html(kind or "补给箱"),
                "kind_key": kind_key,
                "item": _html(item_name or "未知物品"),
                "icon_path": _loot_icon_path(icons.get(item_name)),
            }
        )
    return views


def _schematic_views(loot: Any, snapshot_date: str) -> list[dict[str, Any]]:
    if not isinstance(loot, dict):
        return []
    caches = loot.get("schematic_caches")
    if not isinstance(caches, dict):
        return []
    catalog = loot.get("schematic_catalog")
    if not isinstance(catalog, dict):
        catalog = {}
    target_date = snapshot_date or _latest_schematic_date(loot)
    current = caches.get(target_date)
    if not isinstance(current, dict):
        return []

    views: list[dict[str, Any]] = []
    groups = (
        ("talent", "原型天赋方案"),
        ("attribute", "原型属性方案"),
    )
    for kind_key, group_label in groups:
        raw_names = current.get(kind_key)
        if not isinstance(raw_names, list):
            continue
        for raw_name in raw_names:
            key = _as_text(raw_name)
            entry = catalog.get(key) if isinstance(catalog, dict) else None
            if isinstance(entry, dict):
                name = _bilingual(entry.get("name")) or key
                raw_image = _as_text(entry.get("image"))
                icon_data_uri = (
                    raw_image if raw_image.startswith("data:image/") else ""
                )
                icon_path = (
                    ""
                    if icon_data_uri
                    else _control_icon_path(entry.get("icon"))
                )
            else:
                name = key
                icon_data_uri = ""
                icon_path = ""
            views.append(
                {
                    "kind_key": kind_key,
                    "group_label": _html(group_label),
                    "name": _html(name),
                    "icon_path": icon_path,
                    "icon_data_uri": icon_data_uri,
                }
            )
    return views


def _event_kind(event: dict[str, Any]) -> tuple[str, str]:
    kind = _as_text(event.get("kind"))
    code = _as_text(event.get("code"))
    if kind == "global":
        return "global", "全局事件"
    if "ResourceMultiplier" in code:
        return "resource", "资源加成"
    return "bonus", "限时增益"


def _event_view(
    event: dict[str, Any],
    status: str,
    start: datetime,
    end: datetime,
    now: datetime,
) -> dict[str, Any]:
    kind_key, kind_label = _event_kind(event)
    return {
        "kind_key": kind_key,
        "kind_label": kind_label,
        "name": _html(_bilingual(event.get("name")) or "未命名活动"),
        "brief": _html(_bilingual(event.get("brief"))),
        "schedule_label": _html(_fmt_range(start, end)),
        "start_label": _html(_fmt_short(start)),
        "end_label": _html(_fmt_short(end)),
        "status_key": status,
        "status_label": "进行中" if status == "active" else "即将开始",
        "countdown_label": _html(
            _remaining_label(end, now) if status == "active" else _until_label(start, now)
        ),
    }


def build_event_views(events: Any, now: datetime) -> tuple[list[dict], list[dict]]:
    """筛选出进行中和即将开始的活动。忽略“敬请关注”占位项。"""

    active_rows: list[tuple[datetime, dict]] = []
    upcoming_rows: list[tuple[datetime, dict]] = []
    if not isinstance(events, list):
        return [], []

    for event in events:
        if not isinstance(event, dict):
            continue
        code = _as_text(event.get("code"))
        if "ComingSoon_Placeholder" in code:
            continue
        status, start, end = schedule_status(event.get("schedule"), now)
        if status not in {"active", "upcoming"} or end is None:
            continue
        view = _event_view(event, status, start, end, now)
        if status == "active":
            active_rows.append((end, view))
        else:
            upcoming_rows.append((start, view))

    active_rows.sort(key=lambda item: item[0])
    upcoming_rows.sort(key=lambda item: item[0])
    return [item[1] for item in active_rows], [item[1] for item in upcoming_rows]


def _weeks(manhunt: Any) -> list[dict[str, Any]]:
    if not isinstance(manhunt, dict):
        return []
    raw = manhunt.get("weeks")
    if not isinstance(raw, list):
        return []
    weeks = [item for item in raw if isinstance(item, dict)]
    weeks.sort(key=_week_number)
    return weeks


def _week_number(week: dict[str, Any]) -> int:
    try:
        return int(week.get("no"))
    except (TypeError, ValueError):
        return 0


def _objective_view(objective: Any) -> dict[str, Any] | None:
    if not isinstance(objective, dict):
        return None
    kind = _as_text(objective.get("kind"))
    title = (
        _bilingual(objective.get("after"))
        or _as_text(objective.get("label"))
        or "目标"
    )
    before = _bilingual(objective.get("before"))
    try:
        amount = int(objective.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 0

    zones: list[str] = []
    raw_zones = objective.get("zones")
    if isinstance(raw_zones, list):
        for zone in raw_zones:
            value = _bilingual(zone)
            if value and value not in zones:
                zones.append(value)

    faction = _bilingual(objective.get("faction"))
    return {
        "kind_label": _html(_objective_kind_label(kind)),
        "title": _html(title),
        "before": _html(before),
        "amount_label": f"×{amount}" if amount > 1 else "",
        "zone_label": _html(" / ".join(zones)),
        "faction_label": _html(faction),
        "has_meta": bool(zones or faction),
    }


def _week_view(week: dict[str, Any], now: datetime) -> dict[str, Any]:
    status, start, end = schedule_status(week.get("schedule"), now)
    number = _week_number(week)
    is_hvt = bool(week.get("is_hvt"))
    raw_objectives = week.get("objectives")
    if not isinstance(raw_objectives, list):
        raw_objectives = []
    objectives = [
        item
        for item in (_objective_view(obj) for obj in raw_objectives)
        if item is not None
    ]
    return {
        "no": number,
        "no_label": f"{number:02d}" if number else "--",
        "name": _html(_bilingual(week.get("name")) or f"阶段 {number}"),
        "brief": _html(_bilingual(week.get("brief"))),
        "type_key": "hvt" if is_hvt else "scout",
        "type_label": "高价值目标" if is_hvt else "侦察",
        "is_hvt": is_hvt,
        "status_key": status,
        "status_label": {
            "active": "进行中",
            "upcoming": "未开始",
            "ended": "已结束",
            "unknown": "时间待定",
        }[status],
        "is_current": status == "active",
        "schedule_label": _html(_fmt_range(start, end)),
        "start_label": _html(_fmt_short(start)),
        "end_label": _html(_fmt_short(end)),
        "countdown_label": _html(
            {
                "active": _remaining_label(end, now) if end is not None else "时间待定",
                "upcoming": _until_label(start, now) if start is not None else "时间待定",
                "ended": "已结束",
                "unknown": "时间待定",
            }[status]
        ),
        "objectives": objectives,
    }


def _pick_week(week_views: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not week_views:
        return None
    for week in week_views:
        if week["status_key"] == "active":
            return week
    for week in week_views:
        if week["status_key"] == "upcoming":
            return week
    return week_views[-1]


def _next_week_note(
    weeks: list[dict[str, Any]], current: dict[str, Any] | None, now: datetime
) -> dict[str, str] | None:
    """如果下一阶段在 24 小时内开放，返回一条提醒。"""

    if current is None or current.get("status_key") != "active":
        return None
    for index, week in enumerate(weeks):
        if _week_number(week) != current.get("no"):
            continue
        if index + 1 >= len(weeks):
            return None
        upcoming = weeks[index + 1]
        bounds = schedule_bounds(upcoming.get("schedule"))
        if bounds is None:
            return None
        start = bounds[0]
        if start <= now or start - now > timedelta(hours=24):
            return None
        return {
            "name": _html(_bilingual(upcoming.get("name")) or "下一阶段"),
            "start_label": _html(_fmt_short(start)),
            "countdown_label": _html(_until_label(start, now)),
        }
    return None


def _escaped_warnings(warnings: list[str] | None) -> list[str]:
    return [_html(item) for item in (warnings or []) if _as_text(item)]


def build_daily_context(
    world: dict[str, Any] | None,
    manhunt: dict[str, Any] | None,
    now: datetime | None = None,
    warnings: list[str] | None = None,
    shell: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建 /今日恶化 的模板数据。

    使用 Home 页的 shell_summary.loot 提供“当前恶化副本掉落”、征用商人补给箱和
    原型示意图；world-drops 主要提供轮换时间，并在 shell_summary 不可用时回退到
    weekly.missions 的恶化副本。
    """

    now = now or datetime.now(TZ)
    warnings = list(warnings or [])
    world = world if isinstance(world, dict) else {}
    manhunt = manhunt if isinstance(manhunt, dict) else {}
    shell = shell if isinstance(shell, dict) else {}

    daily = world.get("daily") if isinstance(world.get("daily"), dict) else {}
    shell_loot = shell.get("loot") if isinstance(shell.get("loot"), dict) else {}
    observed_at = parse_datetime(world.get("observed_at"))
    resets_at = parse_datetime(daily.get("resets_at"))

    snapshot_date = _as_text(shell_loot.get("snapshot_date"))
    if not _DATE_RE.fullmatch(snapshot_date):
        snapshot_date = ""
    if not snapshot_date:
        if resets_at is not None:
            snapshot_date = (resets_at - timedelta(days=1)).date().isoformat()
        else:
            snapshot_date = _latest_vendor_date(shell_loot) or _latest_schematic_date(
                shell_loot
            )

    if resets_at is None and snapshot_date:
        try:
            rotation_start = datetime.strptime(snapshot_date, "%Y-%m-%d").replace(
                hour=SCHEDULE_HOUR, tzinfo=TZ
            )
            resets_at = rotation_start + timedelta(days=1)
        except ValueError:
            pass

    rotation_start = (
        resets_at - timedelta(days=1) if resets_at is not None else None
    )
    if not snapshot_date and rotation_start is not None:
        snapshot_date = rotation_start.date().isoformat()

    escalation_items = _shell_escalation_views(shell_loot)
    if not escalation_items:
        escalation_items = _world_weekly_escalation_views(world)

    vendor_crates = _vendor_crate_views(shell_loot, snapshot_date)
    schematic_items = _schematic_views(shell_loot, snapshot_date)

    if resets_at is not None and resets_at <= now:
        warnings.append("每日轮换的重置时间已过，Agent Hub 可能尚未更新今日数据。")
    if not escalation_items:
        warnings.append("未读取到当前恶化副本掉落数据。")
    if shell_loot:
        if not vendor_crates:
            warnings.append("未读取到当前轮换的征用商人补给箱数据。")
        if not schematic_items:
            warnings.append("未读取到当前轮换的原型示意图数据。")
        if (
            snapshot_date
            and rotation_start is not None
            and snapshot_date != rotation_start.date().isoformat()
        ):
            warnings.append("补给箱与原型示意图的数据日期与本次轮换日期不一致，可能尚未更新。")

    active_events, upcoming_events = build_event_views(manhunt.get("events"), now)
    weeks = _weeks(manhunt)
    week_views = [_week_view(week, now) for week in weeks]
    current_week = _pick_week(week_views)
    next_week = _next_week_note(weeks, current_week, now)

    if resets_at is None:
        reset_label = "时间待定"
        reset_countdown = "重置时间待定"
    else:
        reset_label = _fmt_short(resets_at)
        reset_countdown = (
            f"将在 {_duration(resets_at - now)}后重置"
            if resets_at > now
            else "重置时间已过"
        )

    snapshot_dt = parse_datetime(snapshot_date)
    if rotation_start is not None and resets_at is not None:
        rotation_label = _fmt_range(rotation_start, resets_at)
        rotation_start_label = _fmt_short(rotation_start)
        rotation_end_label = _fmt_short(resets_at)
    else:
        rotation_label = "时间待定"
        rotation_start_label = "时间待定"
        rotation_end_label = "时间待定"

    return {
        "source_label": SOURCE_LABEL,
        "date_label": _fmt_date(now, with_year=True),
        "weekday_label": _weekday(now),
        "time_label": now.strftime("%H:%M"),
        "generated_at": _fmt_full(now),
        "observed_label": _fmt_short(observed_at),
        "reset_label": reset_label,
        "reset_countdown": reset_countdown,
        "reset_has_passed": bool(resets_at is not None and resets_at <= now),
        "rotation_label": _html(rotation_label),
        "rotation_start_label": _html(rotation_start_label),
        "rotation_end_label": _html(rotation_end_label),
        "rotation_has_passed": bool(resets_at is not None and resets_at <= now),
        "snapshot_label": _html(_fmt_date(snapshot_dt) if snapshot_dt else "时间待定"),
        "snapshot_date": _html(snapshot_date or "时间待定"),
        "escalation_items": escalation_items,
        "escalation_count": len(escalation_items),
        "vendor_crates": vendor_crates,
        "vendor_count": len(vendor_crates),
        "schematic_items": schematic_items,
        "schematic_count": len(schematic_items),
        "active_events": active_events,
        "upcoming_events": upcoming_events,
        "event_count": len(active_events) + len(upcoming_events),
        "week": current_week,
        "next_week": next_week,
        "week_chip": (
            f"{current_week['name']} · {current_week['end_label']} 结束"
            if current_week and current_week["status_key"] == "active"
            else (
                f"{current_week['name']} · {current_week['start_label']} 开放"
                if current_week
                else "暂无阶段数据"
            )
        ),
        "warnings": _escaped_warnings(warnings),
    }


def build_manhunt_context(
    manhunt: dict[str, Any] | None,
    now: datetime | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """构建 /猎捕信息 的模板数据。"""

    now = now or datetime.now(TZ)
    warnings = list(warnings or [])
    manhunt = manhunt if isinstance(manhunt, dict) else {}
    season = manhunt.get("season") if isinstance(manhunt.get("season"), dict) else {}

    weeks = _weeks(manhunt)
    week_views = [_week_view(week, now) for week in weeks]
    current_week = _pick_week(week_views)

    season_title = _bilingual(season.get("title")) or "当前赛季"
    season_name = _bilingual(season.get("name")) or season_title
    window = season.get("window") if isinstance(season.get("window"), dict) else {}
    season_start = parse_datetime(window.get("start"))
    season_end = parse_datetime(window.get("end"))
    if season_start and season_end:
        season_window = _fmt_range(season_start, season_end)
    else:
        season_window = "赛季时间待定"

    if season_end is not None and now >= season_end:
        warnings.append("当前赛季已结束，Agent Hub 可能尚未更新新赛季数据。")

    if not week_views:
        warnings.append("未读取到当前赛季的猎捕阶段数据。")

    active_count = sum(1 for week in week_views if week["status_key"] == "active")
    upcoming_count = sum(1 for week in week_views if week["status_key"] == "upcoming")
    ended_count = sum(1 for week in week_views if week["status_key"] == "ended")
    hvt_count = sum(1 for week in week_views if week["is_hvt"])
    objective_count = sum(len(week["objectives"]) for week in week_views)

    climax_raw = manhunt.get("climax") if isinstance(manhunt.get("climax"), dict) else {}
    climax = None
    if climax_raw:
        climax_objectives = (
            climax_raw.get("objectives")
            if isinstance(climax_raw.get("objectives"), list)
            else []
        )
        climax = {
            "title": _html(_bilingual(climax_raw.get("title")) or "最终阶段"),
            "brief": _html(_bilingual(climax_raw.get("brief"))),
            "zone": _html(_bilingual(climax_raw.get("zone"))),
            "difficulty": _html(_bilingual(climax_raw.get("difficulty"))),
            "objective_count": len(climax_objectives),
        }

    return {
        "source_label": SOURCE_LABEL,
        "date_label": _fmt_date(now, with_year=True),
        "time_label": now.strftime("%H:%M"),
        "generated_at": _fmt_full(now),
        "season_title": _html(season_title),
        "season_name": _html(season_name),
        "season_window": _html(season_window),
        "weeks": week_views,
        "week_count": len(week_views),
        "objective_count": objective_count,
        "hvt_count": hvt_count,
        "active_count": active_count,
        "upcoming_count": upcoming_count,
        "ended_count": ended_count,
        "current_week": current_week,
        "climax": climax,
        "warnings": _escaped_warnings(warnings),
    }


def _validate_world_drops(data: Any) -> None:
    if not isinstance(data, dict):
        raise AgentHubDataError("每日掉落数据不是 JSON 对象")
    daily = data.get("daily")
    if not isinstance(daily, dict) or not isinstance(daily.get("entries"), list):
        raise AgentHubDataError("每日掉落数据缺少 daily.entries")


def _validate_manhunt(data: Any) -> None:
    if not isinstance(data, dict):
        raise AgentHubDataError("猎捕数据不是 JSON 对象")
    if not isinstance(data.get("weeks"), list):
        raise AgentHubDataError("猎捕数据缺少 weeks")


def _validate_shell_summary(data: Any) -> None:
    if not isinstance(data, dict):
        raise AgentHubDataError("每日汇总数据不是 JSON 对象")
    loot = data.get("loot")
    if not isinstance(loot, dict):
        raise AgentHubDataError("每日汇总数据缺少 loot")
    if not isinstance(loot.get("current"), list):
        raise AgentHubDataError("每日汇总数据缺少 loot.current")
    if not isinstance(loot.get("vendor"), list):
        raise AgentHubDataError("每日汇总数据缺少 loot.vendor")
    if not isinstance(loot.get("schematic_caches"), dict):
        raise AgentHubDataError("每日汇总数据缺少 loot.schematic_caches")


class AgentHubDataService:
    """带内存缓存和失败回退的 Agent Hub 公开数据客户端。"""

    def __init__(
        self,
        base_url: str = "https://agenthub.fans",
        timeout: float = 15,
        cache_ttl: int = 60,
    ) -> None:
        base = _as_text(base_url) or "https://agenthub.fans"
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        self.base_url = base.rstrip("/")
        self.timeout = max(1.0, float(timeout))
        self.cache_ttl = max(0, int(cache_ttl))
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._image_cache: dict[str, tuple[float, str]] = {}
        self.image_cache_ttl = max(self.cache_ttl, 300)
        self._locks = {
            "world": asyncio.Lock(),
            "manhunt": asyncio.Lock(),
            "shell": asyncio.Lock(),
        }

    async def get_world_drops(self) -> FetchResult:
        return await self._get_json(
            "world",
            WORLD_DROPS_PATH,
            _validate_world_drops,
        )

    async def get_manhunt(self) -> FetchResult:
        return await self._get_json(
            "manhunt",
            MANHUNT_PATH,
            _validate_manhunt,
        )

    async def get_shell_summary(self) -> FetchResult:
        return await self._get_json(
            "shell",
            SHELL_SUMMARY_PATH,
            _validate_shell_summary,
        )

    async def get_image_data_uri(self, path: str) -> str:
        """下载站点静态 UI 图标并编码为 data URI；失败时返回空字符串。"""

        icon_path = _as_text(path)
        if not icon_path.startswith("/assets/"):
            return ""
        cached = self._image_cache.get(icon_path)
        if cached is not None and time.monotonic() - cached[0] < self.image_cache_ttl:
            return cached[1]
        try:
            data_uri = await self._request_image(icon_path)
        except Exception:
            return ""
        if data_uri:
            self._image_cache[icon_path] = (time.monotonic(), data_uri)
        return data_uri

    async def _get_json(
        self,
        key: str,
        path: str,
        validator: Any,
    ) -> FetchResult:
        cached = self._cache.get(key)
        if cached is not None and self.cache_ttl > 0:
            age = time.monotonic() - cached[0]
            if age < self.cache_ttl:
                return FetchResult(cached[1])

        async with self._locks[key]:
            # 等待锁期间可能已有其他并发请求刷新了缓存。
            cached = self._cache.get(key)
            if cached is not None and self.cache_ttl > 0:
                age = time.monotonic() - cached[0]
                if age < self.cache_ttl:
                    return FetchResult(cached[1])

            try:
                data = await self._request_json(path)
                validator(data)
            except Exception as exc:
                if cached is not None:
                    return FetchResult(
                        cached[1],
                        stale=True,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                raise AgentHubDataError(
                    f"无法获取 Agent Hub 数据（{self.base_url}{path}）：{exc}"
                ) from exc

            self._cache[key] = (time.monotonic(), data)
            return FetchResult(data)

    async def _request_json(self, path: str) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        timeout = aiohttp.ClientTimeout(
            total=self.timeout,
            connect=min(self.timeout, 10.0),
            sock_read=self.timeout,
        )
        headers = {
            "Accept": "application/json,text/plain,*/*",
            "User-Agent": "AstrBot-AgentHub-Plugin/1.0 (+https://agenthub.fans)",
        }

        last_error: Exception | None = None
        for attempt in range(2):
            try:
                async with aiohttp.ClientSession(
                    timeout=timeout,
                    trust_env=True,
                    headers=headers,
                ) as session:
                    async with session.get(url) as response:
                        if response.status != 200:
                            raise AgentHubDataError(f"HTTP {response.status}")
                        return await response.json(content_type=None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 网络异常需要统一重试
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.5)
        raise AgentHubDataError(
            f"请求失败（{url}）：{last_error or '未知错误'}"
        ) from last_error

    async def _request_image(self, path: str) -> str:
        """请求图标。优先 webp，若 404 则回退同名 png。"""

        candidates = [path]
        if path.endswith(".webp"):
            candidates.append(path[:-5] + ".png")
        timeout = aiohttp.ClientTimeout(
            total=min(self.timeout, 4.0),
            connect=min(self.timeout, 3.0),
            sock_read=min(self.timeout, 4.0),
        )
        headers = {
            "Accept": "image/webp,image/png,image/*,*/*;q=0.8",
            "User-Agent": "AstrBot-AgentHub-Plugin/1.0 (+https://agenthub.fans)",
        }
        for candidate in candidates:
            url = f"{self.base_url}{candidate}"
            try:
                async with aiohttp.ClientSession(
                    timeout=timeout,
                    trust_env=True,
                    headers=headers,
                ) as session:
                    async with session.get(url) as response:
                        if response.status != 200:
                            raise AgentHubDataError(f"HTTP {response.status}")
                        content = await response.read()
                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                        )
                if not content or len(content) > 2 * 1024 * 1024:
                    raise AgentHubDataError("图标内容为空或过大")
                if not content_type.startswith("image/"):
                    content_type = "image/png" if candidate.endswith(".png") else "image/webp"
                encoded = base64.b64encode(content).decode("ascii")
                return f"data:{content_type};base64,{encoded}"
            except asyncio.CancelledError:
                raise
            except Exception:
                continue
        return ""

    def clear_cache(self) -> None:
        self._cache.clear()
        self._image_cache.clear()
