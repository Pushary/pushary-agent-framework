from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from agent_framework import (
    Agent,
    BaseChatClient,
    ChatResponse,
    Content,
    FunctionInvocationLayer,
    Message,
    tool,
)
from pushary import PusharyServer

API_KEY = "pk_test.sk_test"


class ScriptedChatClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    def __init__(self, turns: Sequence[Message]) -> None:
        super().__init__()
        self.turns = list(turns)
        self.requests: list[list[Message]] = []

    def _inner_get_response(self, *, messages: Sequence[Message], stream: bool, options: Any, **kwargs: Any) -> Any:
        async def respond() -> ChatResponse[Any]:
            self.requests.append(list(messages))
            return ChatResponse(messages=[self.turns.pop(0)])

        return respond()


def tool_call(call_id: str, arguments: dict[str, Any], name: str = "issue_refund") -> Message:
    return Message("assistant", [Content.from_function_call(call_id=call_id, name=name, arguments=json.dumps(arguments))])


class Refunds:
    def __init__(self) -> None:
        self.issued: list[tuple[str, float]] = []

    def agent(self, turns: Sequence[Message]) -> tuple[Agent[Any], ScriptedChatClient]:
        issued = self.issued

        @tool(approval_mode="always_require")
        def issue_refund(order_id: str, amount: float) -> str:
            """Refund an order."""
            issued.append((order_id, amount))
            return f"refunded {order_id}"

        client = ScriptedChatClient(turns)
        return Agent(client=client, tools=[issue_refund]), client


Route = Callable[[str, str, dict[str, Any] | None, dict[str, Any] | None], dict[str, Any]]


class FakePusharyServer(PusharyServer):
    route: Route
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        FakePusharyServer.calls.append((method, path, body))
        return FakePusharyServer.route(method, path, body, params)


def requires_human(method: str, path: str) -> dict[str, Any] | None:
    if (method, path) == ("POST", "/authorize"):
        return {"verdict": "requires_human"}
    return None


def decision_answered(value: Any, *, status: str = "answered") -> Route:
    def route(method: str, path: str, body: dict[str, Any] | None, params: dict[str, Any] | None) -> dict[str, Any]:
        policy = requires_human(method, path)
        if policy is not None:
            return policy
        if (method, path) == ("POST", "/decisions"):
            return {"decisionId": "dec_1", "status": "pending", "type": "confirm"}
        return {"decisionId": "dec_1", "status": status, "answered": status == "answered", "value": value, "type": "confirm"}

    return route


def decision_created(created: dict[str, Any]) -> Route:
    def route(method: str, path: str, body: dict[str, Any] | None, params: dict[str, Any] | None) -> dict[str, Any]:
        policy = requires_human(method, path)
        if policy is not None:
            return policy
        if (method, path) == ("POST", "/decisions"):
            return created
        return {"decisionId": "dec_1", "status": "pending", "answered": False, "value": None, "type": "confirm"}

    return route


def decisions_created(calls: list[tuple[str, str, dict[str, Any] | None]]) -> list[dict[str, Any]]:
    return [body or {} for method, path, body in calls if (method, path) == ("POST", "/decisions")]


class FakeMcpTool:
    def __init__(self, replies: dict[str, list[Any]]) -> None:
        self.replies = {name: list(values) for name, values in replies.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, tool_name: str, **kwargs: Any) -> str | list[Content]:
        self.calls.append((tool_name, kwargs))
        queue = self.replies[tool_name]
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            return reply
        return [Content.from_text(json.dumps(reply))]


class SteppingClock:
    def __init__(self, step_seconds: float) -> None:
        self.now = 0.0
        self.step_seconds = step_seconds

    def __call__(self) -> float:
        current = self.now
        self.now += self.step_seconds
        return current
