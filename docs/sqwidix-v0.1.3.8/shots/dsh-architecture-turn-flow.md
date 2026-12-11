<!-- Источник: docs/architecture.md (строки 85,128), репозиторий deepseek-ai/deepseek-harness, commit 741a7ae1a55f760398cf93ae3fd9dbd97cb07e90, лицензия MIT -->
<!-- Turn flow и события: step/turn, waterfalls, tool pipeline -->

## Turn flow

A **step** is one model request plus the tools it calls. A **turn** is zero or more steps: it opens before its first input is claimed and closes once nothing is owed.

```text
turn/start
  claim next-step input plus one queued message
  snapshot model selection; capture ToolStep; assemble sections + ToolStep schemas
  -> agent/pre-step; project runtime context at fallback
                                     reject | enter(messages, startsRequestSeries?)
     reject, or a first enter rewritten empty -> close the turn with no step
     step/start
     agent/request -> prepareCall (cancellation commits neither system nor users)
     commit system/message updates; rebuild the system head after compaction
     append entered messages as user/message; reconcile retained runtime context
     log request/header and request/context as needed
     derive and freeze model history from the log
     stream the bound prepared call -> llm/stream -> agent/assistant-stream start
       agent/assistant-stream chunk*
       assistant/message | assistant/attempt -> agent/assistant-stream end
     tool/call* -> tools/pre-execute -> tools/execute -> tools/post-execute -> tool/result*
     step/end
     tools owe another request, or next-step input arrived -> claim -> next step
  -> agent/turn-stopping
turn/end
```

`turn/*`, `step/*`, `system/message`, `user/message`, `assistant/message`, `assistant/attempt`, and `tool/*` are durable session events; the rest are live extension points across three domains. `agent/assistant-stream` publishes process-local start, transient chunk, and end frames. The loop commits the complete compact stream as one message or log-only attempt before a committed end frame, and the Web Session-follow adapter is the live event's only remote consumer. `agent/pre-step`, `agent/request`, `llm/stream`, and the three `tools/*` events are waterfalls, whose listeners must call `next()` to delegate; `agent/turn-stopping` is serial and has no `next()`.

Creation, resume, and fork go through `ctx.agents`, which delegates to the loop's registered factory; they use loop-owned `SessionData` from `ctx.sessionData` ([lifecycle](../packages/core/agent-loop/README.md#understand-the-implementation)); sharing backends persist parent prefixes first. Setup follows SessionStore entry and `session/created`, before `agent/created`; closing events precede removal.

Injected context waits for a wake. The `inbox` projection tracks queues and [claims for unopened steps](../packages/core/agent-loop/README.md#returned-input) across Agent lifetimes.

Before assembly, the loop captures Session model selection and the Agent's [`ToolStep`](subsystems/tools.md#tool-registries-roots-and-model-steps); retries retain both; omitted reasoning effort uses adapter defaults. System assembly captures live source values and lifecycle with committed Session admissions, fixing whether to append updates or rebuild the full prompt. `agent/pre-step` listeners accept, rewrite, or reject claimed messages; a rejected or empty first claim closes a durable turn without a step. An enter decision may set `startsRequestSeries`: the loop logs a fresh `request/header` (reason `series`, or `change` with `startsSeries: true` when the envelope also changed). Wrapping listeners preserve it with `{ ...decision, messages }`.

After acceptance and `step/start`, the deprecated `agent/request` hook adjusts controls without changing provider, model, or effort selection; `prepareCall()` binds the adapter. Cancellation during either phase commits neither system candidates nor accepted users. Every attempt refreshes runtime facts and derives history; the first commits both.

Retries retain their assembly and `ToolStep`; later source changes wait for the next assembly. Surface replacements and image-offload decisions start a new request series; unchanged resume continues it. Each attempt appends the assembly’s `systemUpdates()` writes; at the first attempt after a logged compaction summary, including a retry, they clear retained system additions and replace the initial system node with the captured instructions through ordinary `system/message` events. [Agent-loop](../packages/core/agent-loop/README.md#understand-the-implementation) owns request and retry timing.

The loop sends immutable requests with live cancellation and reuses freeze evidence for frozen identities; [agent-loop](../packages/core/agent-loop/README.md) owns construction and cancellation causes.

Failed steps [record missing tool results](../packages/core/agent-loop/README.md#understand-the-implementation).

Details: the [sequence diagram](agent-lifecycle.md), the [tool pipeline](tool-execution-pipeline.md) behind [`ctx.tools.execute()`](subsystems/tools.md), and [cancellation and error recovery](subsystems/core.md#the-agent-handle).
