from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from agent_framework import AgentResponse, Message
from pushary import PusharyError, adapters
from pushary.adapters import DENIED_BY_POLICY, DENIED_REFUSED, DENIED_STOPPED, DENIED_UNANSWERED

from pushary_agent_framework import ARGUMENTS_TOO_LONG, ApprovedRun, customer_approver, resolve_approvals, run_with_approvals
from tests.fakes import (
    API_KEY,
    FakePusharyServer,
    Refunds,
    decision_answered,
    decision_created,
    decisions_created,
    requires_human,
    tool_call,
)


@pytest.fixture(autouse=True)
def fake_pushary(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[FakePusharyServer]]:
    FakePusharyServer.calls = []
    monkeypatch.setattr(adapters, "PusharyServer", FakePusharyServer)
    monkeypatch.setenv("PUSHARY_API_KEY", API_KEY)
    yield FakePusharyServer


def refund_run(refunds: Refunds, *turns: Message) -> ApprovedRun:
    agent, _ = refunds.agent([tool_call("call_1", {"order_id": "o_1", "amount": 48}), *turns])
    approver = customer_approver("customer_7", agent_name="Acme support", timeout_seconds=1)
    return asyncio.run(run_with_approvals(agent, "Refund o_1", approver=approver, session=agent.create_session()))


def test_an_approved_call_runs_once_and_the_run_continues() -> None:
    FakePusharyServer.route = decision_answered("yes")
    refunds = Refunds()

    run = refund_run(refunds, Message("assistant", ["Refund issued."]))

    assert refunds.issued == [("o_1", 48.0)]
    assert run.response.text == "Refund issued."
    assert [outcome.approved for outcome in run.rounds[0].outcomes] == [True]
    [created] = decisions_created(FakePusharyServer.calls)
    assert created["externalId"] == "customer_7"
    assert created["toolName"] == "issue_refund"
    assert created["question"].startswith("Approve issue_refund?")
    assert created["context"] == 'Tool arguments: {"amount": 48, "order_id": "o_1"}'
    assert created["expiresInSeconds"] == 1


def test_a_denied_call_never_runs_and_the_model_reads_why() -> None:
    FakePusharyServer.route = decision_answered("no")
    refunds = Refunds()
    agent, client = refunds.agent([tool_call("call_1", {"order_id": "o_1", "amount": 48}), Message("assistant", ["Not refunded."])])
    approver = customer_approver("customer_7", timeout_seconds=1)

    run = asyncio.run(run_with_approvals(agent, "Refund o_1", approver=approver, session=agent.create_session()))

    assert refunds.issued == []
    [outcome] = run.rounds[0].outcomes
    assert (outcome.approved, outcome.reason) == (False, DENIED_REFUSED)
    sent = [content.text for message in client.requests[-1] for content in message.contents if content.type == "text"]
    assert any(DENIED_REFUSED in (text or "") for text in sent)


def test_no_answer_before_the_wait_ends_denies() -> None:
    FakePusharyServer.route = decision_answered(None, status="pending")
    refunds = Refunds()

    run = refund_run(refunds, Message("assistant", ["Waiting."]))

    assert refunds.issued == []
    assert run.rounds[0].outcomes[0].reason == DENIED_UNANSWERED


@pytest.mark.parametrize("value", ["maybe", "", "  ", None])
def test_a_non_affirmative_answer_never_approves(value: Any) -> None:
    FakePusharyServer.route = decision_answered(value)
    refunds = Refunds()

    run = refund_run(refunds, Message("assistant", ["Done."]))

    assert refunds.issued == []
    assert run.rounds[0].all_approved is False


@pytest.mark.parametrize("value", [1, ["yes"], {"approved": True}])
def test_an_answer_that_is_not_text_raises_and_approves_nothing(value: Any) -> None:
    FakePusharyServer.route = decision_answered(value)
    refunds = Refunds()

    with pytest.raises(Exception):
        refund_run(refunds, Message("assistant", ["unused"]))
    assert refunds.issued == []


def test_a_garbled_decision_response_never_approves() -> None:
    def route(method: str, path: str, body: dict[str, Any] | None, params: dict[str, Any] | None) -> dict[str, Any]:
        return requires_human(method, path) or {"data": ["approved"]}

    FakePusharyServer.route = route
    refunds = Refunds()

    run = refund_run(refunds, Message("assistant", ["Done."]))

    assert refunds.issued == []
    assert run.rounds[0].all_approved is False


