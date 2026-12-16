from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Sequence
from typing import Any
from unittest.mock import patch

from agent_framework import (
    Agent,
    BaseChatClient,
    ChatResponse,
    Content,
    FunctionInvocationLayer,
    Message,
    tool,
)

from pushary_agent_framework import customer_approver, run_with_approvals

DEMO_KEY = "pk_demo.sk_demo"


class ScriptedModel(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    def __init__(self, turns: Sequence[Message]) -> None:
        super().__init__()
        self.turns = list(turns)

    def _inner_get_response(
        self, *, messages: Sequence[Message], stream: bool, options: Any, **kwargs: Any,
    ) -> Awaitable[ChatResponse[Any]]:
        async def respond() -> ChatResponse[Any]:
            return ChatResponse(messages=[self.turns.pop(0)])

        return respond()


def answering_phone(answer: str) -> Any:
    def transport(_client: object, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == "/authorize":
            return {"verdict": "requires_human"}
        if method == "POST":
            print(f"Phone shows: {kwargs['body']['question']}")
            return {"decisionId": "dec_demo", "status": "pending", "type": "confirm"}
        return {"decisionId": "dec_demo", "status": "answered", "answered": True, "value": answer, "type": "confirm"}

    return transport


async def demo(answer: str) -> None:
    refunds: list[str] = []

    @tool(approval_mode="always_require")
    def issue_refund(order_id: str, amount: float) -> str:
        """Refund an order."""
        refunds.append(order_id)
        return f"Refunded {amount} on {order_id}."

    model = ScriptedModel([
        Message("assistant", [Content.from_function_call(
            call_id="call_1", name="issue_refund", arguments=json.dumps({"order_id": "order_123", "amount": 48}),
        )]),
        Message("assistant", ["Done."]),
    ])
    agent = Agent(client=model, tools=[issue_refund])

    with patch("pushary.client.PusharyServer._request", answering_phone(answer)):
        approver = customer_approver("customer_demo", agent_name="Acme support", timeout_seconds=5, api_key=DEMO_KEY)
        run = await run_with_approvals(agent, "Refund order_123", approver=approver, session=agent.create_session())

    assert refunds == (["order_123"] if answer == "yes" else [])
    print(f"Answer {answer!r}: {len(refunds)} refund ran. Approved: {run.rounds[0].all_approved}.")


if __name__ == "__main__":
    asyncio.run(demo("yes"))
    asyncio.run(demo("no"))
