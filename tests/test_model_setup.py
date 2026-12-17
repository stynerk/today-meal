import unittest
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from pydantic import Field

from meal_alert.model_setup import adapt_model, relax_forced_tool_choice


@tool
def read_week_context() -> str:
    """Read the synthetic week."""
    return "{}"


class RecordingModel(GenericFakeChatModel):
    """Fake chat model that rejects forced tool choice like recent Claude models."""

    choices: list[Any] = Field(default_factory=list)

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        if tool_choice not in (None, "auto", "none"):
            raise ValueError("tool_choice: type tool and any are not supported")
        self.choices.append(tool_choice)
        return self


def recording_model() -> RecordingModel:
    return RecordingModel(messages=iter([AIMessage(content="")]))


class ModelSetupTests(unittest.TestCase):
    def test_forced_choices_become_auto(self):
        model = relax_forced_tool_choice(recording_model())
        for choice in ("any", "required", "read_week_context", {"type": "tool"}):
            model.bind_tools([read_week_context], tool_choice=choice)
        model.bind_tools([read_week_context])
        model.bind_tools([read_week_context], tool_choice="none")
        self.assertEqual(model.choices, ["auto", "auto", "auto", "auto", None, "none"])

    def test_only_anthropic_models_are_adapted(self):
        anthropic = adapt_model("anthropic:claude-test", recording_model())
        anthropic.bind_tools([read_week_context], tool_choice="any")
        self.assertEqual(anthropic.choices, ["auto"])
        other = adapt_model("google_genai:gemini-test", recording_model())
        with self.assertRaises(ValueError):
            other.bind_tools([read_week_context], tool_choice="any")


if __name__ == "__main__":
    unittest.main()
