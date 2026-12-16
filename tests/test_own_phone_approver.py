from __future__ import annotations

import asyncio
from typing import Any

import pytest
from agent_framework import Message
from pushary.adapters import DENIED_REFUSED, DENIED_STOPPED, DENIED_UNANSWERED

from pushary_agent_framework import (
    NO_APPROVER_REACHED,
    UNREADABLE_ANSWER,
    ApprovedRun,
    own_phone_approver,
    run_with_approvals,
)
from tests.fakes import FakeMcpTool, Refunds, SteppingClock, tool_call

FINISHED = "Finished."
PENDING = {"correlationId": "q_1", "status": "pending", "answered": False, "nextAction": "wait_for_answer"}


def own_run(refunds: Refunds, mcp: FakeMcpTool, *, timeout_seconds: int = 300, clock: SteppingClock | None = None) -> ApprovedRun:
    agent, _ = refunds.agent([tool_call("call_1", {"order_id": "o_1", "amount": 48}), Message("assistant", [FINISHED])])
    approver = own_phone_approver(
        mcp, agent_name="Refund bot", timeout_seconds=timeout_seconds, clock=clock or SteppingClock(0.0),
    )
    return asyncio.run(run_with_approvals(agent, "Refund o_1", approver=approver, session=agent.create_session()))


def test_a_yes_on_your_own_phone_runs_the_tool() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [{"status": "answered", "answered": True, "value": "yes"}],
    })
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == [("o_1", 48.0)]
    [outcome] = run.rounds[0].outcomes
    assert outcome.approved
    ask_name, ask = mcp.calls[0]
    assert ask_name == "ask_user"
    assert ask["type"] == "confirm" and ask["agentName"] == "Refund bot" and ask["wait"] is False
    assert ask["question"] == 'Approve issue_refund? Tool arguments: {"amount": 48, "order_id": "o_1"}'


def test_a_no_never_runs_the_tool() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [{"correlationId": "q_1", "status": "answered", "answered": True, "value": "no"}],
    })
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == []
    [outcome] = run.rounds[0].outcomes
    assert (outcome.approved, outcome.reason) == (False, DENIED_REFUSED)


def test_no_answer_by_the_deadline_withdraws_the_question_and_denies() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [PENDING],
        "cancel_question": [{"correlationId": "q_1", "cancelled": True}],
    })
    refunds = Refunds()

    run = own_run(refunds, mcp, timeout_seconds=60, clock=SteppingClock(20.0))

    assert refunds.issued == []
    assert run.rounds[0].outcomes[0].reason == DENIED_UNANSWERED
    assert ("cancel_question", {"correlationId": "q_1"}) in mcp.calls


def test_an_answer_that_beats_the_withdrawal_is_honoured() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [PENDING, {"correlationId": "q_1", "status": "answered", "answered": True, "value": "approve"}],
        "cancel_question": [{"correlationId": "q_1", "cancelled": False}],
    })
    refunds = Refunds()

    run = own_run(refunds, mcp, timeout_seconds=30, clock=SteppingClock(20.0))

    assert refunds.issued == [("o_1", 48.0)]
    assert run.rounds[0].all_approved


@pytest.mark.parametrize("reply", [
    "not json", "[]", '{"answered": "yes"}', [], 7, {"status": "pending", "answered": False},
])
def test_an_unreadable_reply_denies(reply: Any) -> None:
    mcp = FakeMcpTool({"ask_user": [reply]})
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == []
    assert run.rounds[0].outcomes[0].reason == UNREADABLE_ANSWER


def test_an_unreadable_poll_withdraws_and_denies() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": ["<html>gateway timeout</html>"],
        "cancel_question": [{"correlationId": "q_1", "cancelled": True}],
    })
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == []
    assert run.rounds[0].outcomes[0].reason == UNREADABLE_ANSWER
    assert mcp.calls[-1][0] == "cancel_question"


def test_a_stopped_agent_is_told_to_stop_and_not_resumed() -> None:
    mcp = FakeMcpTool({"ask_user": [{"correlationId": "q_1", "status": "stopped", "answered": False, "handoffAction": "stop"}]})
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == []
    assert run.rounds[0].stopped
    assert run.rounds[0].outcomes[0].reason == DENIED_STOPPED
    assert run.response.text != FINISHED


