"""Tests for the chat tool-call bridge."""

from __future__ import annotations

from types import SimpleNamespace
import unittest

from ditty.chat import SongCoach
from ditty.cost import SessionCost
from ditty.tools import SPECS, ToolRunner, gemini_tool


def _response(text: str, calls: list[tuple[str, dict[str, object]]] | None = None):
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[SimpleNamespace(text=text)],
                )
            )
        ],
        usage_metadata=SimpleNamespace(
            prompt_token_count=11,
            candidates_token_count=7,
            thoughts_token_count=2,
        ),
        function_calls=[
            SimpleNamespace(name=name, args=args) for name, args in (calls or [])
        ],
    )


class ToolRunnerTests(unittest.TestCase):
    def test_generated_tool_schema_is_strict(self) -> None:
        tool = gemini_tool()
        names = [decl.name for decl in tool.function_declarations]
        self.assertEqual(names, [spec.name for spec in SPECS])

        preview = next(d for d in tool.function_declarations if d.name == "generate_preview")
        schema = preview.parameters_json_schema
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["required"], ["reason"])
        self.assertEqual(schema["properties"]["reason"]["minLength"], 3)

    def test_runner_rejects_bad_arguments(self) -> None:
        runner = ToolRunner({spec.name: lambda _args, name=spec.name: {"ok": True, "tool": name} for spec in SPECS})
        result = runner.run("generate_preview", {"reason": "no\n"}, None)
        self.assertFalse(result["ok"])
        self.assertIn("reason", result["error"])
        self.assertNotIn("no\n", result["error"])


class _StubTools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def begin_turn(self) -> None:
        self.calls = []

    def run(self, name, raw_args, brief):
        self.calls.append((name, dict(raw_args or {})))
        return {"ok": True, "tool": name}


class _FakeCoach(SongCoach):
    def __init__(self, responses):
        super().__init__(client=SimpleNamespace(), cost=SessionCost(), debug=lambda _msg: None)
        self._responses = iter(responses)

    def _generate(self, contents, *, tools: bool = False, may_call: bool = True):
        return next(self._responses)


class SongCoachToolLoopTests(unittest.TestCase):
    def test_tool_calls_and_final_text_flow_through_coach(self) -> None:
        coach = _FakeCoach(
            [
                _response("Working on that.", [("show_cost", {})]),
                _response("All done."),
            ]
        )
        runner = _StubTools()
        turn = coach.send("Show me my cost.", tools=runner)

        self.assertEqual(runner.calls, [("show_cost", {})])
        self.assertEqual(turn.display_text, "All done.")
        self.assertEqual(turn.output_tokens, 14)
        self.assertEqual(turn.thinking_tokens, 4)


if __name__ == "__main__":
    unittest.main()
