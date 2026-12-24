from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import uuid4
from weakref import WeakKeyDictionary

from agent_framework import AgentResponse, AgentRunInputs, AgentSession, Content, Message, SupportsAgentRun
from pydantic import BaseModel, ConfigDict, ValidationError
from pushary.adapters import (
    DENIED_REFUSED,
    DENIED_STOPPED,
    DENIED_UNANSWERED,
    AdapterKernel,
    ApprovalAsk,
    is_affirmative,
    render_approval_question,
)

__version__ = "0.1.2"
__all__ = [
    "ApprovalOutcome",
    "ApprovalRound",
    "ApprovedRun",
    "Approver",
    "ApproverVerdict",
    "PusharyMcpTool",
    "ToolApproval",
    "connect",
    "customer_approver",
    "own_phone_approver",
    "resolve_approvals",
    "run_with_approvals",
    "ARGUMENTS_TOO_LONG",
    "NO_APPROVER_REACHED",
    "UNREADABLE_ANSWER",
    "__version__",
]

_kernel = AdapterKernel("the Microsoft Agent Framework helpers")
connect = _kernel.connect

APPROVAL_REQUEST_TYPE = "function_approval_request"
CONTEXT_MAX_LENGTH = 2000
ARGUMENTS_LABEL = "Tool arguments: "
SPOKEN_QUESTION_MAX_LENGTH = 300
ARGUMENTS_TOO_LONG = (
    "The arguments are too long for the approver to read in full, so this was denied without asking. "
    "Shorten them to ask again."
)
UNREADABLE_ANSWER = "Pushary sent a reply this adapter could not read, so this was denied."
NO_APPROVER_REACHED = "Pushary reached no device or approver for this question, so it was denied."
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_POLL_SECONDS = 25
MAX_POLL_SECONDS = 29
FINAL_LOOK_MILLISECONDS = 1000
DEFAULT_MAX_ROUNDS = 8
STOP_HANDOFF = "stop"
STOPPED_STATUS = "stopped"
CANCEL_THEN_ASK_HANDOFF = "cancel_then_ask_in_current_client"

_AskStatus = Literal["pending", "answered", "unreached", "settled"]


@dataclass(frozen=True)
class ToolApproval:
    request_id: str
    call_id: str
    tool_name: str
    arguments: Mapping[str, Any] | None
    arguments_json: str
    run_id: str


@dataclass(frozen=True)
class ApproverVerdict:
    approved: bool
    reason: str | None = None
    stopped: bool = False


Approver = Callable[[ToolApproval], Awaitable[ApproverVerdict]]


@dataclass(frozen=True)
class ApprovalOutcome:
    request_id: str
    call_id: str
    tool_name: str
    approved: bool
    reason: str | None
    stopped: bool


@dataclass(frozen=True)
class ApprovalRound:
    outcomes: tuple[ApprovalOutcome, ...]
    responses: tuple[Content, ...]

    @property
    def all_approved(self) -> bool:
        return all(outcome.approved for outcome in self.outcomes)

    @property
    def stopped(self) -> bool:
        return any(outcome.stopped for outcome in self.outcomes)

    def message(self) -> Message:
        return Message("user", [*self.responses, *map(_denial_note, self.denied)])

    @property
    def denied(self) -> tuple[ApprovalOutcome, ...]:
        return tuple(outcome for outcome in self.outcomes if not outcome.approved)


@dataclass(frozen=True)
class ApprovedRun:
    response: AgentResponse[Any]
    rounds: tuple[ApprovalRound, ...]


class PusharyMcpTool(Protocol):
    async def call_tool(self, tool_name: str, **kwargs: Any) -> str | list[Content]: ...


def _denial_note(outcome: ApprovalOutcome) -> Content:
    return Content.from_text(f"{outcome.tool_name} ({outcome.call_id}) was not run. {outcome.reason or DENIED_UNANSWERED}")


def _require_seconds(name: str, seconds: int, maximum: int = MAX_TIMEOUT_SECONDS) -> int:
    if type(seconds) is not int or not MIN_TIMEOUT_SECONDS <= seconds <= maximum:
        raise ValueError(f"Pushary: {name} must be a whole number from {MIN_TIMEOUT_SECONDS} to {maximum}.")
    return seconds


