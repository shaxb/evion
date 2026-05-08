# Feature: F10 — Watchers & Proactive Notifications

**Status:** Testing
**Created:** 2026-02-23
**Last Updated:** 2026-03-12
**Depends On:** F2 (Event Bus), F3 (State Store), F4 (Tool System), F5 (Agent Loop)
**Ref:** [doc/vision.md](../../doc/vision.md)

---

## Orchestrator — Specification

### Summary

Build the system that lets Evion proactively monitor conditions and notify you when things happen. Two parts:

1. **Watchers** — user-created at runtime via natural language ("tell me if floating loss exceeds 1/3 of balance"). They poll conditions periodically and fire when met.
2. **Notification Engine** — decides how and when to deliver notifications. Routes to active channel, batches low-priority stuff, respects urgency levels.

This is what makes Evion proactive — it doesn't just respond, it watches and tells you things.

### Requirements

#### R1 — Watcher Model
- `evion/watchers/manager.py` — `WatcherManager` class
- A watcher is: `{ id, name, condition, check_fn, interval_seconds, action_on_trigger, mode, status, created_at, expires_at, last_checked, fire_count }`
  - `condition` — human-readable description: "floating loss exceeds 33% of balance"
  - `check_fn` — structured check definition: `{ tool: "trading.get_floating_loss", operator: "gt", threshold: "balance * 0.33" }`
  - `interval_seconds` — how often to poll (default: 60)
  - `action_on_trigger` — what to do when fired: `notify_user`, `run_action_chain`, `publish_event`
  - `mode` — `one_shot` (fire once and die) or `persistent` (fire every time)
  - `status` — `active`, `paused`, `triggered`, `expired`, `cancelled`

#### R2 — Watcher Creation
- The agent creates watchers as part of its action execution
- User says: "Tell me if floating loss exceeds 1/3 of balance"
- Agent's reasoning: "I need to create a watcher that polls trading.get_floating_loss and compares to balance * 0.33"
- Agent calls a built-in tool: `core.create_watcher` with structured definition
- The check function definition must be:
  - Serializable (stored in DB)
  - Executable (watcher manager can evaluate it)
  - Format: tool call + comparison operator + threshold value
  - Threshold can be static (`1000`) or dynamic (`balance * 0.33` — re-evaluated each check)

#### R3 — Watcher Execution
- WatcherManager runs an async loop that checks active watchers at their intervals
- For each check:
  1. Call the specified tool (via ToolManager)
  2. Compare result against threshold using the operator
  3. If condition met: fire the watcher
  4. If not: log the check, update `last_checked`
- Firing a watcher:
  - Publish a `WatcherAlert` event on the bus
  - If `mode == one_shot`: set status to `triggered`
  - If `mode == persistent`: keep running, increment `fire_count`
  - Include: watcher name, condition description, actual value, threshold value
- Error handling: if the tool call fails, log it but don't fire. If it fails N times in a row, pause the watcher and notify the user.

#### R4 — Watcher Management
- `async create_watcher(definition: WatcherDefinition) -> str` — returns watcher ID
- `async list_watchers(status: str = None) -> list[Watcher]`
- `async pause_watcher(watcher_id: str)`
- `async resume_watcher(watcher_id: str)`
- `async cancel_watcher(watcher_id: str)`
- `async get_watcher(watcher_id: str) -> Watcher`
- Watchers persist to state store — restored on restart
- User can manage watchers via natural language: "pause the floating loss watcher", "what watchers do I have?", "cancel all watchers"

#### R5 — Notification Engine
- `evion/watchers/notifications.py` — `NotificationEngine` class
- Receives events that should be communicated to the user:
  - `WatcherAlert` events
  - Proactive events from connectors (future)
  - System events (errors, tool proposals ready)
