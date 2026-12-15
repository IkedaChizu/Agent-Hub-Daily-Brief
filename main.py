"""AstrBot 插件：全境封锁 2 特工枢纽（Agent Hub）每日情报。"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

from .agenthub_data import (
    TZ,
    AgentHubDataService,
    FetchResult,
    build_daily_context,
    build_manhunt_context,
)
from .push_schedule import (
    DEFAULT_PUSH_TIMES,
    due_push_slots,
    normalize_targets,
    parse_push_times,
)

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
IMAGE_WIDTH = 1440
PUSH_POLL_SECONDS = 20
PUSH_STATE_KEY = "auto_push_state"


class AgentHubPlugin(Star):
    """通过 Agent Hub 公开接口获取全境封锁 2 每日情报并渲染为图片。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}

        self.base_url = self._str_config("api_base_url", "https://agenthub.fans")
        self.request_timeout = self._int_config("request_timeout", 15, 3, 120)
        self.cache_ttl = self._int_config("cache_ttl", 60, 0, 3600)
        self.image_format = self._image_format()
        self.image_quality = self._int_config("image_quality", 88, 30, 100)
        self.render_timeout = self._int_config("render_timeout", 90, 10, 300)
        self.render_scale = self._render_scale()

        self.data = AgentHubDataService(
            base_url=self.base_url,
            timeout=self.request_timeout,
            cache_ttl=self.cache_ttl,
        )
        self._daily_template = self._load_template("daily.html")
        self._manhunt_template = self._load_template("manhunt.html")
        self._push_task: asyncio.Task | None = None
        self._push_lock = asyncio.Lock()
        self._push_sent_date = ""
        self._push_sent_times: set[str] = set()

    # ------------------------------------------------------------------ config
    def _config_value(self, key: str, default: Any) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:
            return default
        if value is None or (isinstance(value, str) and not value.strip()):
            return default
        return value

    def _str_config(self, key: str, default: str) -> str:
        return str(self._config_value(key, default)).strip()

    def _int_config(self, key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(self._config_value(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    def _image_format(self) -> str:
        value = self._str_config("image_format", "jpeg").lower()
        if value == "jpg":
            value = "jpeg"
        return value if value in {"jpeg", "png"} else "jpeg"

    def _render_scale(self) -> str:
        value = self._str_config("render_scale", "normal").lower()
        return value if value in {"normal", "high", "ultra"} else "normal"

    @staticmethod
    def _load_template(name: str) -> str:
        path = TEMPLATE_DIR / name
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.error("读取插件模板失败 %s: %s", path, exc)
            return ""

    async def initialize(self) -> None:
        """插件激活时启动自动推送调度任务。"""
        await self._load_push_state()
        if self._push_task is None or self._push_task.done():
            self._push_task = asyncio.create_task(
                self._scheduler_loop(),
                name="astrbot-agenthub-daily-push",
            )
            logger.info("每日恶化自动推送调度任务已启动。")

    # ---------------------------------------------------------------- fetching
    async def _fetch_world(self) -> tuple[FetchResult | None, Exception | None]:
        try:
            return await self.data.get_world_drops(), None
        except Exception as exc:  # noqa: BLE001 - 由调用方统一转成用户提示
            logger.error("获取 Agent Hub 每日轮换数据失败: %s", exc)
            return None, exc

    async def _fetch_manhunt(self) -> tuple[FetchResult | None, Exception | None]:
        try:
            return await self.data.get_manhunt(), None
        except Exception as exc:  # noqa: BLE001 - 由调用方统一转成用户提示
            logger.error("获取 Agent Hub 猎捕数据失败: %s", exc)
            return None, exc

    async def _fetch_shell(self) -> tuple[FetchResult | None, Exception | None]:
        try:
            return await self.data.get_shell_summary(), None
        except Exception as exc:  # noqa: BLE001 - 由调用方统一转成用户提示
            logger.error("获取 Agent Hub 每日汇总数据失败: %s", exc)
            return None, exc

    # ---------------------------------------------------------------- rendering
    async def _render(self, template: str, data: dict[str, Any], umo: str | None) -> str:
        if not template:
            raise RuntimeError("插件模板未加载")

        options: dict[str, Any] = {
            "type": self.image_format,
            "full_page": True,
            "viewport_width": IMAGE_WIDTH,
            "viewport_height": 900,
            "timeout": max(5_000, min(45_000, self.render_timeout * 1000)),
            "device_scale_factor_level": self.render_scale,
        }
        if self.image_format == "jpeg":
            options["quality"] = self.image_quality

        coroutine = self.html_render(
            template,
            data,
            options=options,
            umo=umo,
        )
        return await asyncio.wait_for(coroutine, timeout=self.render_timeout)

    async def _attach_icons(self, context: dict[str, Any]) -> None:
        """下载当前页涉及的 UI 图标并以内嵌 data URI 写入模板数据。"""

        groups = (
            context.get("escalation_items"),
            context.get("vendor_crates"),
            context.get("schematic_items"),
        )
        items = [
            item
            for group in groups
            if isinstance(group, list)
            for item in group
            if isinstance(item, dict)
        ]
        paths: list[str] = []
        for item in items:
            if item.get("icon_data_uri"):
                continue
            path = item.get("icon_path")
            if isinstance(path, str) and path and path not in paths:
                paths.append(path)
        if not paths:
            return

        results = await asyncio.gather(
            *(self.data.get_image_data_uri(path) for path in paths)
        )
        icons = {
            path: data_uri
            for path, data_uri in zip(paths, results)
            if isinstance(data_uri, str) and data_uri
        }
        for item in items:
            if item.get("icon_data_uri"):
                continue
            path = item.get("icon_path")
            item["icon_data_uri"] = icons.get(path, "")
            if path and not item["icon_data_uri"]:
                logger.debug("图标下载失败，使用占位符: %s", path)

    async def _generate_daily_image(
        self,
        umo: str | None,
    ) -> tuple[str | None, str | None]:
        """获取数据、渲染并返回 (图片 URL/路径, 错误提示)。"""

        (
            (world_result, world_error),
            (manhunt_result, manhunt_error),
            (shell_result, shell_error),
        ) = await asyncio.gather(
            self._fetch_world(),
            self._fetch_manhunt(),
            self._fetch_shell(),
        )

        if (
            world_result is None
            and manhunt_result is None
            and shell_result is None
        ):
            logger.error(
                "Agent Hub 每日情报数据全部获取失败: world=%s manhunt=%s shell=%s",
                world_error,
                manhunt_error,
                shell_error,
            )
            return (
                None,
                "无法获取 Agent Hub 数据，请稍后重试。\n"
                "请检查网络连接，以及插件配置中的 api_base_url。",
            )

        warnings: list[str] = []
        if world_result is None:
            warnings.append("每日轮换时间数据暂时无法获取，轮换时间可能与实际不一致。")
        elif world_result.stale:
            logger.warning("每日轮换时间数据回退缓存: %s", world_result.error)
            warnings.append(
                "每日轮换时间数据源暂时不可用，当前显示的是上次成功获取的缓存，可能已过期。"
            )

        if manhunt_result is None:
            warnings.append(
                "活动与本周猎捕数据暂时无法获取，当前仅展示恶化副本与轮换物资。"
            )
        elif manhunt_result.stale:
            logger.warning("猎捕数据回退缓存: %s", manhunt_result.error)
            warnings.append(
                "活动与猎捕数据源暂时不可用，当前显示的是上次成功获取的缓存，可能已过期。"
            )

        if shell_result is None:
            warnings.append(
                "征用商人补给箱与原型示意图数据暂时无法获取，"
                "当前恶化副本掉落已回退到每周恶化数据（如有）。"
            )
        elif shell_result.stale:
            logger.warning("每日汇总数据回退缓存: %s", shell_result.error)
            warnings.append(
                "当前恶化掉落、征用商人补给箱与原型示意图数据源暂时不可用，"
                "当前显示的是上次成功获取的缓存，可能已过期。"
            )

        context = build_daily_context(
            world_result.data if world_result else None,
            manhunt_result.data if manhunt_result else None,
            now=datetime.now(TZ),
            warnings=warnings,
            shell=shell_result.data if shell_result else None,
        )
        await self._attach_icons(context)

        try:
            image_url = await self._render(
                self._daily_template,
                context,
                umo,
            )
        except Exception as exc:  # noqa: BLE001 - 渲染服务可能抛出多种异常
            logger.exception("渲染 /今日恶化 图片失败: %s", exc)
            return (
                None,
                "图片渲染失败，请稍后重试。\n"
                "如果反复失败，请检查 AstrBot 的文转图服务是否可用。",
            )
        return image_url, None

    @staticmethod
    def _stop(event: AstrMessageEvent) -> None:
        try:
            event.stop_event()
        except Exception:
            # 不同平台事件实现略有差异；停止传播失败不影响已发送的结果。
            pass

    # ------------------------------------------------------------ auto push
    def _auto_push_enabled(self) -> bool:
        value = self._config_value("auto_push_enabled", False)
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    def _push_times(self) -> list[str]:
        raw = self._config_value("auto_push_times", list(DEFAULT_PUSH_TIMES))
        return parse_push_times(raw)

    def _push_targets(self) -> list[str]:
        raw = self._config_value("auto_push_targets", [])
        return normalize_targets(raw)

    def _push_grace_minutes(self) -> int:
        return self._int_config("auto_push_grace_minutes", 10, 1, 60)

    async def _save_config(self) -> None:
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            try:
                saved = await save_async()
                if saved is False:
                    logger.warning("自动推送配置保存未提交，可能有更新的配置写入。")
            except Exception as exc:  # noqa: BLE001 - 配置保存失败不应导致插件崩溃
                logger.error("保存插件配置失败: %s", exc)
            return
        save_sync = getattr(self.config, "save_config", None)
        if callable(save_sync):
            try:
                save_sync()
            except Exception as exc:  # noqa: BLE001
                logger.error("保存插件配置失败: %s", exc)

    async def _load_push_state(self) -> None:
        try:
            state = await self.get_kv_data(PUSH_STATE_KEY, {})
        except Exception as exc:  # noqa: BLE001 - 测试或早期加载阶段可能没有 KV 环境
            logger.debug("读取自动推送状态失败: %s", exc)
            return
        if not isinstance(state, dict):
            return
        today = datetime.now(TZ).date().isoformat()
        if state.get("date") != today:
            return
        times = state.get("times")
        if isinstance(times, list):
            self._push_sent_date = today
            self._push_sent_times = {
                value for value in times if isinstance(value, str)
            }

    async def _save_push_state(self) -> None:
        if not self._push_sent_date:
            return
        try:
            await self.put_kv_data(
                PUSH_STATE_KEY,
                {
                    "date": self._push_sent_date,
                    "times": sorted(self._push_sent_times),
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("保存自动推送状态失败: %s", exc)

    def _roll_push_state(self, now: datetime) -> None:
        today = now.date().isoformat()
        if self._push_sent_date != today:
            self._push_sent_date = today
            self._push_sent_times.clear()

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await self._run_push_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 后台任务必须持续存活
                logger.exception("每日恶化自动推送调度检查失败。")
            await asyncio.sleep(PUSH_POLL_SECONDS)

    async def _run_push_tick(self, now: datetime | None = None) -> None:
        """检查一次定时点；满足条件时生成一张图片并发送给全部目标。"""

        now = now or datetime.now(TZ)
        if not self._auto_push_enabled():
            return
        times = self._push_times()
        targets = self._push_targets()
        if not times or not targets:
            return

        self._roll_push_state(now)
        grace = self._push_grace_minutes()
        due = due_push_slots(times, now, self._push_sent_times, grace)
        if not due:
            return

        async with self._push_lock:
            # 等待锁期间可能已经被另一个调度检查处理。
            due = due_push_slots(times, now, self._push_sent_times, grace)
            if not due:
                return

            image_url, error = await self._generate_daily_image(None)
            if error or not image_url:
                logger.error("每日恶化自动推送生成图片失败: %s", error)
                return

            sent = 0
            for target in targets:
                try:
                    chain = MessageChain().url_image(image_url)
                    ok = await self.context.send_message(target, chain)
                except Exception as exc:  # noqa: BLE001 - 单个目标失败不影响其他目标
                    logger.warning("每日恶化自动推送到 %s 失败: %s", target, exc)
                    continue
                if ok:
                    sent += 1
                else:
                    logger.warning("每日恶化自动推送找不到平台或会话: %s", target)

            if sent:
                self._push_sent_times.update(due)
                await self._save_push_state()
                logger.info(
                    "每日恶化自动推送完成: %s/%s 个目标，时间点 %s",
                    sent,
                    len(targets),
                    "、".join(due),
                )
            else:
                logger.error(
                    "每日恶化自动推送全部目标发送失败，将在补发窗口内重试。"
                )

    # ----------------------------------------------------------------- commands
    @filter.command(
        "今日恶化",
        alias={"恶化", "每日恶化", "今日掉落", "恶化掉落"},
    )
    async def today_degradation(self, event: AstrMessageEvent):
        """今日恶化：当前恶化副本掉落、征用商人补给箱、原型示意图、活动与本周猎捕。"""
        image_url, error = await self._generate_daily_image(
            getattr(event, "unified_msg_origin", None)
        )
        if error or not image_url:
            yield event.plain_result(error or "图片生成失败，请稍后重试。")
            self._stop(event)
            return
        yield event.image_result(image_url)
        self._stop(event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("绑定恶化推送")
    async def bind_daily_push(self, event: AstrMessageEvent):
        """把当前群聊/私聊加入每日恶化自动推送目标（仅管理员）。"""
        umo = getattr(event, "unified_msg_origin", "")
        if not umo:
            yield event.plain_result("无法获取当前会话标识，绑定失败。")
            self._stop(event)
            return

        targets = self._push_targets()
        times = self._push_times()
        changed = False
        if umo not in targets:
            targets.append(umo)
            self.config["auto_push_targets"] = targets
            changed = True
        if not times:
            times = list(DEFAULT_PUSH_TIMES)
            self.config["auto_push_times"] = times
            changed = True
        if not self._auto_push_enabled():
            self.config["auto_push_enabled"] = True
            changed = True
        if changed:
            await self._save_config()

        yield event.plain_result(
            "已绑定当前会话到每日恶化自动推送。\n"
            f"推送时间：{'、'.join(times)}（北京时间）\n"
            f"当前共有 {len(targets)} 个推送目标，补发窗口 {self._push_grace_minutes()} 分钟。"
        )
        self._stop(event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("取消恶化推送")
    async def unbind_daily_push(self, event: AstrMessageEvent):
        """把当前群聊/私聊从每日恶化自动推送目标移除（仅管理员）。"""
        umo = getattr(event, "unified_msg_origin", "")
        targets = self._push_targets()
        if not umo or umo not in targets:
            yield event.plain_result("当前会话未绑定每日恶化自动推送。")
            self._stop(event)
            return

        remaining = [target for target in targets if target != umo]
        self.config["auto_push_targets"] = remaining
        if not remaining:
            self.config["auto_push_enabled"] = False
        await self._save_config()
        if remaining:
            if self._auto_push_enabled():
                state_text = "自动推送仍保持开启"
            else:
                state_text = "自动推送当前为关闭状态"
            message = "已取消当前会话的每日恶化自动推送。\n" + (
                f"剩余 {len(remaining)} 个推送目标，{state_text}。"
            )
        else:
            message = "已取消当前会话的每日恶化自动推送。\n当前没有绑定目标，自动推送已关闭。"
        yield event.plain_result(message)
        self._stop(event)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("恶化推送状态")
    async def daily_push_status(self, event: AstrMessageEvent):
        """查看每日恶化自动推送配置状态（仅管理员）。"""
        umo = getattr(event, "unified_msg_origin", "")
        enabled = self._auto_push_enabled()
        times = self._push_times()
        targets = self._push_targets()
        bound = umo in targets if umo else False
        lines = [
            f"每日恶化自动推送：{'已开启' if enabled else '未开启'}",
            f"推送时间：{'、'.join(times) if times else '未设置'}（北京时间）",
            f"补发窗口：{self._push_grace_minutes()} 分钟",
            f"推送目标：{len(targets)} 个",
            f"当前会话：{'已绑定' if bound else '未绑定'}",
        ]
        if enabled and not targets:
            lines.append("提示：自动推送已开启，但还没有绑定任何群聊或私聊。")
        yield event.plain_result("\n".join(lines))
        self._stop(event)

    @filter.command(
        "猎捕信息",
        alias={"猎捕", "赛季猎捕", "猎捕侦查", "本周猎捕"},
    )
    async def manhunt_info(self, event: AstrMessageEvent):
        """猎捕信息：当前赛季所有阶段（含侦查与高价值目标）的任务详情。"""
        manhunt_result, manhunt_error = await self._fetch_manhunt()

        if manhunt_result is None:
            logger.error("Agent Hub 猎捕数据获取失败: %s", manhunt_error)
            yield event.plain_result(
                "无法获取 Agent Hub 猎捕数据，请稍后重试。\n"
                "请检查网络连接，以及插件配置中的 api_base_url。"
            )
            self._stop(event)
            return

        warnings: list[str] = []
        if manhunt_result.stale:
            logger.warning("猎捕数据回退缓存: %s", manhunt_result.error)
            warnings.append(
                "猎捕数据源暂时不可用，当前显示的是上次成功获取的缓存，可能已过期。"
            )

        context = build_manhunt_context(
            manhunt_result.data,
            now=datetime.now(TZ),
            warnings=warnings,
        )

        try:
            image_url = await self._render(
                self._manhunt_template,
                context,
                getattr(event, "unified_msg_origin", None),
            )
        except Exception as exc:  # noqa: BLE001 - 渲染服务可能抛出多种异常
            logger.exception("渲染 /猎捕信息 图片失败: %s", exc)
            yield event.plain_result(
                "图片渲染失败，请稍后重试。\n"
                "如果反复失败，请检查 AstrBot 的文转图服务是否可用。"
            )
            self._stop(event)
            return

        yield event.image_result(image_url)
        self._stop(event)

    async def terminate(self) -> None:
        """插件停用/重载时停止调度任务并释放内存缓存。"""
        if self._push_task is not None:
            self._push_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._push_task
            self._push_task = None
        self.data.clear_cache()
