"""Tests for _execute_tool's error normalization in the chat engine.

Every failure mode (unknown tool, invalid args, tool raising) must come back
as a ToolOutput error result so the chat stream can continue. Neither the
result nor the log line may include the raw exception text, which can hold
a litigant's answer.
"""

from uuid import UUID

import pytest
from pydantic import field_validator
from pydantic_core import PydanticCustomError

from litigant_portal.agents.base import Tool, ToolOutput
from litigant_portal.agents.tools.record_fact import RecordFact
from litigant_portal.app.services.chat_engine import _execute_tool

THREAD_ID = UUID(int=1)
CANARY = "CANARY-123-45-6789"


class EchoTool(Tool):
    greeting: str

    def __call__(self, *, thread_id) -> ToolOutput:
        return ToolOutput(
            result=f"{self.greeting} on {thread_id}",
            render_data={"greeting": self.greeting},
            refresh_system_prompt=True,
            cost=0.25,
        )


class ExplodingTool(Tool):
    def __call__(self, *, thread_id) -> ToolOutput:
        raise RuntimeError(CANARY)


class ValidatingTool(Tool):
    value: str

    @field_validator("value")
    @classmethod
    def _reject(cls, value):
        raise ValueError(f"bad value {value}")

    def __call__(self, *, thread_id) -> ToolOutput:
        return ToolOutput(result="unreachable")


class CustomErrorTool(Tool):
    value: str

    @field_validator("value")
    @classmethod
    def _reject(cls, value):
        raise PydanticCustomError("bad_value", "bad {v}", {"v": value})

    def __call__(self, *, thread_id) -> ToolOutput:
        return ToolOutput(result="unreachable")


def test_unknown_tool_returns_error_output():
    output = _execute_tool(
        tool_class=None, args={}, thread_id=THREAD_ID, name="NoSuchTool"
    )
    assert output.result == "Error: Unknown tool: NoSuchTool"


def test_invalid_args_return_error_output():
    output = _execute_tool(
        tool_class=EchoTool,
        args={"greeting": {"not": "a string"}},
        thread_id=THREAD_ID,
        name="EchoTool",
    )
    assert output.result.startswith("Error: ")
    assert "greeting" in output.result


def test_extra_args_are_accepted_not_errors():
    # Pins Tool's extra="allow" (agents/base.py): a hallucinated argument
    # name is silently ignored, not normalized to an error. If extras
    # should be rejected instead, this test is the one to flip.
    output = _execute_tool(
        tool_class=EchoTool,
        args={"greeting": "hello", "made_up_arg": True},
        thread_id=THREAD_ID,
        name="EchoTool",
    )
    assert output.result == f"hello on {THREAD_ID}"


def test_raising_tool_returns_error_type_only():
    output = _execute_tool(
        tool_class=ExplodingTool,
        args={},
        thread_id=THREAD_ID,
        name="ExplodingTool",
    )
    assert output.result == "Error: the tool failed (RuntimeError)."


def test_bad_record_fact_call_names_the_field():
    output = _execute_tool(
        tool_class=RecordFact,
        args={"facts": CANARY},
        thread_id=THREAD_ID,
        name="RecordFact",
    )
    assert output.result == "Error: facts: dict_type"


def test_custom_validator_error_returns_error_type_only():
    output = _execute_tool(
        tool_class=ValidatingTool,
        args={"value": CANARY},
        thread_id=THREAD_ID,
        name="ValidatingTool",
    )
    assert output.result == "Error: value: value_error"


@pytest.mark.parametrize(
    ("tool_class", "args"),
    [
        (RecordFact, {"facts": CANARY}),
        (RecordFact, {"facts": {"a": 1}, "evidence": {CANARY: "x"}}),
        (ValidatingTool, {"value": CANARY}),
        (CustomErrorTool, {"value": CANARY}),
        (ExplodingTool, {}),
    ],
    ids=[
        "bad-record-fact-call",
        "value-as-dict-key",
        "custom-validator",
        "custom-error-type",
        "tool-raises",
    ],
)
def test_tool_error_keeps_the_value_out_of_result_and_logs(
    tool_class, args, log_output
):
    output = _execute_tool(
        tool_class=tool_class, args=args, thread_id=THREAD_ID, name="AnyTool"
    )
    logs = log_output()
    assert CANARY not in output.result
    assert "Chat tool failed" in logs
    assert CANARY not in logs


def test_successful_tool_output_passes_through():
    output = _execute_tool(
        tool_class=EchoTool,
        args={"greeting": "hello"},
        thread_id=THREAD_ID,
        name="EchoTool",
    )
    assert output.result == f"hello on {THREAD_ID}"
    assert output.render_data == {"greeting": "hello"}
    assert output.refresh_system_prompt is True
    assert output.cost == 0.25


def test_error_output_keeps_toploop_defaults():
    output = _execute_tool(
        tool_class=ExplodingTool,
        args={},
        thread_id=THREAD_ID,
        name="ExplodingTool",
    )
    assert output.render_data is None
    assert output.refresh_system_prompt is False
    assert output.cost == 0.0
