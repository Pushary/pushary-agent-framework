from __future__ import annotations

import asyncio
from typing import Any

import pytest
from agent_framework import MCPStreamableHTTPTool, Message
from mcp import Client
from mcp.server.mcpserver import MCPServer

from pushary_agent_framework import ApprovedRun, own_phone_approver, run_with_approvals
from tests.fakes import Refunds, tool_call


def pushary_server(answer: str, asks: list[dict[str, Any]]) -> MCPServer:
    server = MCPServer("pushary")

    @server.tool()
    def ask_user(question: str, type: str = "confirm", agentName: str | None = None, wait: bool = True) -> dict[str, Any]:
        asks.append({"question": question, "type": type, "agentName": agentName, "wait": wait})
        return {"correlationId": "q_1", "status": "pending", "answered": False, "nextAction": "wait_for_answer"}

    @server.tool()
    def wait_for_answer(correlationId: str, timeoutMs: int = 30000) -> dict[str, Any]:
        return {"correlationId": correlationId, "status": "answered", "answered": True, "value": answer}

    return server


async def run_through_mcp(answer: str, refunds: Refunds, asks: list[dict[str, Any]]) -> ApprovedRun:
    agent, _ = refunds.agent([tool_call("call_1", {"order_id": "o_1", "amount": 48}), Message("assistant", ["Finished."])])
    async with Client(pushary_server(answer, asks)) as client:
        async with MCPStreamableHTTPTool(name="pushary", mcp_client=client, load_prompts=False) as pushary:
            approver = own_phone_approver(pushary, agent_name="Refund bot")
            return await run_with_approvals(agent, "Refund o_1", approver=approver, session=agent.create_session())


@pytest.mark.parametrize(("answer", "issued"), [("yes", [("o_1", 48.0)]), ("no", [])])
def test_the_framework_mcp_client_carries_the_question_and_the_answer(answer: str, issued: list[tuple[str, float]]) -> None:
    refunds = Refunds()
    asks: list[dict[str, Any]] = []

    run = asyncio.run(run_through_mcp(answer, refunds, asks))

    assert refunds.issued == issued
    assert asks == [{
        "question": 'Approve issue_refund? Tool arguments: {"amount": 48, "order_id": "o_1"}',
        "type": "confirm",
        "agentName": "Refund bot",
        "wait": False,
    }]
    assert run.rounds[0].all_approved is (answer == "yes")
