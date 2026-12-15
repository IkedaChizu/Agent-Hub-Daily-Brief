"""离线测试：数据规整、时间边界、缓存回退、模板渲染与配置元数据。"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import yaml
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agenthub_data import (  # noqa: E402
    AgentHubDataError,
    AgentHubDataService,
    FetchResult,
    TZ,
    build_daily_context,
    build_manhunt_context,
    loot_accent,
    schedule_status,
)
from push_schedule import (  # noqa: E402
    due_push_slots,
    normalize_targets,
    parse_push_times,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


WORLD = load_fixture("world-drops.json")
MANHUNT = load_fixture("manhunt.json")
SHELL = load_fixture("shell_summary.json")
NOW = datetime(2026, 12, 15, 10, 30, tzinfo=TZ)


def render(name: str, context: dict) -> str:
    env = Environment(
        loader=FileSystemLoader(ROOT / "templates"),
        autoescape=False,
    )
    return env.get_template(name).render(context)


class ScheduleTests(unittest.TestCase):
    def test_schedule_switches_at_1600_beijing_time(self):
        schedule = {"start": "2026-12-15", "end": "2026-12-22"}
        self.assertEqual(
            schedule_status(schedule, datetime(2026, 12, 15, 15, 59, tzinfo=TZ))[0],
            "upcoming",
        )
        self.assertEqual(
            schedule_status(schedule, datetime(2026, 12, 15, 16, 0, tzinfo=TZ))[0],
            "active",
        )
        self.assertEqual(
            schedule_status(schedule, datetime(2026, 12, 22, 16, 0, tzinfo=TZ))[0],
            "ended",
        )

    def test_invalid_schedule_is_unknown(self):
        self.assertEqual(schedule_status({"start": "n/a", "end": "x"}, NOW)[0], "unknown")
        self.assertEqual(
            schedule_status(
                {"start": "2026-12-22", "end": "2026-12-15"}, NOW
            )[0],
            "unknown",
        )

    def test_loot_accent_does_not_collide_with_page_classes(self):
        self.assertEqual(loot_accent("品牌套装"), "loot-brand")
        self.assertEqual(loot_accent("装备组"), "loot-set")
        self.assertEqual(loot_accent("武器类型"), "loot-weapon")
        self.assertEqual(loot_accent("装备部位"), "loot-slot")
        self.assertEqual(loot_accent("装备插件"), "loot-mod")
        self.assertEqual(loot_accent("奇怪分类"), "loot-other")
        self.assertTrue(loot_accent("品牌套装").startswith("loot-"))


class PushScheduleTests(unittest.TestCase):
    def test_parse_push_times(self):
        self.assertEqual(
            parse_push_times(
                ["8:00", "16:05", "16:05", "bad", "24:00", "12:60", " 09:05 "]
            ),
            ["08:00", "09:05", "16:05"],
        )
        self.assertEqual(
            parse_push_times("08:00, 16:05\n08:00"),
            ["08:00", "16:05"],
        )
        self.assertEqual(parse_push_times([]), [])
        self.assertEqual(parse_push_times(None), [])

    def test_due_push_slots_and_grace_window(self):
        times = ["08:00", "16:05"]
        self.assertEqual(
            due_push_slots(times, datetime(2026, 12, 15, 16, 4, tzinfo=TZ)),
            [],
        )
        self.assertEqual(
            due_push_slots(times, datetime(2026, 12, 15, 16, 5, tzinfo=TZ)),
            ["16:05"],
        )
        self.assertEqual(
            due_push_slots(times, datetime(2026, 12, 15, 16, 14, 59, tzinfo=TZ)),
            ["16:05"],
        )
        self.assertEqual(
            due_push_slots(times, datetime(2026, 12, 15, 16, 15, tzinfo=TZ)),
            [],
        )
        self.assertEqual(
            due_push_slots(
                times,
                datetime(2026, 12, 15, 16, 5, tzinfo=TZ),
                sent_times={"16:05"},
            ),
            [],
        )

    def test_normalize_targets(self):
        self.assertEqual(
            normalize_targets(
                [
                    "qq:GroupMessage:123",
                    " qq:GroupMessage:123 ",
                    "",
                    None,
                    "telegram:FriendMessage:456",
                ]
            ),
            ["qq:GroupMessage:123", "telegram:FriendMessage:456"],
        )


class DailyContextTests(unittest.TestCase):
    def test_daily_context_from_public_data(self):
        context = build_daily_context(WORLD, MANHUNT, now=NOW, shell=SHELL)
        self.assertEqual(context["escalation_count"], 5)
        self.assertEqual(context["escalation_items"][0]["mission"], "搁浅油轮")
        self.assertEqual(context["escalation_items"][0]["loot"], "精密组件")
        self.assertEqual(context["escalation_items"][0]["code"], "TNK")
        self.assertEqual(
            context["escalation_items"][0]["icon_path"],
            "/assets/db/img/gs/w.webp",
        )
        self.assertEqual(context["vendor_count"], 2)
        self.assertEqual(
            [(crate["kind"], crate["item"]) for crate in context["vendor_crates"]],
            [("武器箱", "手枪"), ("装备箱", "手套")],
        )
        self.assertEqual(
            [crate["icon_path"] for crate in context["vendor_crates"]],
            [
                "/assets/db/img/ui/wt_pistol.webp",
                "/assets/db/img/ui/gs_gloves.webp",
            ],
        )
        self.assertEqual(context["schematic_count"], 4)
        self.assertEqual(
            [item["name"] for item in context["schematic_items"]],
            ["霰弹枪天赋方案", "防弹衣天赋方案", "高级装备方案", "实验性 A 组方案"],
        )
        self.assertEqual(
            [item["icon_path"] for item in context["schematic_items"]],
            [
                "",
                "",
                "/assets/img/navigation/controls/prototype_layout.webp",
                "/assets/img/navigation/controls/prototype_layout.webp",
            ],
        )
        self.assertTrue(
            context["schematic_items"][0]["icon_data_uri"].startswith("data:image/")
        )
        self.assertTrue(
            context["schematic_items"][1]["icon_data_uri"].startswith("data:image/")
        )
        self.assertEqual(context["snapshot_date"], "2026-12-14")
        self.assertEqual(context["snapshot_label"], "12月14日")
        self.assertEqual(
            context["rotation_label"], "12月14日 16:00 — 12月15日 16:00"
        )
        self.assertEqual(context["reset_label"], "12月15日 16:00")
        self.assertEqual(context["week"]["no"], 3)
        self.assertEqual(context["week"]["status_key"], "active")
        self.assertEqual(len(context["active_events"]), 1)
        self.assertEqual(context["active_events"][0]["name"], "倒计时涌动")
        self.assertEqual(len(context["upcoming_events"]), 1)
        self.assertEqual(context["upcoming_events"][0]["name"], "优化涌动")
        self.assertEqual(context["next_week"]["name"], "高价值目标 1")
        self.assertFalse(context["warnings"])

    def test_event_switch_at_1600(self):
        before = build_daily_context(
            WORLD,
            MANHUNT,
            now=datetime(2026, 12, 15, 15, 59, tzinfo=TZ),
            shell=SHELL,
        )
        self.assertEqual(before["active_events"][0]["name"], "倒计时涌动")
        self.assertEqual(before["upcoming_events"][0]["name"], "优化涌动")

        after = build_daily_context(
            WORLD,
            MANHUNT,
            now=datetime(2026, 12, 15, 16, 0, tzinfo=TZ),
            shell=SHELL,
        )
        self.assertEqual(after["active_events"][0]["name"], "优化涌动")
        self.assertEqual(after["upcoming_events"], [])
        self.assertEqual(after["week"]["no"], 4)
        self.assertEqual(after["week"]["status_key"], "active")
        self.assertIsNone(after["next_week"])

    def test_placeholder_event_is_filtered(self):
        context = build_daily_context(
            WORLD,
            MANHUNT,
            now=datetime(2026, 12, 20, 10, 0, tzinfo=TZ),
            shell=SHELL,
        )
        names = [
            event["name"]
            for event in context["active_events"] + context["upcoming_events"]
        ]
        self.assertNotIn("敬请关注！", names)

    def test_weekly_context_without_manhunt_data_does_not_crash(self):
        context = build_daily_context(WORLD, None, now=NOW, shell=SHELL)
        self.assertIsNone(context["week"])
        self.assertEqual(context["active_events"], [])
        self.assertIn("本周猎捕", render("daily.html", context))

    def test_shell_data_is_optional_with_world_weekly_fallback(self):
        context = build_daily_context(WORLD, MANHUNT, now=NOW)
        self.assertEqual(context["escalation_count"], 5)
        self.assertEqual(context["escalation_items"][0]["mission"], "搁浅油轮")
        self.assertEqual(context["vendor_crates"], [])
        self.assertEqual(context["schematic_items"], [])

    def test_snapshot_mismatch_is_reported(self):
        shell = copy.deepcopy(SHELL)
        shell["loot"]["snapshot_date"] = "2026-12-10"
        context = build_daily_context(WORLD, MANHUNT, now=NOW, shell=shell)
        self.assertTrue(
            any("数据日期与本次轮换日期不一致" in item for item in context["warnings"]),
            context["warnings"],
        )

    def test_stale_daily_data_produces_warning(self):
        context = build_daily_context(
            WORLD,
            MANHUNT,
            now=datetime(2026, 12, 20, 10, 0, tzinfo=TZ),
        )
        self.assertTrue(
            any("重置时间已过" in item for item in context["warnings"]),
            context["warnings"],
        )

    def test_html_is_escaped(self):
        shell = {
            "loot": {
                "snapshot_date": "2026-12-14",
                "current": [
                    {
                        "mission_code": "XSS",
                        "mission": "<script>alert(1)</script>",
                        "loot": "<b>掉落</b>",
                        "category": "品牌套装",
                    }
                ],
                "vendor": [["2026-12-14", "武器箱", "<img src=x>"]],
                "schematic_catalog": {
                    "X": {"name": {"zh": "<i>方案</i>", "en": "X"}},
                },
                "schematic_caches": {
                    "2026-12-14": {"talent": ["X"], "attribute": []},
                },
            }
        }
        context = build_daily_context(WORLD, None, now=NOW, shell=shell)
        self.assertIn("&lt;script&gt;", context["escalation_items"][0]["mission"])
        self.assertNotIn("<script>", context["escalation_items"][0]["mission"])
        self.assertIn("&lt;img", context["vendor_crates"][0]["item"])
        self.assertIn("&lt;i&gt;方案&lt;/i&gt;", context["schematic_items"][0]["name"])
        html = render("daily.html", context)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotIn("<img src=x>", html)
        self.assertNotIn("<i>方案</i>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)


class ManhuntContextTests(unittest.TestCase):
    def test_all_stages_and_objectives(self):
        context = build_manhunt_context(MANHUNT, now=NOW)
        self.assertEqual(context["week_count"], 13)
        self.assertEqual(context["objective_count"], 39)
        self.assertEqual(context["hvt_count"], 3)
        self.assertEqual(context["ended_count"], 2)
        self.assertEqual(context["active_count"], 1)
        self.assertEqual(context["upcoming_count"], 10)
        self.assertEqual(context["current_week"]["no"], 3)
        self.assertEqual(context["current_week"]["status_key"], "active")
        self.assertEqual(context["climax"]["title"], "国会大厦（传奇）")
        self.assertTrue(all(len(week["objectives"]) == 3 for week in context["weeks"]))

    def test_week_names_and_hvt_flags(self):
        context = build_manhunt_context(MANHUNT, now=NOW)
        self.assertEqual(context["weeks"][0]["type_label"], "侦察")
        self.assertEqual(context["weeks"][3]["type_label"], "高价值目标")
        self.assertTrue(context["weeks"][3]["is_hvt"])
        self.assertEqual(context["weeks"][3]["no_label"], "04")
        self.assertEqual(context["weeks"][3]["status_key"], "upcoming")

    def test_after_season_last_week_is_used(self):
        context = build_manhunt_context(
            MANHUNT,
            now=datetime(2027, 3, 20, 10, 0, tzinfo=TZ),
        )
        self.assertEqual(context["current_week"]["no"], 13)
        self.assertEqual(context["current_week"]["status_key"], "ended")
        self.assertTrue(any("赛季已结束" in item for item in context["warnings"]))

    def test_empty_manhunt_data_does_not_crash(self):
        context = build_manhunt_context({}, now=NOW)
        self.assertEqual(context["weeks"], [])
        self.assertIn("未读取到", context["warnings"][0])
        html = render("manhunt.html", context)
        self.assertIn("暂无可用的猎捕阶段数据", html)

    def test_target_metadata_and_amount(self):
        context = build_manhunt_context(MANHUNT, now=NOW)
        first = context["weeks"][0]["objectives"][0]
        self.assertEqual(first["title"], "歼灭西下城区的鬣狗")
        self.assertEqual(first["amount_label"], "×10")
        self.assertEqual(first["zone_label"], "西下城区")
        self.assertEqual(first["faction_label"], "鬣狗")
        self.assertIn("区域", render("manhunt.html", context))


class TemplateTests(unittest.TestCase):
    def test_both_templates_render_successfully(self):
        daily = render(
            "daily.html",
            build_daily_context(WORLD, MANHUNT, now=NOW, shell=SHELL),
        )
        manhunt = render(
            "manhunt.html",
            build_manhunt_context(MANHUNT, now=NOW),
        )
        self.assertIn("今日恶化", daily)
        self.assertIn("当前恶化副本掉落", daily)
        self.assertIn("每日轮换物资", daily)
        self.assertIn("征用商人补给箱", daily)
        self.assertIn("原型示意图", daily)
        self.assertIn("搁浅油轮", daily)
        self.assertIn("精密组件", daily)
        self.assertIn("手枪", daily)
        self.assertIn("手套", daily)
        self.assertIn("霰弹枪天赋方案", daily)
        self.assertIn("高级装备方案", daily)
        self.assertIn("活动日程", daily)
        self.assertIn("本周猎捕", daily)
        self.assertIn("倒计时涌动", daily)
        self.assertIn("优化涌动", daily)
        self.assertIn("侦察 3", daily)
        self.assertNotIn("华盛顿大酒店", daily)
        self.assertNotIn("全区域", daily)
        self.assertIn("锋矛覆灭", manhunt)
        self.assertIn("全阶段一览", manhunt)
        self.assertIn("第 8 年第 4 赛季", manhunt)
        self.assertIn("高价值目标 3", manhunt)
        self.assertIn("国会大厦（传奇）", manhunt)
        self.assertNotIn("{{", daily)
        self.assertNotIn("{%", manhunt)

    def test_templates_reference_no_external_assets(self):
        for name in ("daily.html", "manhunt.html"):
            text = (ROOT / "templates" / name).read_text(encoding="utf-8")
            self.assertNotIn("http://", text)
            self.assertNotIn("https://", text)
            self.assertNotIn("<script", text)

    def test_icon_data_uri_is_embedded(self):
        context = build_daily_context(WORLD, MANHUNT, now=NOW, shell=SHELL)
        context["escalation_items"][0]["icon_data_uri"] = (
            "data:image/webp;base64,AAAA"
        )
        html = render("daily.html", context)
        self.assertIn("--icon: url('data:image/webp;base64,AAAA')", html)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_then_stale_cache_fallback(self):
        service = AgentHubDataService(cache_ttl=0)
        calls = {"n": 0}

        async def fake_request(path):
            calls["n"] += 1
            if calls["n"] == 1:
                return copy.deepcopy(WORLD)
            raise AgentHubDataError("simulated network failure")

        with patch.object(service, "_request_json", side_effect=fake_request):
            first = await service.get_world_drops()
            second = await service.get_world_drops()

        self.assertIsInstance(first, FetchResult)
        self.assertFalse(first.stale)
        self.assertTrue(second.stale)
        self.assertEqual(second.data["daily"]["entries"], WORLD["daily"]["entries"])
        self.assertIn("simulated network failure", second.error)
        self.assertEqual(calls["n"], 2)

    async def test_no_cache_raises_on_failure(self):
        service = AgentHubDataService(cache_ttl=0)

        async def fake_request(path):
            raise AgentHubDataError("offline")

        with patch.object(service, "_request_json", side_effect=fake_request):
            with self.assertRaises(AgentHubDataError):
                await service.get_manhunt()

    async def test_invalid_payload_is_rejected(self):
        service = AgentHubDataService(cache_ttl=60)

        async def fake_request(path):
            return {"daily": {"entries": "not-a-list"}}

        with patch.object(service, "_request_json", side_effect=fake_request):
            with self.assertRaises(AgentHubDataError):
                await service.get_world_drops()

    async def test_cache_ttl_reuses_successful_response(self):
        service = AgentHubDataService(cache_ttl=60)
        calls = {"n": 0}

        async def fake_request(path):
            calls["n"] += 1
            return copy.deepcopy(MANHUNT)

        with patch.object(service, "_request_json", side_effect=fake_request):
            first = await service.get_manhunt()
            second = await service.get_manhunt()

        self.assertFalse(first.stale)
        self.assertFalse(second.stale)
        self.assertEqual(calls["n"], 1)

    async def test_shell_summary_fetch_and_validation(self):
        service = AgentHubDataService(cache_ttl=0)

        async def fake_request(path):
            return copy.deepcopy(SHELL)

        with patch.object(service, "_request_json", side_effect=fake_request):
            result = await service.get_shell_summary()
        self.assertFalse(result.stale)
        self.assertEqual(len(result.data["loot"]["vendor"]), 4)

    async def test_invalid_shell_summary_is_rejected(self):
        service = AgentHubDataService(cache_ttl=0)

        async def fake_request(path):
            return {"loot": {"current": [], "vendor": "bad"}}

        with patch.object(service, "_request_json", side_effect=fake_request):
            with self.assertRaises(AgentHubDataError):
                await service.get_shell_summary()

    async def test_image_data_uri_fetch_and_cache(self):
        service = AgentHubDataService(cache_ttl=0)
        calls = {"n": 0}

        async def fake_image(path):
            calls["n"] += 1
            return "data:image/webp;base64,AAAA"

        with patch.object(service, "_request_image", side_effect=fake_image):
            first = await service.get_image_data_uri("/assets/db/img/brand14.webp")
            second = await service.get_image_data_uri("/assets/db/img/brand14.webp")
        self.assertEqual(first, "data:image/webp;base64,AAAA")
        self.assertEqual(second, first)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(await service.get_image_data_uri("https://evil.test/x.png"), "")


class MetadataTests(unittest.TestCase):
    def test_metadata(self):
        metadata = yaml.safe_load(
            (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["name"], "astrbot_plugin_agenthub")
        self.assertEqual(metadata["version"], "1.3.0")
        for field in ("name", "author", "version", "desc"):
            self.assertTrue(metadata[field])
        self.assertEqual(metadata["category"], "game")
        self.assertEqual(metadata["astrbot_version"], ">=4.29.0,<5")

    def test_config_schema(self):
        schema = json.loads(
            (ROOT / "_conf_schema.json").read_text(encoding="utf-8")
        )
        self.assertEqual(schema["api_base_url"]["default"], "https://agenthub.fans")
        self.assertEqual(schema["image_format"]["default"], "jpeg")
        self.assertEqual(
            schema["image_format"]["options"],
            ["jpeg", "png"],
        )
        self.assertFalse(schema["auto_push_enabled"]["default"])
        self.assertEqual(schema["auto_push_times"]["default"], ["16:05"])
        self.assertEqual(schema["auto_push_targets"]["default"], [])
        self.assertEqual(schema["auto_push_grace_minutes"]["default"], 10)
        for key, value in schema.items():
            self.assertIn("type", value, key)
            self.assertIn("description", value, key)
            self.assertIn("default", value, key)

    def test_templates_are_present(self):
        self.assertTrue((ROOT / "templates" / "daily.html").is_file())
        self.assertTrue((ROOT / "templates" / "manhunt.html").is_file())

    def test_main_defines_commands_and_aliases(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('@filter.command(\n        "今日恶化"', source)
        self.assertIn('"恶化", "每日恶化", "今日掉落", "恶化掉落"', source)
        self.assertIn('@filter.command(\n        "猎捕信息"', source)
        self.assertIn('"猎捕", "赛季猎捕", "猎捕侦查", "本周猎捕"', source)
        self.assertIn('@filter.command("绑定恶化推送")', source)
        self.assertIn('@filter.command("取消恶化推送")', source)
        self.assertIn('@filter.command("恶化推送状态")', source)
        self.assertIn("PermissionType.ADMIN", source)
        self.assertIn("_scheduler_loop", source)


if __name__ == "__main__":
    unittest.main()