@pytest.mark.parametrize("reply", [
    {"correlationId": "q_1", "status": "expired", "answered": False, "nextAction": "ask_in_current_client"},
    {"correlationId": "q_1", "status": "cancelled", "answered": False, "handoffAction": "stop"},
    {"correlationId": "q_1", "status": "unavailable", "answered": False, "handoffAction": "stop"},
])
def test_a_closed_question_denies_and_the_run_goes_on(reply: dict[str, Any]) -> None:
    mcp = FakeMcpTool({"ask_user": [PENDING], "wait_for_answer": [reply]})
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == []
    [approval_round] = run.rounds
    assert not approval_round.stopped
    assert (approval_round.outcomes[0].approved, approval_round.outcomes[0].reason) == (False, DENIED_UNANSWERED)
    assert run.response.text == FINISHED


@pytest.mark.parametrize("status", ["terminal", "pending", "notified"])
def test_a_question_that_reached_nobody_is_withdrawn_then_denied(status: str) -> None:
    mcp = FakeMcpTool({
        "ask_user": [{
            "correlationId": "q_1", "status": status, "answered": False,
            "nextAction": "ask_in_current_client", "handoffAction": "cancel_then_ask_in_current_client",
        }],
        "cancel_question": [{"correlationId": "q_1", "cancelled": True}],
    })
    refunds = Refunds()

    run = own_run(refunds, mcp)

    assert refunds.issued == []
    assert [name for name, _ in mcp.calls] == ["ask_user", "cancel_question"]
    [approval_round] = run.rounds
    assert not approval_round.stopped
    assert approval_round.outcomes[0].reason == NO_APPROVER_REACHED


def test_an_answer_that_beats_the_withdrawal_of_an_unreached_question_is_honoured() -> None:
    mcp = FakeMcpTool({
        "ask_user": [{"correlationId": "q_1", "status": "notified", "answered": False, "handoffAction": "cancel_then_ask_in_current_client"}],
        "cancel_question": [{"correlationId": "q_1", "cancelled": False}],
        "wait_for_answer": [{"correlationId": "q_1", "status": "answered", "answered": True, "value": "yes"}],
    })
    refunds = Refunds()

    own_run(refunds, mcp)

    assert refunds.issued == [("o_1", 48.0)]
    assert mcp.calls[-1] == ("wait_for_answer", {"correlationId": "q_1", "timeoutMs": 1000})


class McpUnreachable(RuntimeError):
    pass


def test_a_failed_poll_withdraws_the_question_and_raises() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [McpUnreachable("read timed out")],
        "cancel_question": [{"correlationId": "q_1", "cancelled": True}],
    })
    refunds = Refunds()

    with pytest.raises(McpUnreachable):
        own_run(refunds, mcp)

    assert refunds.issued == []
    assert mcp.calls[-1] == ("cancel_question", {"correlationId": "q_1"})


def test_a_failed_withdrawal_after_a_failed_poll_still_raises_the_poll_error() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [McpUnreachable("read timed out")],
        "cancel_question": [RuntimeError("cancel failed too")],
    })
    refunds = Refunds()

    with pytest.raises(McpUnreachable):
        own_run(refunds, mcp)

    assert refunds.issued == []


@pytest.mark.parametrize("poll_seconds", [0, 30, 55])
def test_a_poll_longer_than_the_mcp_client_waits_is_refused(poll_seconds: int) -> None:
    with pytest.raises(ValueError, match="poll_seconds"):
        own_phone_approver(FakeMcpTool({}), agent_name="Refund bot", poll_seconds=poll_seconds)


def test_each_poll_fits_inside_the_mcp_client_timeout() -> None:
    mcp = FakeMcpTool({
        "ask_user": [PENDING],
        "wait_for_answer": [{"correlationId": "q_1", "status": "answered", "answered": True, "value": "yes"}],
    })
    agent, _ = Refunds().agent([tool_call("call_1", {"order_id": "o_1", "amount": 48}), Message("assistant", [FINISHED])])
    approver = own_phone_approver(mcp, agent_name="Refund bot", poll_seconds=29, clock=SteppingClock(0.0))

    asyncio.run(run_with_approvals(agent, "Refund o_1", approver=approver, session=agent.create_session()))

    assert mcp.calls[1] == ("wait_for_answer", {"correlationId": "q_1", "timeoutMs": 29000})


def test_a_missing_agent_name_is_refused() -> None:
    with pytest.raises(ValueError, match="agent_name"):
        own_phone_approver(FakeMcpTool({}), agent_name=" ")
