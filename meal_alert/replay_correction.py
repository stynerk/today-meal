import json
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from .decision import ReplayModel
from .domain import MealProposal, MealRevision

DURABLE_REPLY = "브로콜리는 늘 작은 접시에 따로 둬요. 단호박도 더해 주세요."
TEMPORARY_REPLY = "오늘은 브로콜리를 따로 담아 주세요."
SEPARATE_BROCCOLI = "브로콜리는 별도 접시에 냅니다."


class CorrectionReplayModel(ReplayModel):
    """Simulate responses from the actual read_household tool result."""

    responses: list[BaseMessage] = Field(default_factory=list)
    follow_up: bool = False

    def _generate(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any
    ) -> ChatResult:
        result = next(
            (
                message.content
                for message in reversed(messages)
                if isinstance(message, ToolMessage) and message.name == "read_household"
            ),
            None,
        )
        if isinstance(result, str):
            data = json.loads(result)
            proposal = self.proposal(data)
            tool_call = {
                "name": type(proposal).__name__,
                "args": proposal.model_dump(mode="json"),
                "id": "meal-output",
            }
        else:
            tool_call = {"name": "read_household", "args": {}, "id": "pantry-read"}
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content="", tool_calls=[tool_call]))
            ]
        )

    def proposal(self, data: dict[str, Any]) -> MealProposal:
        if correction := data.get("correction"):
            durable = correction["reply"] == DURABLE_REPLY
            return MealRevision(
                menu=correction["original"]["menu"],
                minutes=15,
                reason="덮밥은 그대로 두고 브로콜리를 곁들임으로 분리했어요.",
                steps=[
                    "두부와 양파를 익혀 밥에 얹어요.",
                    *(["단호박을 쪄서 덮밥에 더해요."] if durable else []),
                    "브로콜리를 데쳐 별도 접시에 내요.",
                ],
                ingredients=["밥", "양파", "두부", "브로콜리"]
                + (["단호박"] if durable else []),
                preference=SEPARATE_BROCCOLI if durable else None,
                preference_evidence="브로콜리는 늘 작은 접시에 따로 둬요"
                if durable
                else None,
            )
        separate = self.follow_up and SEPARATE_BROCCOLI in data["preferences"]
        menu = "두부 양파 덮밥"
        if separate:
            menu = "두부 양파 덮밥과 데친 브로콜리"
        elif self.follow_up:
            menu = "양파 브로콜리 덮밥"
        return MealProposal(
            menu=menu,
            minutes=15,
            reason="가상 재고의 양파와 브로콜리를 활용해요.",
            steps=[
                "양파와 두부를 익혀 밥에 얹어요.",
                "브로콜리를 데쳐 별도 접시에 내요."
                if separate
                else "브로콜리를 밥에 섞어요.",
            ],
            ingredients=["밥", "양파", "두부", "브로콜리"],
        )
