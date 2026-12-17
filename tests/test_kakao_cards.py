import json
import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from meal_alert.discord_bot import MealBot
from meal_alert.domain import KST, Need
from meal_alert.kakao_cards import CardMeal, KakaoCard, recipe_image
from meal_alert.kakao_notices import KakaoFailure, KakaoNotices
from meal_alert.kakao_self import REFRESH, SELF_SEND, SELF_TEMPLATE, KakaoSelf
from meal_alert.recipe_links import recipe_url
from meal_alert.service import MealService
from meal_alert.state import Store
from meal_alert.weekly_plan import PlannedMeal, replay_weekly_model

DAY = date(2026, 12, 21)
NIGHT = datetime(2026, 12, 20, 22, 0, tzinfo=KST)
BOARD_URL = "https://example.com/private-board"
DIRECT_RECIPE = "https://www.10000recipe.com/recipe/123"
IMAGE = "https://recipe1.ezmember.co.kr/synthetic/image.png?width=120"
TEMPLATE = 140080
ARGUMENT_NAMES = sorted(
    ["header", "board"]
    + [f"{name}{i}" for name in ("title", "desc", "img", "link") for i in range(1, 4)]
)


class RecipeCardTests(unittest.TestCase):
    def test_og_image_keeps_https_address_and_ignores_search(self):
        fetch = Mock(
            return_value=(
                f'<html><head><meta content="{IMAGE}" property="og:image"></head>'
            ).encode()
        )
        self.assertEqual(recipe_image(DIRECT_RECIPE, 5, read=fetch), IMAGE)
        fetch.assert_called_once_with(DIRECT_RECIPE, 5)
        fetch.reset_mock()
        for link in (
            recipe_url("카레"),
            "https://www.10000recipe.com.example/recipe/123",
            "https://other.example/recipe/123",
        ):
            self.assertEqual(recipe_image(link, 5, read=fetch), "")
        fetch.assert_not_called()

    def test_timeout_skips_optional_image_and_other_failures_leave_it_blank(self):
        release = Event()
        started = Event()

        def blocked_read(*_args: object) -> bytes:
            started.set()
            release.wait(1)
            return b""

        start = monotonic()
        try:
            self.assertEqual(recipe_image(DIRECT_RECIPE, 0.03, read=blocked_read), "")
            self.assertTrue(started.is_set())
            self.assertLess(monotonic() - start, 0.5)
        finally:
            release.set()
        for data in (
            b"<html></html>",
            b'<meta property="og:image" content="http://127.0.0.1/image">',
        ):
            self.assertEqual(
                recipe_image(DIRECT_RECIPE, 5, read=Mock(return_value=data)), ""
            )
        self.assertEqual(
            recipe_image(DIRECT_RECIPE, 5, read=Mock(side_effect=OSError())), ""
        )

    def test_card_keeps_recipe_with_or_without_image_and_fills_fixed_arguments(self):
        args = KakaoCard(
            DAY.isoformat(),
            (
                CardMeal("[아침] 카레", DIRECT_RECIPE),
                CardMeal("[저녁] 짜장밥", recipe_url("짜장밥")),
            ),
        ).arguments(BOARD_URL, lambda link, _: IMAGE if link == DIRECT_RECIPE else "")
        self.assertEqual(sorted(args), ARGUMENT_NAMES)
        self.assertEqual(args["header"], "12/21 월요일 식단")
        self.assertEqual(args["desc1"], "12/21 | 월요일")
        self.assertEqual(args["title2"], "[저녁] 짜장밥")
        self.assertEqual(args["img1"], IMAGE)
        self.assertEqual(args["link1"], DIRECT_RECIPE)
        self.assertEqual(args["img2"], "")
        self.assertEqual(args["title3"], "")
        self.assertEqual(args["desc3"], "")
        self.assertEqual(args["img3"], "")
        self.assertEqual(args["link3"], "")
        self.assertEqual(args["board"], BOARD_URL)


class KakaoCardDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.env = self.path / ".env"
        self.env.write_text(
            "KAKAO_REST_API_KEY=synthetic-app\n"
            "KAKAO_ACCESS_TOKEN=synthetic-access\n"
            "KAKAO_REFRESH_TOKEN=synthetic-refresh\n"
            f"KAKAO_TEMPLATE_ID={TEMPLATE}\n",
            encoding="utf-8",
        )
        self.env.chmod(0o600)
        self.post = Mock(return_value=(200, {"result_code": 0}))
        self.sender = KakaoSelf(self.env, post=self.post, template_id=TEMPLATE)
        self.store = Store(self.path / "data.sqlite3")
        self.kakao = KakaoNotices.for_self(self.store, BOARD_URL, self.sender)
        household = self.path / "household.json"
        household.write_text('{"preferences":[]}', encoding="utf-8")
        self.service = MealService(
            self.store,
            household,
            lambda _event, _alternate: replay_weekly_model(DAY),
            mode="replay",
            weekly_mode=True,
            kakao=self.kakao,
        )
        self._id, self.plan = self.service.create_weekly_draft(DAY)

    def meal(self, meal: str = "breakfast") -> PlannedMeal:
        return next(
            item for item in self.plan.meals if item.day == DAY and item.meal == meal
        )

    def queue(self, at: datetime = NIGHT, meal: str = "breakfast") -> None:
        self.kakao.queue_meal(f"{DAY}:{meal}", at, self.meal(meal), ("owner",), None)

    def messages(self, endpoint: str, field: str) -> list[dict]:
        return [
            json.loads(call.args[1][field])
            for call in self.post.call_args_list
            if call.args[0] == endpoint
        ]

    def test_all_three_slots_use_one_card_and_its_target_day(self):
        for at, meal in (
            (NIGHT, "breakfast"),
            (datetime(2026, 12, 21, 7, 30, tzinfo=KST), "breakfast"),
            (datetime(2026, 12, 21, 17, 30, tzinfo=KST), "dinner"),
        ):
            self.queue(at, meal)
            self.assertIs(self.kakao.deliver_one(at), True)
        self.assertEqual(
            [call.args[0] for call in self.post.call_args_list], [SELF_TEMPLATE] * 3
        )
        cards = self.messages(SELF_TEMPLATE, "template_args")
        self.assertEqual([card["header"] for card in cards], ["12/21 월요일 식단"] * 3)
        self.assertEqual(
            [card["title1"].split()[0] for card in cards],
            ["[아침]", "[아침]", "[저녁]"],
        )
        self.assertTrue(all(card["desc1"] == "12/21 | 월요일" for card in cards))
        self.assertTrue(all(not card["img1"] and not card["title2"] for card in cards))
        self.assertEqual(
            parse_qs(urlsplit(cards[0]["link1"]).query), {"q": ["달걀 토스트"]}
        )
        for row in self.store.audit():
            if row["action"] == "kakao_card_sent":
                self.assertEqual(
                    row["details"],
                    {
                        "template_id": TEMPLATE,
                        "argument_names": ARGUMENT_NAMES,
                        "image_used": False,
                    },
                )
        audit = json.dumps(self.store.audit())
        self.assertNotIn(BOARD_URL, audit)
        self.assertNotIn("synthetic-access", audit)

    def test_weekly_middle_card_falls_back_without_resending_already_sent_dates(self):
        def post(endpoint: str, form: dict[str, str], _token: str):
            if endpoint == SELF_TEMPLATE and json.loads(form["template_args"])[
                "header"
            ].startswith("12/23"):
                return 400, None
            return 200, {"result_code": 0}

        self.post.side_effect = post
        need = Need(name="달걀", needed_on=DAY)
        with self.store.transaction(write=True) as db:
            self.kakao.queue_week(db, 1, self.plan, [need], NIGHT)
        self.assertIs(self.kakao.deliver_one(NIGHT), True)
        self.assertIs(self.kakao.deliver_one(NIGHT), False)
        cards = self.messages(SELF_TEMPLATE, "template_args")
        self.assertEqual(
            [card["header"][:5] for card in cards], [f"12/{i}" for i in range(21, 28)]
        )
        self.assertTrue(all(card["title2"].startswith("[저녁]") for card in cards))
        texts = "\n".join(
            message["text"] for message in self.messages(SELF_SEND, "template_object")
        )
        self.assertIn("12-23", texts)
        self.assertEqual(
            sum(
                line.startswith("- [아침]") and "살 재료" not in line
                for line in texts.splitlines()
            ),
            1,
        )
        self.assertEqual(
            sum(
                line.startswith("- [저녁]") and "살 재료" not in line
                for line in texts.splitlines()
            ),
            1,
        )
        self.assertIn("살 재료 · 달걀", texts)
        self.assertIn("오늘 살 것", texts)
        self.assertIn("한 번에 살 목록", texts)

    def test_card_401_refresh_then_text_uses_rotated_token(self):
        self.post.side_effect = [
            (401, None),
            (200, {"access_token": "synthetic-rotated"}),
            (400, None),
            (200, {"result_code": 0}),
        ]
        self.queue()
        self.assertIs(self.kakao.deliver_one(NIGHT), True)
        self.assertEqual(
            [call.args[0] for call in self.post.call_args_list],
            [SELF_TEMPLATE, REFRESH, SELF_TEMPLATE, SELF_SEND],
        )
        self.assertEqual(self.post.call_args.args[2], "synthetic-rotated")
        fallback = self.messages(SELF_SEND, "template_object")[0]
        self.assertIn("22:00 알림", fallback["text"])
        self.assertIn("1. ", fallback["text"])

    def test_card_failure_still_attempts_text_if_card_used_the_delivery_budget(self):
        self.post.side_effect = [(400, None), (200, {"result_code": 0})]
        self.queue()
        with patch("meal_alert.kakao_notices.monotonic", side_effect=[0, 44, 46]):
            self.assertIs(self.kakao.deliver_one(NIGHT), True)
        self.assertEqual(
            [call.args[0] for call in self.post.call_args_list],
            [SELF_TEMPLATE, SELF_SEND],
        )

    async def test_both_fail_and_existing_timer_sends_only_one_discord_notice(self):
        self.post.return_value = 400, None
        self.queue()
        bot = MealBot(self.service, 123, 456)
        channel = Mock()
        channel.send = AsyncMock()
        with (
            patch.object(bot, "is_ready", return_value=True),
            patch.object(bot, "private_channel", return_value=channel),
            patch("meal_alert.discord_bot.datetime") as clock,
        ):
            clock.now.return_value = NIGHT
            await bot.kakao_timer()
            await bot.kakao_timer()
        self.assertEqual(
            [call.args[0] for call in self.post.call_args_list],
            [SELF_TEMPLATE, SELF_SEND],
        )
        channel.send.assert_awaited_once_with(KakaoFailure("send").discord_text)

    def test_legacy_outbox_and_model_failure_stay_in_text_mode(self):
        self.queue()
        with self.store.transaction(write=True) as db:
            db.execute(
                "UPDATE kakao_outbox SET content=?",
                (json.dumps(["이전 글", {"text": "기존 링크", "recipes": []}]),),
            )
            self.kakao.queue_model_failure(db, "model-failure", "모델 안내", NIGHT)
        self.assertIs(self.kakao.deliver_one(NIGHT), True)
        self.assertIs(self.kakao.deliver_one(NIGHT), True)
        self.assertEqual(
            [
                message["text"]
                for message in self.messages(SELF_SEND, "template_object")
            ],
            ["이전 글", "기존 링크", "모델 안내"],
        )

    def test_night_uses_korean_target_date_even_for_a_utc_datetime(self):
        self.queue(NIGHT.astimezone(UTC))
        self.assertIs(self.kakao.deliver_one(NIGHT), True)
        self.assertEqual(
            self.messages(SELF_TEMPLATE, "template_args")[0]["header"],
            "12/21 월요일 식단",
        )