- Each notification has urgency: `critical`, `high`, `normal`, `low`
- Delivery rules:
  - `critical` — deliver immediately to all active channels
  - `high` — deliver immediately to primary channel
  - `normal` — deliver at next convenient moment (don't interrupt if user is mid-conversation)
  - `low` — batch into periodic digest (every N minutes, configurable)
- Notification format: agent formats the notification naturally (uses LLM for critical/high, template for normal/low)
- Deduplication: don't send the same notification twice within a cooldown period

#### R6 — Notification Batching (Digest)
- Low-priority notifications are collected into a digest
- Digest is sent periodically (configurable: every 15 min, hourly, etc.)
- Digest format: brief summary of all batched notifications
- If no low-priority notifications accumulated, no digest is sent
- User can configure: "never batch" or "batch everything below high"

#### R7 — Integration
- WatcherManager created and owned by Runtime
- WatcherManager uses ToolManager to execute checks
- WatcherManager publishes `WatcherAlert` events to the bus
- NotificationEngine subscribes to notification-worthy events on the bus
- NotificationEngine publishes `OutgoingMessage` events (picked up by CLI/Telegram)
- Agent has access to watcher management as built-in tools:
  - `core.create_watcher`
  - `core.list_watchers`
  - `core.cancel_watcher`
  - `core.pause_watcher`

### Acceptance Criteria

- [ ] Agent can create a watcher from natural language ("tell me if X")
- [ ] Watcher polls at configured interval using the specified tool
- [ ] Watcher fires when condition is met and publishes WatcherAlert
- [ ] One-shot watchers stop after first fire
- [ ] Persistent watchers continue firing on each trigger
- [ ] Watchers persist across restarts
- [ ] User can list, pause, resume, and cancel watchers
- [ ] Critical notifications are delivered immediately
- [ ] Low-priority notifications are batched into periodic digests
- [ ] Failed watcher checks (tool errors) are handled gracefully
- [ ] Watcher management tools are accessible to the agent

### Technical Notes

- The watcher check loop should be efficient: don't create a separate task per watcher. Use a single loop that iterates through watchers sorted by next-check-time.
- Dynamic thresholds (like "balance * 0.33") need to be re-evaluated at check time. The simplest approach: store the threshold as a mini-expression and evaluate with a safe eval (no arbitrary code — only arithmetic on tool results).
- For v1: watchers only support tool-based polling. Event-based watchers ("tell me when mom replies" — subscribing to bus events with a filter) can be added in iteration.
- Notification engine LLM formatting should be optional — for cost savings, use templates for normal/low and only use LLM for critical/high.
- Consider a "quiet hours" config: no notifications between 11 PM and 7 AM unless critical.
- Watcher definitions should include enough info for the agent to understand them: when the agent is asked "what watchers do I have?", it should be able to describe them naturally from the stored data.

### Files to Create/Modify

- `evion/watchers/__init__.py`
- `evion/watchers/manager.py` — `WatcherManager` class, `Watcher`, `WatcherDefinition` models
- `evion/watchers/notifications.py` — `NotificationEngine` class
- `evion/core/events.py` — add `WatcherAlert`, `ApprovalRequest`, `ApprovalResponse` event types
- `evion/core/runtime.py` — wire WatcherManager and NotificationEngine into lifecycle
- `evion/agent/prompts.py` — include active watchers in system prompt context
- `config.example.yaml` — add `watchers` and `notifications` sections
- `tests/test_watchers.py`
- `tests/test_notifications.py`

---

## Builder — Implementation Log

> This section is filled by the @builder agent.

### Changes Made

1. **Created `evion/watchers/manager.py`** (~380 lines) — full `WatcherManager` implementation:
   - **Models:** `VariableSource`, `CheckDefinition`, `WatcherDefinition`, `Watcher` (Pydantic models for structured watcher data)
   - **Safe expression evaluator:** `safe_eval()` — uses `ast.parse(mode='eval')` to safely evaluate arithmetic expressions with variable substitution. Only allows numeric literals, `+`, `-`, `*`, `/`, parentheses, and named variables. Rejects function calls, attribute access, imports.
   - **Value extraction:** `extract_value()` — traverses tool results via dot-separated field paths (e.g. `data.price`) to extract numeric values
   - **Comparison operators:** `gt`, `lt`, `gte`, `lte`, `eq`, `ne` mapped to Python `operator` module functions
   - **WatcherManager class:**
     - Lifecycle: `start()` loads persisted watchers and starts async check loop, `stop()` cancels the loop
     - CRUD: `create_watcher()`, `list_watchers()`, `get_watcher()`, `pause_watcher()`, `resume_watcher()`, `cancel_watcher()`
     - Check loop: single async loop iterates all active watchers, respects `interval_seconds`, handles expiry
     - Check execution: calls tool via `ToolManager`, extracts value, resolves dynamic threshold variables via additional tool calls, compares with operator
     - Firing: publishes `WatcherAlert` on bus, sets `one_shot` to `triggered`, increments `fire_count` for `persistent`
     - Failure handling: tracks `consecutive_failures`, pauses after N failures (configurable), publishes `Notification` to inform user
     - Persistence: saves/loads watchers via `StateStore.kv_set/kv_list` in namespace `"watchers"`
     - Prompt context: `build_watchers_summary()` generates text for agent system prompt

2. **Created `evion/watchers/notifications.py`** (~170 lines) — `NotificationEngine`:
   - Subscribes to `watcher_alert` events on the bus
   - Routes by urgency: `critical`/`high`/`normal` → immediate `Notification` publish, `low` → digest buffer
   - **Digest batching:** periodic async loop flushes low-priority buffer as single digest `Notification` (configurable interval, default 15 min)
   - **Deduplication:** tracks recently sent notification keys with timestamps, skips duplicates within cooldown period (default 5 min)
   - Formats notifications with watcher name, condition, current value, threshold

3. **Updated `evion/core/events.py`:**
   - Added `watcher_name` (str, default `""`) and `threshold_value` (Any, default `None`) fields to `WatcherAlert`

4. **Updated `evion/watchers/__init__.py`:**
   - Import and re-export `WatcherManager`, `Watcher`, `WatcherDefinition`, `CheckDefinition`, `VariableSource`, `NotificationEngine`
   - Set `__all__`

5. **Updated `evion/core/config.py`:**
   - Added `WatchersConfig` (default_interval, max_consecutive_failures)
   - Added `NotificationsConfig` (digest_interval, dedup_cooldown)
   - Added both to root `Config` and `__all__`

6. **Updated `config.example.yaml`:**
   - Added `watchers` section (default_interval: 60, max_consecutive_failures: 3)
   - Added `notifications` section (digest_interval: 900, dedup_cooldown: 300)

7. **Updated `evion/core/runtime.py`:**
   - Import `WatcherManager`, `NotificationEngine`
   - Added `_watcher_manager` and `_notification_engine` attributes + properties
   - Step 6.8: creates WatcherManager (with state_store, tool_manager, bus) and NotificationEngine (with bus), starts both
   - `_cleanup()`: stops notification engine and watcher manager (reverse order) before tool manager
   - Passes `watcher_manager` to `EvionAgent` constructor

8. **Updated `evion/agent/loop.py`:**
   - Added `watcher_manager` parameter to `EvionAgent.__init__`
   - In `_run_task()`: calls `watcher_manager.build_watchers_summary()` and includes in `AgentContext.watchers_summary`

9. **Created `tests/test_f10_watchers.py`** — 79 tests across 16 test classes:
   - `TestSafeEval` (12 tests) — literals, arithmetic, variables, rejection of unsafe constructs
   - `TestExtractValue` (8 tests) — direct values, dict fields, nested paths, error cases
   - `TestWatcherModel` (5 tests) — model creation, serialization, definitions
   - `TestWatcherManagerCRUD` (7 tests) — create, list, pause, resume, cancel, get, errors
   - `TestWatcherCheck` (7 tests) — fire on condition, no fire, one-shot stop, persistent continue, dynamic threshold, result field, all operators
   - `TestWatcherFailures` (3 tests) — failure increment, consecutive pause + notification, success reset
   - `TestWatcherPersistence` (2 tests) — persist across restart, status changes persist
   - `TestWatcherExpiry` (1 test) — expired watcher marked
   - `TestWatchersSummary` (3 tests) — empty, active included, paused excluded
   - `TestNotificationEngine` (7 tests) — start/stop, alert→notification, low batched, digest flush, dedup, normal immediate, empty flush
   - `TestWatcherAlertEvent` (4 tests) — fields, __all__, frozen, defaults
   - `TestConfigSections` (4 tests) — defaults, root config, __all__
   - `TestModuleExports` (4 tests) — watchers init, __all__, manager __all__, notifications __all__
   - `TestRuntimeIntegration` (3 tests) — properties, raises, imports
   - `TestAgentLoopIntegration` (3 tests) — accepts watcher_manager, summary in prompt, empty omitted
   - `TestCheckLoop` (2 tests) — polls at interval, skips paused

### Decisions & Tradeoffs

1. **Safe expression evaluator via `ast` module:** For dynamic thresholds like `"balance * 0.33"`, the threshold string is parsed using Python's `ast.parse(mode='eval')` and evaluated via a restricted walker that only allows numeric literals, basic arithmetic (+, -, *, /), unary operators, and variable names. This prevents code injection while supporting the required arithmetic expressions. Variables are resolved by calling other tools before evaluation.

2. **Single async loop vs per-watcher tasks:** The spec recommends a single loop sorted by next-check-time. Implemented as a single `_check_loop` that iterates all watchers each second, checking if enough time has passed since `last_checked`. This is simpler and more efficient than managing per-watcher timers.

3. **Watcher persistence via kv_store:** Watchers are stored in the state store's `kv_store` with namespace `"watchers"`. Each watcher is serialized as JSON via `model_dump(mode="json")` and deserialized with `model_validate()`. This reuses existing infrastructure without new tables.

4. **NotificationEngine as bus subscriber:** The engine subscribes to `watcher_alert` events and translates them into `Notification` events. Critical/high/normal are published immediately; low-priority go to digest buffer. This decouples alert generation from notification delivery.

5. **Dedup by watcher ID with cooldown:** Deduplication uses `"watcher:{watcher_id}"` as key with a configurable cooldown period (default 300s). This prevents the same watcher from spamming notifications but allows re-notification after the cooldown expires.

6. **No LLM formatting for v1:** The spec mentions optional LLM formatting for critical/high notifications. For v1, all notifications use template-based formatting (watcher name + condition + values). LLM formatting can be added later without changing the architecture.

---

## Tester — Test Results

> This section is filled by the @tester agent.

### Tests Written
_Not yet started_

### Test Results
_Not yet started_

### Issues Found
_Not yet started_

---

## Reviewer — Code Review

> This section is filled by the @reviewer agent.

### Style & Consistency
_Not yet started_

### Issues Found
_Not yet started_

### Suggested Fixes
_Not yet started_

---

## Iteration Log

| Round | Agent        | Action       | Result |
|-------|-------------|-------------|--------|
| 1     | orchestrator | Created spec | ✅     |
| 2     | builder      | Implemented F10 | ✅ 1357/1357 tests passing (79 new) |
