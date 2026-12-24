from __future__ import annotations

import asyncio
from typing import Any

import pytest
from agent_framework import FunctionalWorkflowAgent, Message, workflow
from pushary import adapters

from pushary_agent_framework import Approver, customer_approver, resolve_approvals, run_with_approvals
from tests.fakes import API_KEY, FakePusharyServer, Refunds, requires_human, tool_call


class RememberedAnswers:
    def __init__(self) -> None:
        self.answer = "yes"
        self.stored: dict[str, str] = {}

    def __call__(
        self, method: str, path: str, body: dict[str, Any] | None, params: dict[str, Any] | None,
    ) -> dict[str, Any]:
        policy = requires_human(method, path)
        if policy is not None:
            return policy
        answer = self.stored.setdefault((body or {})["idempotencyKey"], self.answer)
        return {"decisionId": "dec_1", "status": "answered", "answered": True, "value": answer, "type": "confirm"}

    @property
    def times_asked(self) -> int:
        return len(self.stored)


@pytest.fixture
def phone(monkeypatch: pytest.MonkeyPatch) -> RememberedAnswers:
    answers = RememberedAnswers()
    monkeypatch.setattr(FakePusharyServer, "calls", [])
    monkeypatch.setattr(FakePusharyServer, "route", answers, raising=False)
    monkeypatch.setattr(adapters, "PusharyServer", FakePusharyServer)
    monkeypatch.setenv("PUSHARY_API_KEY", API_KEY)
    return answers


def refund_turns() -> list[Message]:
    return [
        tool_call("functions.issue_refund:0", {"order_id": "o_1", "amount": 48}),
        Message("assistant", ["Finished."]),
    ]


async def refund_resolving_each_request(approver: Approver) -> list[tuple[str, float]]:
    refunds = Refunds()
    agent, _ = refunds.agent(refund_turns())
    session = agent.create_session()
    response = await agent.run("Refund o_1", session=session)
    approvals = await resolve_approvals(response, approver)
    await agent.run(approvals.message(), session=session)
    return refunds.issued


async def refund_running_with_approvals(approver: Approver) -> list[tuple[str, float]]:
    refunds = Refunds()
    agent, _ = refunds.agent(refund_turns())
    await run_with_approvals(agent, "Refund o_1", approver=approver, session=agent.create_session())
    return refunds.issued


@pytest.mark.parametrize("conversation", [refund_resolving_each_request, refund_running_with_approvals])
def test_a_no_in_a_second_conversation_blocks_the_tool(phone: RememberedAnswers, conversation: Any) -> None:
    approver = customer_approver("customer_7", timeout_seconds=1)
    assert asyncio.run(conversation(approver)) == [("o_1", 48.0)]
    phone.answer = "no"
    assert asyncio.run(conversation(approver)) == []
    assert phone.times_asked == 2


def refund_workflow(refunded: list[str]) -> FunctionalWorkflowAgent:
    @workflow
    async def refund(order_id: str, ctx: Any) -> str:
        if not await ctx.request_info({"order_id": order_id}, bool):
            return "not refunded"
        refunded.append(order_id)
        return "refunded"

    return refund.build().as_agent()


async def run_refund_workflow(approver: Approver, run_id: Any = "") -> list[str]:
    refunded: list[str] = []
    agent = refund_workflow(refunded)
    response = await agent.run("o_1")
    approvals = await resolve_approvals(response, approver, run_id=run_id)
    await agent.run(responses={outcome.request_id: outcome.approved for outcome in approvals.outcomes})
    return refunded


@pytest.mark.parametrize("run_id", ["", " ", None])
def test_a_no_in_a_second_workflow_run_blocks_the_step(phone: RememberedAnswers, run_id: Any) -> None:
    approver = customer_approver("customer_7", timeout_seconds=1)
    assert asyncio.run(run_refund_workflow(approver, run_id)) == ["o_1"]
    phone.answer = "no"
    assert asyncio.run(run_refund_workflow(approver, run_id)) == []
    assert phone.times_asked == 2


@pytest.mark.parametrize("run_id", ["run_1", 42])
def test_the_same_run_id_reuses_the_answer(phone: RememberedAnswers, run_id: Any) -> None:
    approver = customer_approver("customer_7", timeout_seconds=1)
    asyncio.run(run_refund_workflow(approver, run_id))
    phone.answer = "no"
    assert asyncio.run(run_refund_workflow(approver, run_id)) == ["o_1"]
    assert phone.times_asked == 1


def test_a_run_id_the_app_forgot_to_await_approves_nothing(phone: RememberedAnswers) -> None:
    async def run_id_of_chat() -> str:
        return "run_1"

    approver = customer_approver("customer_7", timeout_seconds=1)
    forgotten = run_id_of_chat()
    with pytest.raises(ValueError):
        asyncio.run(run_refund_workflow(approver, forgotten))
    forgotten.close()
    assert phone.times_asked == 0


def test_resolving_one_response_twice_asks_once(phone: RememberedAnswers) -> None:
    approver = customer_approver("customer_7", timeout_seconds=1)

    async def resolve_twice() -> None:
        agent, _ = Refunds().agent(refund_turns())
        response = await agent.run("Refund o_1", session=agent.create_session())
        await resolve_approvals(response, approver)
        await resolve_approvals(response, approver)

    asyncio.run(resolve_twice())
    assert phone.times_asked == 1
