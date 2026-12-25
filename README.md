# pushary-agent-framework

Phone approvals for [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) tools.

A tool marked `approval_mode="always_require"` pauses the run. The person who has to approve gets the question on their phone, with the tool name and its arguments, and taps Approve or Deny. On the Partner plan, if your customer misses the push, Pushary can phone them and take the answer by voice. Then the run continues: an approved tool runs, a denied one does not, and the model is told why.

[Published on PyPI](https://pypi.org/project/pushary-agent-framework/) · [Integration guide](https://pushary.com/docs/agents/adapters?utm_source=github&utm_medium=oss-adapter&utm_campaign=pushary-agent-framework&utm_content=readme#microsoft-agent-framework) · [Report a problem](https://github.com/Pushary/pushary-agent-framework/issues)

## Two ways to use it

| You want to | Use | Plan |
| --- | --- | --- |
| Let your customers approve what your agent does for them | `customer_approver(external_id)` | Partner, from $99 a month |
| Approve your own agent's tools from your own phone | `own_phone_approver(pushary_mcp, agent_name=...)` | Agent, Agent Pro or Team |

All plans are on the [pricing page](https://pushary.com/pricing?utm_source=github&utm_medium=oss-adapter&utm_campaign=pushary-agent-framework&utm_content=readme). Whoever answers installs the free Pushary app ([iPhone](https://apps.apple.com/us/app/pushary/id6785677563), [Android](https://play.google.com/store/apps/details?id=com.pushary.app)). Your customers never sign up or pay.

## Install

```sh
pip install pushary-agent-framework
export PUSHARY_API_KEY=pk_xxx.xxx
```

Requires Python 3.11 or later, `agent-framework-core` 1.28 or later below 2, and the public Pushary Python SDK 2.17 or later below 3.

## Ask your customer

```python
from agent_framework import Agent, tool
from pushary_agent_framework import connect, customer_approver, run_with_approvals

link = connect(customer.id)  # once per customer: show them this link, one tap connects their phone

@tool(approval_mode="always_require")
def issue_refund(order_id: str, amount: float) -> str:
    """Refund an order."""
    return refund_order_once(order_id, amount)

agent = Agent(client=chat_client, tools=[issue_refund])
session = agent.create_session()

run = await run_with_approvals(
    agent,
    "Refund order_123",
    approver=customer_approver(customer.id, agent_name="Acme support"),
    session=session,
)
print(run.response.text)
```

What your customer sees: a push titled with your product name, such as **Acme needs your approval**, that names the tool and shows its arguments. The decision page shows every argument. They tap Approve or Deny.

`run_with_approvals` runs the agent, answers every approval request the run stops on, and passes the answers back on the same session until the run needs nothing more. Agent Framework only accepts an approval response that matches a request it recorded in that session, so always pass the session you ran with.

`customer.id` comes from your own sign-in, never from the model. It is bound when you build the approver, so a prompt-injected model cannot send the question to someone else. Use the same `external_id` you passed to `connect`.

Options:

| Option | What it does |
| --- | --- |
| `timeout_seconds` | How long the run waits for an answer, 300 by default, 1 to 3,600. The question expires with it, so a late tap cannot approve a call that was already denied. |
| `agent_name` | Shown on the approval so your customer knows which agent is asking. |
| `policy` | `True` by default: your site's rules answer first and can allow or deny without paging anyone. `False` always asks a person. |
| `fallback` | Also asks a backup person if your customer has not answered, for example `{"team": {"targetKind": "role", "targetRole": "admin"}, "afterSeconds": 120}`. |
| `require_reachable` | Deny at once when your customer has no connected phone. |
| `api_key`, `base_url` | Default to `PUSHARY_API_KEY` and the public API. |

## Approve your own agent

On the Agent, Agent Pro or Team plan, the questions go to the phones connected to your own workspace. This path uses the hosted Pushary MCP server through Agent Framework's own MCP client, so install the MCP extras first:

```sh
pip install pushary-agent-framework mcp tenacity
```

```python
import os
from agent_framework import Agent, MCPStreamableHTTPTool, tool
from pushary_agent_framework import own_phone_approver, run_with_approvals

@tool(approval_mode="always_require")
def drop_table(name: str) -> str:
    """Drop a table."""
    return drop(name)

async with MCPStreamableHTTPTool(
    name="pushary",
    url="https://pushary.com/api/mcp/mcp",
    static_headers={"Authorization": f"Bearer {os.environ['PUSHARY_API_KEY']}"},
    load_prompts=False,
) as pushary:
    agent = Agent(client=chat_client, tools=[drop_table])
    session = agent.create_session()
    run = await run_with_approvals(
        agent,
        "Clean up the staging tables",
        approver=own_phone_approver(pushary, agent_name="Staging cleanup"),
        session=session,
    )
```

The question shows the tool name and every argument. The approver polls in 25 second steps, under the MCP client's 30 second request timeout. `poll_seconds` accepts 1 to 29. If nobody answers within `timeout_seconds` (300 by default), it withdraws the question and denies. If your answer arrives while it withdraws, your answer counts.

You can also add the same `pushary` tool to the agent's own tools, so the model can ask you things on its own. That is a question the model chooses to ask. The approval above is one it cannot skip.

## Drive the loop yourself

```python
from pushary_agent_framework import resolve_approvals

response = await agent.run("Refund order_123", session=session)
approvals = await resolve_approvals(response, approver, run_id=session.session_id)
if approvals.outcomes and not approvals.stopped:
    response = await agent.run(approvals.message(), session=session)
```

`resolve_approvals` asks about each approval request in the response, one at a time, and returns the framework's own approval responses (`request.to_function_approval_response(...)`). `approvals.message()` puts them in one user message, with a line for each denied call that tells the model why it did not run. A response with no approval requests asks nobody. Use this with streaming runs too: resolve the final response once the stream ends.

`run_id` is optional. Without it, every response gets its own questions. Pass it to reuse the answers when you resolve the same run again, and use an id that belongs to that one run. This matters for a functional workflow, which numbers its requests from `auto::0` each time it runs: two runs that share a `run_id` and ask the same thing also share the answer.

## What never becomes an approval

Only an answered yes runs the tool. Each of these denies it, and the model reads the reason:

- Your customer or you tap Deny.
- Nobody answers before `timeout_seconds`.
- The question expired, was cancelled, or Pushary could not read its state.
- With `own_phone_approver`, no device or approver was reached: no phone is connected, delivery is set to Terminal, or the policy is notify only. The approver withdraws the question first, and an answer that arrived meanwhile still counts.
- The arguments come to more than 2,000 characters, so the approver could not read all of them. Nobody is asked.
- Pushary sends back a reply the adapter cannot read.
- The agent was stopped in Pushary. The round is marked `stopped` and `run_with_approvals` does not resume the run.

If Pushary cannot be reached or answers with an error, the call raises and nothing is approved. When that happens while `own_phone_approver` waits, it tries to withdraw the question before it raises.

## Phone calls

On the Partner plan, if your customer has not answered the push, Pushary can phone them, read the question and record Approve or Deny by voice. The run gets that answer like any other. A call needs all of this:

- You turned calls on in **Calls** in the Pushary dashboard. Calls start once the Partner trial ends, and your brand name must be verified.
- Your customer turned calls on in the Pushary app and confirmed their number. Calls are opt-in for each person.
- The number is in Germany, Austria, Switzerland, the United Kingdom, the Netherlands, France, the United States or Canada.
- The question waits long enough. The call rings after the delay you set in Calls (2 minutes by default), rings for about 20 seconds and talks for up to 3 minutes, so keep `timeout_seconds` at 360 or more with the default delay. The 300 second default ends before a full call.
- Your customer is inside their calling hours (8 to 21 by default; outside them the call waits for the next window if the decision is still open then) and under their daily call limit.
- Your key is a full-access key. A key bound to one customer never places a call.

Call minutes each month: Partner Launch 30, Partner Growth 300, Partner Scale 1,000, for calls to your customers. Calls are off in a workspace in Strict data mode.

On your own phone, the Agent plan includes 10 call minutes a month, Agent Pro 20 and Team 60. The student plan includes no calls. Pushary does not yet phone you for a question from an Agent Framework app, because it only rings for agents it can identify, so on this path the question waits on your phone without a call. With calls on, you can also [call Pushary](https://pushary.com/docs/agents/phone-calls?utm_source=github&utm_medium=oss-adapter&utm_campaign=pushary-agent-framework&utm_content=readme#when-you-call-pushary) yourself and hear what is waiting.

This adapter does not return the call plan. To see it, create the decision with the core SDK, which returns `phoneCall` when a call is planned and `phoneCallNotPlanned` with a reason when it is not:

```python
from pushary import PusharyServer

decision = PusharyServer(api_key=os.environ["PUSHARY_API_KEY"]).decisions.create(
    "Refund 48 EUR on order_123?",
    external_id=customer.id,
    idempotency_key="refund-order_123",
)
decision.get("phoneCall")            # {"status": "planned", "ringsAt": "..."}
decision.get("phoneCallNotPlanned")  # or {"reason": "no_confirmed_number"}, for example
```

An answer given on a call has `answeredVia` set to `"voice_call"` when you read the decision.

## Run without a model or phone

```sh
pip install -e '.[test]'
python examples/refund.py
python -m pytest tests
python -m mypy
```

The example and the tests use real Agent Framework agents, tools and approval requests with a scripted model and an in-memory Pushary transport. The own-phone tests also run through Agent Framework's MCP client against an in-process MCP server. Nothing reaches a model, a phone or the Pushary API, so this proves the adapter's behaviour, not live delivery.

To run `customer_approver` against the Pushary API without a phone, set `PUSHARY_API_KEY` to a [sandbox key](https://pushary.com/docs/agents/embed-testing?utm_source=github&utm_medium=oss-adapter&utm_campaign=pushary-agent-framework&utm_content=guide#api-sandbox). Any plan or trial can make one. A simulator answers right away, with yes, and nobody gets a notification. Leave out the `connect` call: a sandbox key can't connect a customer.

## Source and CI

The Pushary monorepo owns this package and publishes it to PyPI. The mirror CI tests Python 3.11 and 3.13, runs the suite, strict typing and the example, builds the wheel and source archive, and runs the installed wheel in a clean environment. It never contacts a phone or a model provider, and it does not publish.

## Links

- [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) on GitHub.
- [Human in the loop for AI agents](https://pushary.com/human-in-the-loop?utm_source=github&utm_medium=oss-adapter&utm_campaign=pushary-agent-framework&utm_content=readme), with one page per framework.
- [Partner plan](https://pushary.com/partners?utm_source=github&utm_medium=oss-adapter&utm_campaign=pushary-agent-framework&utm_content=readme), from $99 a month.
- Other adapters: [Pydantic AI](https://github.com/Pushary/pushary-pydantic-ai), [OpenAI Agents SDK](https://github.com/Pushary/pushary-openai-agents), [LangGraph](https://github.com/Pushary/pushary-langgraph), [CrewAI](https://github.com/Pushary/pushary-crewai).
