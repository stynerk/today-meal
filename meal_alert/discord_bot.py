import asyncio
import logging
import re
from datetime import datetime
from typing import Any, cast

import discord
from discord.ext import tasks

from .delivery import DeliverySkipped, dispatch_pending
from .domain import KST, MealEvent, breakfast_reminder_at
from .kakao_notices import KakaoFailure
from .recipe_links import recipe_url
from .service import MealService, ProposalUnavailable, format_breakfast_reminder
from .state import BREAKFAST_REMINDER, REMINDER_HELD, Action
from .weekly_approval import Approval, CardKind, WeeklyTarget
from .weekly_messages import discord_weekly_parts

log = logging.getLogger(__name__)
HOUSEHOLD_BUTTONS = ((True, "맞아요"), (False, "아니에요"))
MENU_BUTTONS: tuple[tuple[Action, str], ...] = (
    ("accept", "이대로 할게요"),
    ("alternate", "다른 메뉴"),
    ("skip", "오늘은 안 해요"),
)
SHOPPING_BUTTONS: tuple[tuple[Action, str], ...] = (
    ("approve", "장보기 목록에 담기"),
    ("decline", "담지 않기"),
)
PREFERENCE_BUTTONS: tuple[tuple[Action, str], ...] = (
    ("remember", "기억하기"),
    ("once", "이번만"),
)
ACTION_LABELS = dict(MENU_BUTTONS + SHOPPING_BUTTONS + PREFERENCE_BUTTONS)
ACK: dict[Action, str] = {
    "accept": "이 메뉴로 할게요.",
    "alternate": "다른 메뉴를 준비했어요.",
    "skip": "이 끼니 제안을 건너뛰었어요.",
    "approve": "장보기 목록에 담았어요.",
    "decline": "장보기 목록에 담지 않았어요.",
    "remember": "다음 메뉴를 고를 때 반영할게요.",
    "once": "이번 메뉴에만 반영했어요.",
}


class ChannelUnavailable(Exception):
    """The configured channel did not pass the delivery permission checks."""


def can_answer(
    actor: int, channel: int | None, owner: int, delivery_channel: int
) -> bool:
    return actor == owner and channel == delivery_channel


def meal_recipe(
    content: str, menu: str, view: discord.ui.View | None = None
) -> tuple[str, discord.ui.View | None]:
    url = recipe_url(menu)
    linked = f"{content}\n[레시피 검색](<{url}>)"
    if len(linked.encode("utf-16-le")) // 2 <= 2000:
        return linked, view
    if view is None:
        view = discord.ui.View()
    view.add_item(discord.ui.Button(label="레시피 검색", url=url))
    return content, view


class MealButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"meal-alert:(?P<proposal>\d+):(?P<action>accept|alternate|skip|approve|decline|remember|once)",
):
    def __init__(self, proposal_id: int, action: Action, *, label: str | None = None):
        super().__init__(
            discord.ui.Button(
                label=label or ACTION_LABELS[action],
                style=discord.ButtonStyle.primary
                if action in ("accept", "approve")
                else discord.ButtonStyle.secondary,
                custom_id=f"meal-alert:{proposal_id}:{action}",
            )
        )
        self.proposal_id = proposal_id
        self.action: Action = action

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> "MealButton":
        return cls(int(match["proposal"]), cast(Action, match["action"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        client = cast(MealBot, interaction.client)
        if not can_answer(
            interaction.user.id,
            interaction.channel_id,
            client.owner_id,
            client.channel_id,
        ):
            await interaction.response.send_message(
                "이 제안에 답할 권한이 없어요.", ephemeral=True
            )
            return
        if interaction.message is None:
            await interaction.response.send_message(
                "제안 메시지를 확인하지 못했어요.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            changed = await asyncio.to_thread(
                client.meals.action,
                self.action,
                self.proposal_id,
                interaction.message.id,
            )
            if changed:
                await dispatch_pending(client.meals.store, client.send_meal)
        except ProposalUnavailable as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except Exception as exc:  # noqa: BLE001 — keep interaction failures private and avoid leaked provider details.
            log.warning("Discord 버튼 처리 오류 (%s)", type(exc).__name__)
            await interaction.followup.send("응답을 처리하지 못했어요.", ephemeral=True)
            return
        await interaction.followup.send(
            ACK[self.action] if changed else "이미 처리됐거나 지난 제안이에요.",
            ephemeral=True,
        )


class HouseholdButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"meal-household:(?P<request>\d+):(?P<answer>confirm|reject)",
):
    def __init__(self, request_id: int, confirm: bool):
        action = "confirm" if confirm else "reject"
        super().__init__(
            discord.ui.Button(
                label=dict(HOUSEHOLD_BUTTONS)[confirm],
                style=discord.ButtonStyle.primary
                if confirm
                else discord.ButtonStyle.secondary,
                custom_id=f"meal-household:{request_id}:{action}",
            )
        )
        self.request_id = request_id
        self.confirm = confirm

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> "HouseholdButton":
        return cls(int(match["request"]), match["answer"] == "confirm")

    async def callback(self, interaction: discord.Interaction) -> None:
        client = cast(MealBot, interaction.client)
        if (
            not can_answer(
                interaction.user.id,
                interaction.channel_id,
                client.owner_id,
                client.channel_id,
            )
            or interaction.message is None
        ):
            await interaction.response.send_message(
                "이 확인에 답할 수 없어요.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            client.private_channel()
            changed = await asyncio.to_thread(
                client.meals.store.answer_household_change,
                self.request_id,
                interaction.message.id,
                self.confirm,
            )
        except Exception as exc:  # noqa: BLE001 — keep interaction failures private.
            log.warning("Discord 확인 처리 오류 (%s)", type(exc).__name__)
            await interaction.followup.send("확인을 처리하지 못했어요.", ephemeral=True)
            return
        message = "이미 처리됐거나 지난 확인이에요."
        if changed:
            message = "저장했어요." if self.confirm else "저장하지 않았어요."
        await interaction.followup.send(message, ephemeral=True)


class WeeklyEditModal(discord.ui.Modal):
    def __init__(self, target: WeeklyTarget, source: discord.Message):
        super().__init__(title="어떻게 바꿀까요?", timeout=300)
        self.target = target
        self.source = source
        self.change = discord.ui.TextInput(
            label="바꿀 내용",
            placeholder="빼기: 우유, 추가: 두부"
            if target.kind == "shopping"
            else "목요일 저녁 카레, 금요일 아침 빵",
            style=discord.TextStyle.paragraph,
            max_length=500,
        )
        self.add_item(self.change)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        client = cast(MealBot, interaction.client)
        if not can_answer(
            interaction.user.id,
            interaction.channel_id,
            client.owner_id,
            client.channel_id,
        ):
            await interaction.response.send_message(
                "이 초안을 수정할 권한이 없어요.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel = client.private_channel()
            if (
                await asyncio.to_thread(
                    client.meals.weekly.notice_message_target, self.source.id
                )
                != self.target
            ):
                await interaction.followup.send(
                    "이 메시지에서 초안을 확인할 수 없어요.", ephemeral=True
                )
                return
            now = datetime.now(KST)
            result = await asyncio.to_thread(
                client.meals.weekly_edit,
                interaction.id,
                self.change.value,
                now,
                self.target,
            )
            await interaction.followup.send(
                result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            await disable_weekly_card(client, self.source, self.target, now)
            await client.send_weekly_notices(channel)
        except (ChannelUnavailable, discord.HTTPException, OSError) as exc:
            log.warning("Discord 주간 수정 처리 오류 (%s)", type(exc).__name__)


async def disable_weekly_card(
    client: "MealBot", source: discord.Message, target: WeeklyTarget, now: datetime
) -> None:
    if not await asyncio.to_thread(
        client.meals.weekly.target_available, target, now.date()
    ):
        try:
            await source.edit(view=weekly_buttons(target, disabled=True))
        except discord.HTTPException:
            log.warning("이미 처리한 주간 승인 버튼을 비활성화하지 못했어요.")


class WeeklyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"meal-weekly:(?P<draft>[0-9]{1,9}):(?P<kind>plan|shopping):(?P<action>approve|edit)",
):
    def __init__(self, target: WeeklyTarget, approve: bool, *, disabled: bool = False):
        action = "approve" if approve else "edit"
        super().__init__(
            discord.ui.Button(
                label="승인" if approve else "수정",
                style=discord.ButtonStyle.primary
                if approve
                else discord.ButtonStyle.secondary,
                custom_id=f"meal-weekly:{target.draft_id}:{target.kind}:{action}",
                disabled=disabled,
            )
        )
        self.target = target
        self.approve = approve

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match: re.Match[str],
    ) -> "WeeklyButton":
        return cls(
            WeeklyTarget(int(match["draft"]), cast(CardKind, match["kind"])),
            match["action"] == "approve",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        client = cast(MealBot, interaction.client)
        source = interaction.message
        if (
            not can_answer(
                interaction.user.id,
                interaction.channel_id,
                client.owner_id,
                client.channel_id,
            )
            or source is None
        ):
            await interaction.response.send_message(
                "이 초안에 답할 권한이 없어요.", ephemeral=True
            )
            return
        now = datetime.now(KST)
        if not self.approve:
            try:
                client.private_channel()
                if (
                    await asyncio.to_thread(
                        client.meals.weekly.notice_message_target, source.id
                    )
                    != self.target
                ):
                    await interaction.response.send_message(
                        "이 메시지에서 초안을 확인할 수 없어요.", ephemeral=True
                    )
                elif await asyncio.to_thread(
                    client.meals.weekly.target_available, self.target, now.date()
                ):
                    await interaction.response.send_modal(
                        WeeklyEditModal(self.target, source)
                    )
                else:
                    result = await asyncio.to_thread(
                        client.meals.weekly.approval_problem,
                        self.target.draft_id,
                        self.target.kind,
                        now.date(),
                    )
                    await interaction.response.send_message(result, ephemeral=True)
                    await disable_weekly_card(client, source, self.target, now)
            except ChannelUnavailable:
                await interaction.response.send_message(
                    "비공개 채널을 확인할 수 없어요.", ephemeral=True
                )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel = client.private_channel()
            if (
                await asyncio.to_thread(
                    client.meals.weekly.notice_message_target, source.id
                )
                != self.target
            ):
                await interaction.followup.send(
                    "이 메시지에서 초안을 확인할 수 없어요.", ephemeral=True
                )
                return
            result = await asyncio.to_thread(
                client.meals.weekly_approval,
                Approval(self.target.kind, self.target.draft_id),
                now,
                self.target,
            )
            await disable_weekly_card(client, source, self.target, now)
            await interaction.followup.send(result, ephemeral=True)
        except Exception as exc:  # noqa: BLE001 — keep private input and provider details out of logs.
            log.warning("Discord 주간 버튼 처리 오류 (%s)", type(exc).__name__)
            if not interaction.is_expired():
                await interaction.followup.send(
                    "응답을 처리하지 못했어요.", ephemeral=True
                )
            return
        try:
            await client.send_weekly_notices(channel)
        except Exception as exc:  # noqa: BLE001 — the next bot tick handles outstanding notices.
            log.warning("Discord 주간 메시지 발송 오류 (%s)", type(exc).__name__)


def weekly_buttons(target: WeeklyTarget, *, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(WeeklyButton(target, True, disabled=disabled))
    view.add_item(WeeklyButton(target, False, disabled=disabled))
    return view


def button_choices(
    kind: str, has_preference: bool = False, *, tomorrow: bool = False
) -> tuple[tuple[Action, str], ...]:
    if kind == "shopping":
        return SHOPPING_BUTTONS
    choices = MENU_BUTTONS + PREFERENCE_BUTTONS if has_preference else MENU_BUTTONS
    if not tomorrow:
        return choices
    return tuple(
        (action, "내일은 안 해요" if action == "skip" else label)
        for action, label in choices
    )


def buttons_for(
    proposal_id: int, kind: str, has_preference: bool = False, *, tomorrow: bool = False
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action, label in button_choices(kind, has_preference, tomorrow=tomorrow):
        view.add_item(MealButton(proposal_id, action, label=label))
    return view


class MealBot(discord.Client):
    def __init__(self, meals: MealService, channel_id: int, owner_id: int):
        super().__init__(
            intents=discord.Intents(
                guilds=True, guild_messages=True, message_content=True
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.meals = meals
        self.channel_id = channel_id
        self.owner_id = owner_id
        self.kakao_warning: str | None = None

    async def setup_hook(self) -> None:
        self.add_dynamic_items(MealButton, HouseholdButton, WeeklyButton)
        self.meal_timer.start()
        self.model_retry_timer.start()
        if self.meals.board:
            self.board_timer.start()
        if self.meals.kakao:
            self.kakao_timer.start()

    async def send_weekly_notices(self, channel: discord.TextChannel) -> None:
        while notice := await asyncio.to_thread(self.meals.weekly.take_notice):
            ident, content = notice
            succeeded = False
            try:
                target = await asyncio.to_thread(
                    self.meals.weekly.notice_target, ident, datetime.now(KST).date()
                )
                parts = discord_weekly_parts(content)
                for index, part in enumerate(parts, start=1):
                    if target and index == len(parts):
                        sent = await channel.send(
                            part,
                            suppress_embeds=True,
                            view=weekly_buttons(target),
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    else:
                        sent = await channel.send(part, suppress_embeds=True)
                    if target:
                        await asyncio.to_thread(
                            self.meals.weekly.record_notice_message, sent.id, target
                        )
                succeeded = True
            finally:
                await asyncio.to_thread(
                    self.meals.weekly.finish_notice, ident, succeeded
                )

    def private_channel(self) -> discord.TextChannel:
        channel = self.get_channel(self.channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise ChannelUnavailable(
                "대상은 봇이 볼 수 있는 서버 텍스트 채널이어야 합니다."
            )
        if channel.permissions_for(channel.guild.default_role).view_channel:
            raise ChannelUnavailable(
                "모든 멤버에게 공개된 채널에는 식단을 보내지 않습니다."
            )
        me = channel.guild.me
        permissions = channel.permissions_for(me) if me is not None else None
        if (
            not permissions
            or not permissions.view_channel
            or not permissions.send_messages
        ):
            raise ChannelUnavailable(
                "봇에 채널 보기 및 메시지 보내기 권한이 필요합니다."
            )
        return channel

    async def send_meal(self, message: dict[str, Any], content: str) -> int:
        kind = message["kind"]
        event = None
        now = datetime.now(KST)
        if kind in ("menu", "shopping", BREAKFAST_REMINDER):
            event = MealEvent.model_validate(message["payload"]["event"])
            if kind in ("menu", BREAKFAST_REMINDER) and self.meals.board:
                reason = await asyncio.to_thread(self.meals.board.hold_reason, event)
                if reason:
                    raise DeliverySkipped(reason)
            if self.meals.mode == "live":
                if kind == BREAKFAST_REMINDER:
                    at = breakfast_reminder_at(now)
                    eligible = at is not None and event == MealEvent.breakfast_for(
                        at.date()
                    )
                else:
                    scheduled_today = now.date() == event.scheduled_at.date()
                    responding_on_meal_day = now.date() == event.meal_date and (
                        kind == "shopping" or bool(message.get("follows_sent_menu"))
                    )
                    eligible = (
                        event == MealEvent.matching(event.scheduled_at)
                        and now >= event.scheduled_at
                        and (scheduled_today or responding_on_meal_day)
                    )
                if not eligible:
                    raise DeliverySkipped("알림 시각이 지나 발송하지 않았어요.")
        channel = self.private_channel()
        if kind == "clarification":
            sent = await channel.send(content, nonce=message["nonce"])
            return sent.id
        if kind == "household":
            view = discord.ui.View(timeout=None)
            for confirm, _ in HOUSEHOLD_BUTTONS:
                view.add_item(HouseholdButton(message["id"], confirm))
        else:
            if kind == BREAKFAST_REMINDER:
                # An answer can arrive after the outbox was claimed.
                state = self.meals.store.proposal_state(message["proposal_id"])
                if state not in ("offered", "accepted"):
                    raise DeliverySkipped(REMINDER_HELD)
                if state == "accepted":
                    content = format_breakfast_reminder(
                        message["payload"], confirmed=True
                    )
                    content, recipe_view = meal_recipe(
                        content, message["payload"]["menu"]
                    )
                    if recipe_view is None:
                        sent = await channel.send(content, nonce=message["nonce"])
                    else:
                        sent = await channel.send(
                            content, view=recipe_view, nonce=message["nonce"]
                        )
                    return sent.id
            view = buttons_for(
                message["proposal_id"],
                kind,
                bool(message["payload"].get("preference")),
                tomorrow=event is not None and event.meal_date > now.date(),
            )
        if kind in ("menu", BREAKFAST_REMINDER):
            content, view = meal_recipe(content, message["payload"]["menu"], view)
        assert view is not None
        sent = await channel.send(
            content,
            view=view,
            nonce=message["nonce"],
        )
        return sent.id

    async def on_message(self, message: discord.Message) -> None:
        reference = message.reference
        if (
            message.author.bot
            or message.type
            not in (discord.MessageType.default, discord.MessageType.reply)
            or not can_answer(
                message.author.id, message.channel.id, self.owner_id, self.channel_id
            )
            or (message.type == discord.MessageType.default and reference is not None)
            or not message.content.strip()
        ):
            return
        if message.type == discord.MessageType.reply and (
            reference is None
            or reference.channel_id != self.channel_id
            or reference.message_id is None
        ):
            return
        reference_id = reference.message_id if reference is not None else None
        try:
            channel = self.private_channel()
            if self.meals.weekly_mode:
                reply = await asyncio.to_thread(
                    self.meals.weekly_text,
                    message.id,
                    message.content,
                    datetime.now(KST),
                    reference_id=reference_id,
                )
                if reply is not None:
                    await channel.send(reply)
                    await self.send_weekly_notices(channel)
                    return
            changed = await asyncio.to_thread(
                self.meals.handle_text,
                message.id,
                message.content,
                reference_id=reference_id
                if message.type == discord.MessageType.reply
                else None,
            )
            if changed:
                await dispatch_pending(self.meals.store, self.send_meal)
        except ProposalUnavailable as exc:
            await channel.send(str(exc))
        except ChannelUnavailable:
            return
        except Exception as exc:  # noqa: BLE001 — do not log provider responses or private replies.
            log.warning("Discord 글 답장 처리 오류 (%s)", type(exc).__name__)

    @tasks.loop(seconds=10)
    async def meal_timer(self) -> None:
        if not self.is_ready():
            return
        now = datetime.now(KST)
        event = MealEvent.matching(now)
        reminder_at = breakfast_reminder_at(now)
        try:
            if event:
                try:
                    self.private_channel()
                except ChannelUnavailable as exc:
                    self.meals.hold(event, str(exc))
                else:
                    await asyncio.to_thread(self.meals.scheduled, event)
            elif reminder_at is not None:
                unavailable = None
                try:
                    self.private_channel()
                except ChannelUnavailable as exc:
                    unavailable = str(exc)
                await asyncio.to_thread(
                    self.meals.queue_breakfast_reminder,
                    reminder_at,
                    unavailable=unavailable,
                )
            await dispatch_pending(self.meals.store, self.send_meal)
            try:
                channel = self.private_channel()
            except ChannelUnavailable:
                return
            try:
                if self.meals.weekly_mode:
                    await asyncio.to_thread(self.meals.advance_weekly, now)
            finally:
                await self.send_weekly_notices(channel)
        except Exception as exc:  # noqa: BLE001 — one failed tick must not stop future meal notifications.
            log.warning("시각 이벤트 처리 보류 (%s)", type(exc).__name__)

    @tasks.loop(seconds=10)
    async def model_retry_timer(self) -> None:
        if not self.is_ready():
            return
        try:
            await asyncio.to_thread(self.meals.run_model_retry, datetime.now(KST))
        except Exception as exc:  # noqa: BLE001 — keep provider response data out of logs.
            log.warning("모델 재시도 처리 보류 (%s)", type(exc).__name__)

    @model_retry_timer.before_loop
    async def wait_for_model_retry(self) -> None:
        await self.wait_until_ready()

    @meal_timer.before_loop
    async def wait_for_channel(self) -> None:
        await self.wait_until_ready()
        try:
            channel = self.private_channel()
            if self.kakao_warning:
                await channel.send(
                    f"카카오톡 알림 설정을 확인해 주세요. {self.kakao_warning}"
                )
        except ChannelUnavailable as exc:
            log.warning("Discord 채널 설정 확인 필요. %s", exc)
        except (discord.HTTPException, OSError):
            log.warning("카카오 설정 문제를 Discord에 알리지 못했어요.")

    @tasks.loop(seconds=10)
    async def board_timer(self) -> None:
        board = self.meals.board
        if not self.is_ready() or board is None:
            return
        try:
            await asyncio.to_thread(board.poll, datetime.now(KST))
            channel = self.private_channel()
            while notice := await asyncio.to_thread(board.take_notice):
                ident, content = notice
                sent = False
                try:
                    await channel.send(content)
                    sent = True
                finally:
                    await asyncio.to_thread(board.finish_notice, ident, sent)
        except ChannelUnavailable:
            return
        except Exception as exc:  # noqa: BLE001 — keep provider errors and private input out of logs.
            log.warning("노션 보드 처리 보류 (%s)", type(exc).__name__)

    @board_timer.before_loop
    async def wait_for_board(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=10)
    async def kakao_timer(self) -> None:
        kakao = self.meals.kakao
        if not self.is_ready() or kakao is None:
            return
        try:
            await asyncio.to_thread(self.meals.queue_kakao_at, datetime.now(KST))
            while result := await asyncio.to_thread(
                kakao.deliver_one, datetime.now(KST)
            ):
                if isinstance(result, KakaoFailure) and result.discord_fallback:
                    try:
                        await self.private_channel().send(result.discord_text)
                    except (ChannelUnavailable, discord.HTTPException, OSError):
                        log.warning("카카오 알림 실패를 Discord에 알리지 못했어요.")
        except Exception as exc:  # noqa: BLE001 — never expose provider data or stop later reminders.
            log.warning("카카오 알림 처리 보류 (%s)", type(exc).__name__)

    async def close(self) -> None:
        self.meal_timer.cancel()
        self.model_retry_timer.cancel()
        self.board_timer.cancel()
        self.kakao_timer.cancel()
        await super().close()