def _require_text(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Pushary: {name} must be a non-empty string.")
    return value


def _arguments_text(approval: ToolApproval) -> str:
    return f"{ARGUMENTS_LABEL}{approval.arguments_json}"


def _arguments_json(arguments: Mapping[str, Any] | None) -> str:
    return json.dumps(arguments if arguments is not None else {}, sort_keys=True, ensure_ascii=False, default=str)


def _is_approval_request(content: Content) -> bool:
    return content.type == APPROVAL_REQUEST_TYPE


def _approval_requests(response: AgentResponse[Any]) -> list[Content]:
    requests = [content for content in response.user_input_requests if _is_approval_request(content)]
    request_ids = [request.id for request in requests]
    if len(set(request_ids)) != len(request_ids):
        raise ValueError("Pushary: approval request IDs must be unique.")
    return requests


def _tool_approval(request: Content, run_id: str) -> ToolApproval:
    call = request.function_call
    if call is None or not isinstance(call.name, str) or not call.name.strip():
        raise ValueError("Pushary: an approval request must carry the function call it approves.")
    if not isinstance(request.id, str) or not request.id.strip():
        raise ValueError("Pushary: an approval request must have a stable ID.")
    arguments = call.parse_arguments()
    return ToolApproval(
        request_id=request.id,
        call_id=call.call_id if isinstance(call.call_id, str) and call.call_id else request.id,
        tool_name=call.name,
        arguments=arguments,
        arguments_json=_arguments_json(arguments),
        run_id=run_id,
    )


async def _verdict_for(approval: ToolApproval, approver: Approver) -> ApproverVerdict:
    if len(_arguments_text(approval)) > CONTEXT_MAX_LENGTH:
        return ApproverVerdict(False, ARGUMENTS_TOO_LONG)
    verdict = await approver(approval)
    if not isinstance(verdict, ApproverVerdict):
        raise TypeError("Pushary: an approver must return an ApproverVerdict.")
    if verdict.approved is not True:
        return ApproverVerdict(False, verdict.reason or DENIED_UNANSWERED, verdict.stopped)
    return verdict


def _outcome(approval: ToolApproval, verdict: ApproverVerdict) -> ApprovalOutcome:
    return ApprovalOutcome(
        request_id=approval.request_id,
        call_id=approval.call_id,
        tool_name=approval.tool_name,
        approved=verdict.approved,
        reason=None if verdict.approved else verdict.reason,
        stopped=verdict.stopped,
    )


_run_by_response: WeakKeyDictionary[AgentResponse[Any], str] = WeakKeyDictionary()


def _run_of(response: AgentResponse[Any], run_id: str | None) -> str:
    if run_id and str(run_id).strip():
        return run_id
    return _run_by_response.setdefault(response, uuid4().hex)


async def resolve_approvals(response: AgentResponse[Any], approver: Approver, *, run_id: str = "") -> ApprovalRound:
    requests = _approval_requests(response)
    run = _run_of(response, run_id)
    outcomes: list[ApprovalOutcome] = []
    responses: list[Content] = []
    for request in requests:
        approval = _tool_approval(request, run)
        verdict = await _verdict_for(approval, approver)
        outcomes.append(_outcome(approval, verdict))
        responses.append(request.to_function_approval_response(verdict.approved))
    return ApprovalRound(outcomes=tuple(outcomes), responses=tuple(responses))


async def run_with_approvals(
    agent: SupportsAgentRun,
    messages: AgentRunInputs | None,
    *,
    approver: Approver,
    session: AgentSession,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> ApprovedRun:
    if not isinstance(session, AgentSession):
        raise ValueError("Pushary: pass the AgentSession that holds the run, so its approvals can resume.")
    if type(max_rounds) is not int or max_rounds < 1:
        raise ValueError("Pushary: max_rounds must be a positive whole number.")
    response = await _run_once(agent, messages, session)
    rounds: list[ApprovalRound] = []
    while len(rounds) < max_rounds and _approval_requests(response):
        approval_round = await resolve_approvals(response, approver, run_id=session.session_id)
        rounds.append(approval_round)
        if approval_round.stopped:
            break
        response = await _run_once(agent, approval_round.message(), session)
    return ApprovedRun(response=response, rounds=tuple(rounds))


async def _run_once(agent: SupportsAgentRun, messages: AgentRunInputs | None, session: AgentSession) -> AgentResponse[Any]:
    response = await agent.run(messages, session=session)
    if not isinstance(response, AgentResponse):
        raise TypeError("Pushary: run_with_approvals needs a non-streaming agent run.")
    return response


def _customer_question(approval: ToolApproval) -> str:
    with_arguments = render_approval_question(approval.tool_name, approval.arguments)
    if len(with_arguments) <= SPOKEN_QUESTION_MAX_LENGTH:
        return with_arguments
    return f"Approve {approval.tool_name}?"


def customer_approver(
    external_id: str,
    *,
    agent_name: str | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    require_reachable: bool | None = None,
    policy: bool = True,
    fallback: dict[str, Any] | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> Approver:
    recipient = _kernel.require_external_id(external_id)
    wait_seconds = _require_seconds("timeout_seconds", timeout_seconds)
    gate = _kernel.create_gate(
        api_key=api_key,
        base_url=base_url,
        agent_name=agent_name,
        expires_in_seconds=wait_seconds,
        timeout_seconds=wait_seconds,
        require_reachable=require_reachable,
        policy=policy,
        fallback=fallback,
    )

    async def ask_customer(approval: ToolApproval) -> ApproverVerdict:
        ask = ApprovalAsk(
            tool_name=approval.tool_name,
            call_id=approval.request_id,
            session_id=approval.run_id,
            question=_customer_question(approval),
            external_id=recipient,
            input=approval.arguments,
            context=_arguments_text(approval),
        )
        decision = await asyncio.to_thread(gate, ask)
        if decision.approved:
            return ApproverVerdict(True)
        return ApproverVerdict(False, decision.reason or DENIED_UNANSWERED, decision.stopped)

    return ask_customer


class _AskReply(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    correlationId: str | None = None
    answered: bool = False
    value: str | None = None
    status: str | None = None
    handoffAction: str | None = None
    cancelled: bool | None = None


def _reply_texts(result: object) -> list[str]:
    if isinstance(result, str):
        return [result]
    if not isinstance(result, list):
        return []
    return [
        content.text
        for content in result
        if isinstance(content, Content) and content.type == "text" and isinstance(content.text, str)
    ]


def _parsed_reply(text: str) -> _AskReply | None:
    try:
        return _AskReply.model_validate_json(text)
    except ValidationError:
        return None


def _ask_reply(result: object) -> _AskReply | None:
    return next(filter(None, map(_parsed_reply, _reply_texts(result))), None)


def _ask_status(reply: _AskReply) -> _AskStatus:
    if reply.answered:
        return "answered"
    if reply.status == STOPPED_STATUS:
        return "settled"
    if reply.handoffAction == CANCEL_THEN_ASK_HANDOFF:
        return "unreached"
    if reply.status == "pending" and reply.handoffAction is None:
        return "pending"
    return "settled"


def _settled_verdict(reply: _AskReply, unanswered_reason: str = DENIED_UNANSWERED) -> ApproverVerdict:
    if reply.answered:
        if is_affirmative(reply.value):
            return ApproverVerdict(True)
        return ApproverVerdict(False, DENIED_REFUSED)
    if reply.status == STOPPED_STATUS:
        return ApproverVerdict(False, DENIED_STOPPED, stopped=True)
    return ApproverVerdict(False, unanswered_reason)


def _own_phone_question(approval: ToolApproval) -> str:
    return f"Approve {approval.tool_name}? {_arguments_text(approval)}"


def own_phone_approver(
    pushary_mcp: PusharyMcpTool,
    *,
    agent_name: str,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Approver:
    name = _require_text("agent_name", agent_name)
    wait_seconds = _require_seconds("timeout_seconds", timeout_seconds)
    poll_milliseconds = _require_seconds("poll_seconds", poll_seconds, MAX_POLL_SECONDS) * 1000

    async def call(tool_name: str, **arguments: Any) -> _AskReply | None:
        return _ask_reply(await pushary_mcp.call_tool(tool_name, **arguments))

    async def withdraw(correlation_id: str, reason: str) -> ApproverVerdict:
        cancelled = await call("cancel_question", correlationId=correlation_id)
        if cancelled is not None and cancelled.status == STOPPED_STATUS:
            return _settled_verdict(cancelled)
        if cancelled is not None and (cancelled.cancelled is True or cancelled.handoffAction == STOP_HANDOFF):
            return ApproverVerdict(False, reason)
        final_look = await call("wait_for_answer", correlationId=correlation_id, timeoutMs=FINAL_LOOK_MILLISECONDS)
        if final_look is None or _ask_status(final_look) in ("pending", "unreached"):
            return ApproverVerdict(False, reason)
        return _settled_verdict(final_look, reason)

    async def withdraw_after_failure(correlation_id: str) -> None:
        try:
            await call("cancel_question", correlationId=correlation_id)
        except Exception:
            return

    async def poll(correlation_id: str, timeout_milliseconds: int) -> _AskReply | None:
        try:
            return await call("wait_for_answer", correlationId=correlation_id, timeoutMs=timeout_milliseconds)
        except Exception:
            await withdraw_after_failure(correlation_id)
            raise

    async def ask_own_phone(approval: ToolApproval) -> ApproverVerdict:
        deadline = clock() + wait_seconds
        reply = await call("ask_user", question=_own_phone_question(approval), type="confirm", agentName=name, wait=False)
        correlation_id = reply.correlationId if reply is not None else None
        if reply is None or (_ask_status(reply) == "pending" and correlation_id is None):
            return ApproverVerdict(False, UNREADABLE_ANSWER)
        while _ask_status(reply) == "pending" and correlation_id is not None:
            remaining_milliseconds = int((deadline - clock()) * 1000)
            if remaining_milliseconds < FINAL_LOOK_MILLISECONDS:
                return await withdraw(correlation_id, DENIED_UNANSWERED)
            polled = await poll(correlation_id, min(poll_milliseconds, remaining_milliseconds))
            if polled is None:
                await call("cancel_question", correlationId=correlation_id)
                return ApproverVerdict(False, UNREADABLE_ANSWER)
            reply = polled
        if _ask_status(reply) == "unreached":
            if correlation_id is None:
                return ApproverVerdict(False, NO_APPROVER_REACHED)
            return await withdraw(correlation_id, NO_APPROVER_REACHED)
        return _settled_verdict(reply)

    return ask_own_phone
