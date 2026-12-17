"""Adjust provider quirks the agent cannot configure."""

from typing import Any

KEEP_TOOL_CHOICE = (None, "auto", "none")


def relax_forced_tool_choice(model: Any) -> Any:
    """Turn forced tool choice into "auto" for models that reject it.

    Recent Claude models answer 400 to tool_choice "any"/"tool", which the agent's
    structured-output tool sends. The prompts already ask for the structured result,
    and the app still validates that the read tool ran and that the response parsed.
    """
    original = model.bind_tools

    def bind_tools(tools: Any, *, tool_choice: Any = None, **kwargs: Any) -> Any:
        if tool_choice not in KEEP_TOOL_CHOICE:
            tool_choice = "auto"
        return original(tools, tool_choice=tool_choice, **kwargs)

    # Pydantic chat models keep instance attributes in __dict__, which shadows the method.
    object.__setattr__(model, "bind_tools", bind_tools)
    return model


def adapt_model(name: str, model: Any) -> Any:
    if name.startswith("anthropic:"):
        return relax_forced_tool_choice(model)
    return model
