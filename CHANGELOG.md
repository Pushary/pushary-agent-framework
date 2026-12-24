# Changelog

## 0.1.2

Security: an earlier yes can no longer approve a new run of a functional workflow. Functional workflows are experimental in Agent Framework, and it numbers their requests from `auto::0` each time they run. When a second run asked the same person the same thing, Pushary returned the stored answer: nobody was asked, and after a yes the workflow went ahead. If you approve functional workflows with `resolve_approvals`, upgrade now.

- Affected: `resolve_approvals` without a `run_id` in 0.1.1, when the workflow calls `request_info` without a `request_id`, or with one that is the same on every run. This happened with any model. A stored answer lasts as long as the decision is kept on Partner Launch, Growth and Scale, and 24 hours on other plans.
- Not affected: tools with `approval_mode="always_require"`, with `run_with_approvals` or your own loop. Agent Framework gives each of those calls its own id.
- Every response now gets its own questions unless you pass a `run_id`. Resolving the same response twice still asks once.
- If you pass a `run_id`, use an id that belongs to that one run, not to the chat or the customer.
