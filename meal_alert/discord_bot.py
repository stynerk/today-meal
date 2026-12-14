import asyncio
import logging
import re
from datetime import datetime
from typing import Any, cast

import discord
from discord.ext import tasks

from .delivery import DeliverySkipped, dispatch_pending
from .domain import KST, MealEvent
from .service import MealService, ProposalUnavailable
from .state import Action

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
    "skip": "오늘 제안을 건너뛰었어요.",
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


class MealButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"meal-alert:(?P<proposal>\d+):(?P<action>accept|alternate|skip|approve|decline|remember|once)",
):
    def __init__(self, proposal_id: int, action: Action):
        super().__init__(
            discord.ui.Button(
                label=ACTION_LABELS[action],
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


def button_choices(
    kind: str, has_preference: bool = False
) -> tuple[tuple[Action, str], ...]:
    if kind == "shopping":
        return SHOPPING_BUTTONS
    return MENU_BUTTONS + PREFERENCE_BUTTONS if has_preference else MENU_BUTTONS


def buttons_for(
    proposal_id: int, kind: str, has_preference: bool = False
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action, _ in button_choices(kind, has_preference):
        view.add_item(MealButton(proposal_id, action))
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

    async def setup_hook(self) -> None:
        self.add_dynamic_items(MealButton, HouseholdButton)
        self.meal_timer.start()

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
        if self.meals.mode == "live" and message["kind"] in ("menu", "shopping"):
            event = MealEvent.model_validate(message["payload"]["event"])
            now = datetime.now(KST)
            if (
                event != MealEvent.matching(event.scheduled_at)
                or event.meal_date != now.date()
                or now < event.scheduled_at
            ):
                raise DeliverySkipped(
                    "오늘의 알림 시각에 해당하지 않아 발송하지 않았어요."
                )
        channel = self.private_channel()
        if message["kind"] == "clarification":
            sent = await channel.send(content, nonce=message["nonce"])
            return sent.id
        if message["kind"] == "household":
            view = discord.ui.View(timeout=None)
            for confirm, _ in HOUSEHOLD_BUTTONS:
                view.add_item(HouseholdButton(message["id"], confirm))
        else:
            view = buttons_for(
                message["proposal_id"],
                message["kind"],
                bool(message["payload"].get("preference")),
            )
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
        event = MealEvent.matching(datetime.now(KST))
        try:
            if event:
                try:
                    self.private_channel()
                except ChannelUnavailable as exc:
                    self.meals.hold(event, str(exc))
                else:
                    await asyncio.to_thread(self.meals.scheduled, event)
            await dispatch_pending(self.meals.store, self.send_meal)
        except Exception as exc:  # noqa: BLE001 — one failed tick must not stop future meal notifications.
            log.warning("시각 이벤트 처리 보류 (%s)", type(exc).__name__)

    @meal_timer.before_loop
    async def wait_for_channel(self) -> None:
        await self.wait_until_ready()
        try:
            self.private_channel()
        except ChannelUnavailable as exc:
            log.warning("Discord 채널 설정 확인 필요. %s", exc)

    async def close(self) -> None:
        self.meal_timer.cancel()
        await super().close()