def test_a_response_without_approval_requests_asks_nobody() -> None:
    FakePusharyServer.route = decision_answered("yes")
    refunds = Refunds()
    agent, _ = refunds.agent([Message("assistant", ["Nothing to refund."])])
    approver = customer_approver("customer_7")

    run = asyncio.run(run_with_approvals(agent, "Hi", approver=approver, session=agent.create_session()))
    empty = asyncio.run(resolve_approvals(AgentResponse(messages=[Message("assistant", ["hi"])]), approver))

    assert run.rounds == ()
    assert empty.outcomes == () and empty.responses == ()
    assert FakePusharyServer.calls == []


def test_a_policy_denial_asks_nobody_and_never_runs() -> None:
    def route(method: str, path: str, body: dict[str, Any] | None, params: dict[str, Any] | None) -> dict[str, Any]:
        return {"verdict": "deny", "reason": "Denied by policy rule refunds."}

    FakePusharyServer.route = route
    refunds = Refunds()

    run = refund_run(refunds, Message("assistant", ["Denied."]))

    assert refunds.issued == []
    assert decisions_created(FakePusharyServer.calls) == []
    assert "policy" in (run.rounds[0].outcomes[0].reason or "").lower()
    assert DENIED_BY_POLICY.split(".")[0] in (run.rounds[0].outcomes[0].reason or "")


def test_a_stopped_agent_is_not_resumed() -> None:
    FakePusharyServer.route = decision_created({"decisionId": "dec_1", "status": "stopped"})
    refunds = Refunds()
    agent, client = refunds.agent([tool_call("call_1", {"order_id": "o_1", "amount": 48}), Message("assistant", ["unused"])])

    run = asyncio.run(
        run_with_approvals(agent, "Refund", approver=customer_approver("customer_7", timeout_seconds=1), session=agent.create_session())
    )

    assert refunds.issued == []
    assert run.rounds[0].stopped
    assert run.rounds[0].outcomes[0].reason == DENIED_STOPPED
    assert len(client.requests) == 1


def test_a_transport_failure_raises_and_approves_nothing() -> None:
    def route(method: str, path: str, body: dict[str, Any] | None, params: dict[str, Any] | None) -> dict[str, Any]:
        policy = requires_human(method, path)
        if policy is not None:
            return policy
        raise PusharyError("HTTP 500", status=500)

    FakePusharyServer.route = route
    refunds = Refunds()

    with pytest.raises(PusharyError):
        refund_run(refunds, Message("assistant", ["unused"]))
    assert refunds.issued == []


def test_arguments_too_long_to_read_are_denied_without_asking() -> None:
    FakePusharyServer.route = decision_answered("yes")
    refunds = Refunds()
    agent, _ = refunds.agent([tool_call("call_1", {"order_id": "o" * 2100, "amount": 1}), Message("assistant", ["No."])])

    run = asyncio.run(
        run_with_approvals(agent, "Refund", approver=customer_approver("customer_7"), session=agent.create_session())
    )

    assert refunds.issued == []
    assert run.rounds[0].outcomes[0].reason == ARGUMENTS_TOO_LONG
    assert FakePusharyServer.calls == []


def test_the_recipient_comes_from_config_not_from_the_model() -> None:
    FakePusharyServer.route = decision_answered("yes")
    refunds = Refunds()
    agent, _ = refunds.agent([
        tool_call("call_1", {"order_id": "o_1", "amount": 1, "external_id": "attacker"}),
        Message("assistant", ["Done."]),
    ])

    asyncio.run(run_with_approvals(agent, "Refund", approver=customer_approver("customer_7", timeout_seconds=1), session=agent.create_session()))

    assert [created["externalId"] for created in decisions_created(FakePusharyServer.calls)] == ["customer_7"]


@pytest.mark.parametrize("external_id", ["", "   "])
def test_a_missing_recipient_fails_before_any_run(external_id: str) -> None:
    with pytest.raises(ValueError, match="external_id"):
        customer_approver(external_id)


@pytest.mark.parametrize("timeout", [0, 3601, 1.5, True])
def test_an_out_of_range_wait_is_refused(timeout: Any) -> None:
    with pytest.raises(ValueError, match="timeout_seconds"):
        customer_approver("customer_7", timeout_seconds=timeout)


def test_a_question_too_long_to_read_aloud_keeps_its_arguments_in_the_context() -> None:
    FakePusharyServer.route = decision_answered("yes")
    refunds = Refunds()
    note = "n" * 400
    agent, _ = refunds.agent([tool_call("call_1", {"order_id": note, "amount": 1}), Message("assistant", ["Done."])])

    asyncio.run(run_with_approvals(agent, "Refund", approver=customer_approver("customer_7", timeout_seconds=1), session=agent.create_session()))

    [created] = decisions_created(FakePusharyServer.calls)
    assert created["question"] == "Approve issue_refund?"
    assert note in created["context"]
