"""Focused tests for the optional v1 instruction-assembly source."""

from __future__ import annotations

import copy
import importlib
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from amplifier_module_hooks_todo_reminder import TodoReminderHook, mount


class _Hooks:
    def __init__(self, events: list[str] | None = None) -> None:
        self.handlers: dict[str, Any] = {}
        self.events = events if events is not None else []

    def register(self, event: str, handler: Any, **_kwargs: Any) -> None:
        self.events.append(f"hook:{event}")
        self.handlers[event] = handler


class _Lease:
    def __init__(self, route: str = "pending") -> None:
        self.route = route
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Assembly:
    def __init__(self, events: list[str] | None = None) -> None:
        self.events = events if events is not None else []
        self.lease = _Lease()
        self.callback: Any | None = None

    def register(self, source_id: str, callback: Any) -> _Lease:
        self.events.append(f"assembly:{source_id}")
        self.callback = callback
        return self.lease


class _Coordinator:
    def __init__(self, assembly: _Assembly | None = None) -> None:
        self.hooks = _Hooks(assembly.events if assembly else None)
        self._todo_state: list[dict[str, str]] | None = None
        self.render_error: BaseException | None = None
        self.assembly = assembly

    @property
    def todo_state(self) -> list[dict[str, str]] | None:
        if self.render_error is not None:
            raise self.render_error
        return self._todo_state

    @todo_state.setter
    def todo_state(self, value: list[dict[str, str]] | None) -> None:
        self._todo_state = value

    def get_capability(self, name: str) -> _Assembly | None:
        assert name == "context.instructions.v1"
        return self.assembly


@pytest.mark.asyncio
async def test_v1_snapshot_refreshes_on_each_provider_request_and_clears() -> None:
    assembly = _Assembly()
    coordinator = _Coordinator(assembly)
    hook = TodoReminderHook(coordinator, {})
    hook.register(coordinator.hooks)

    assert assembly.events == [
        "assembly:hooks-todo-reminder",
        "hook:tool:post",
        "hook:provider:request",
    ]

    assembly.lease.route = "v1"
    coordinator.todo_state = [{"content": "Write tests", "activeForm": "Writing tests", "status": "pending"}]
    assert (await hook.on_provider_request("provider:request", {})).action == "continue"
    first = assembly.callback({"request_id": "one"})
    assert first[0]["placement"] == "before_human"
    assert first[0]["authority"] == "advisory"
    assert "☐ Write tests" in first[0]["content"]

    first[0]["content"] = "mutated by callback consumer"
    assert "mutated by callback consumer" not in assembly.callback({"request_id": "one"})[0]["content"]

    coordinator.todo_state = [{"content": "Write tests", "activeForm": "Writing tests", "status": "completed"}]
    assert (await hook.on_provider_request("provider:request", {})).action == "continue"
    second = assembly.callback({"request_id": "two"})
    assert "✓ Write tests" in second[0]["content"]
    assert "☐ Write tests" not in second[0]["content"]

    await hook.on_tool_post("tool:post", {"tool": "TodoWrite"})
    coordinator.todo_state = None
    assert (await hook.on_provider_request("provider:request", {})).action == "continue"
    assert assembly.callback({"request_id": "three"}) == []


@pytest.mark.asyncio
async def test_v1_snapshot_fails_closed_after_refresh_error_and_recovers() -> None:
    assembly = _Assembly()
    coordinator = _Coordinator(assembly)
    hook = TodoReminderHook(coordinator, {})
    hook.register(coordinator.hooks)
    assembly.lease.route = "v1"

    coordinator.todo_state = [{"content": "Body A", "activeForm": "Body A", "status": "pending"}]
    assert (await hook.on_provider_request("provider:request", {})).action == "continue"
    assert "☐ Body A" in assembly.callback({"request_id": "one"})[0]["content"]

    coordinator.render_error = RuntimeError("unfiltered refresh error payload")
    try:
        await hook.on_provider_request("provider:request", {})
    except RuntimeError as error:
        assert str(error) == "unfiltered refresh error payload"
    else:
        pytest.fail("the simulated refresh error must reach the ordinary hook")

    with pytest.raises(RuntimeError, match="snapshot is unavailable") as callback_error:
        assembly.callback({"request_id": "two"})
    assert "Body A" not in str(callback_error.value)
    assert "unfiltered refresh error payload" not in str(callback_error.value)

    coordinator.render_error = None
    coordinator.todo_state = [{"content": "Body B", "activeForm": "Body B", "status": "pending"}]
    assert (await hook.on_provider_request("provider:request", {})).action == "continue"
    recovered = assembly.callback({"request_id": "three"})
    assert "☐ Body B" in recovered[0]["content"]
    assert "Body A" not in recovered[0]["content"]


@pytest.mark.asyncio
async def test_legacy_and_pending_routes_preserve_legacy_delivery() -> None:
    no_capability = _Coordinator()
    legacy_hook = TodoReminderHook(no_capability, {})
    legacy_hook.register(no_capability.hooks)
    no_capability.todo_state = [{"content": "Legacy", "activeForm": "Legacy", "status": "pending"}]
    legacy = await legacy_hook.on_provider_request("provider:request", {})
    assert legacy.action == "inject_context"
    assert legacy.append_to_last_tool_result is True

    assembly = _Assembly()
    coordinator = _Coordinator(assembly)
    hook = TodoReminderHook(coordinator, {})
    hook.register(coordinator.hooks)
    coordinator.todo_state = [{"content": "Pending", "activeForm": "Pending", "status": "pending"}]
    pending = await hook.on_provider_request("provider:request", {})
    assert pending.action == "inject_context"

    assembly.lease.route = "v1"
    v1 = await hook.on_provider_request("provider:request", {})
    assert v1.action == "continue"
    records = assembly.callback({"request_id": "v1"})
    assert len(records) == 1
    assert "☐ Pending" in records[0]["content"]
    assert records[0]["authority"] == "advisory"


@pytest.mark.asyncio
async def test_v1_authority_follows_inject_role_and_warns_once_for_assistant(caplog) -> None:
    """System is authoritative; default and deprecated assistant roles are advisory."""
    async def authority_for(inject_role: str | None) -> str:
        assembly = _Assembly()
        coordinator = _Coordinator(assembly)
        config = {} if inject_role is None else {"inject_role": inject_role}
        hook = TodoReminderHook(coordinator, config)
        hook.register(coordinator.hooks)
        coordinator.todo_state = [
            {"content": "Task", "activeForm": "Working", "status": "pending"}
        ]
        assembly.lease.route = "v1"
        await hook.on_provider_request("provider:request", {})
        return assembly.callback({"request_id": inject_role or "default"})[0]["authority"]

    assert await authority_for(None) == "advisory"
    assert await authority_for("system") == "authoritative"

    assembly = _Assembly()
    coordinator = _Coordinator(assembly)
    hook = TodoReminderHook(coordinator, {"inject_role": "assistant"})
    hook.register(coordinator.hooks)
    coordinator.todo_state = [{"content": "Task", "activeForm": "Working", "status": "pending"}]
    assembly.lease.route = "v1"
    await hook.on_provider_request("provider:request", {})
    await hook.on_provider_request("provider:request", {})

    assert assembly.callback({"request_id": "assistant"})[0]["authority"] == "advisory"
    warnings = [
        record.message
        for record in caplog.records
        if "inject_role='assistant' is advisory" in record.message
    ]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_cleanup_closes_source_and_fresh_mount_starts_empty() -> None:
    first = _Assembly()
    first_coordinator = _Coordinator(first)
    cleanup = await mount(first_coordinator, {})
    first_coordinator.todo_state = [{"content": "Old", "activeForm": "Old", "status": "pending"}]
    await first_coordinator.hooks.handlers["provider:request"]("provider:request", {})
    assert first.callback({"request_id": "old"})

    cleanup()
    assert first.lease.closed is True

    second = _Assembly()
    second_coordinator = _Coordinator(second)
    await mount(second_coordinator, {})
    assert second.callback({"request_id": "fresh"}) == []


@pytest.mark.asyncio
async def test_optional_context_simple_source_assembles_single_system_record() -> None:
    source = os.environ.get("AMPLIFIER_CONTEXT_SIMPLE_TEST_SOURCE")
    if not source:
        pytest.skip("set AMPLIFIER_CONTEXT_SIMPLE_TEST_SOURCE to run against the context-simple candidate")

    source_path = str(Path(source))
    sys.path.insert(0, source_path)
    try:
        instructions = importlib.import_module("amplifier_module_context_simple.instructions")
        context_module = importlib.import_module("amplifier_module_context_simple")
    finally:
        sys.path.remove(source_path)

    class Coordinator(_Coordinator):
        def __init__(self) -> None:
            super().__init__()
            self.capabilities: dict[str, Any] = {}

        def get_capability(self, name: str) -> Any:
            return self.capabilities.get(name)

        async def process_hook_result(self, result: Any, **_kwargs: Any) -> Any:
            return result

    class V1Provider:
        instruction_layout_version = 1
        instruction_layout_authority_v1 = True

    coordinator = Coordinator()
    context = context_module.SimpleContextManager(
        max_tokens=2_000,
        compact_threshold=0.2,
        target_usage=0.1,
        compaction_notice_enabled=False,
    )
    assembly = instructions.InstructionAssembly(context, coordinator, session_id="todo-test")
    coordinator.capabilities["context.instructions.v1"] = assembly
    hook = TodoReminderHook(coordinator, {})
    hook.register(coordinator.hooks)
    coordinator.todo_state = [{"content": "Current", "activeForm": "Current", "status": "pending"}]

    anchor = {"version": 1, "input_id": "input-1", "origin": "human", "message_id": "m1"}
    base = [{"role": "user", "content": "prompt", "message_id": "m1", "metadata": {"amplifier:input": anchor}}]

    async def base_view(_reservation: int) -> tuple[list[dict[str, Any]], None]:
        return copy.deepcopy(base), None

    async def render(request_id: str) -> tuple[Any, list[dict[str, Any]]]:
        async with assembly.request({"request_id": request_id, "input_anchor": anchor}, V1Provider()):
            result = await hook.on_provider_request("provider:request", {})
            messages = await assembly.prepare(
                request_id=request_id,
                provider=V1Provider(),
                base_view=base_view,
                budget=2_000,
            )
        return result, messages

    first_result, first_messages = await render("one")
    assert first_result.action == "continue"
    assert [message["role"] for message in first_messages] == ["system", "user"]
    assert first_messages[0]["content"].count("☐ Current") == 1

    coordinator.render_error = RuntimeError("unfiltered refresh error payload")
    anchor_error = None
    async with assembly.request({"request_id": "two", "input_anchor": anchor}, V1Provider()):
        try:
            await hook.on_provider_request("provider:request", {})
        except RuntimeError as error:
            anchor_error = error
        else:
            pytest.fail("the simulated refresh error must reach the ordinary hook")
        with pytest.raises(RuntimeError, match="snapshot is unavailable") as callback_error:
            await assembly.prepare(
                request_id="two",
                provider=V1Provider(),
                base_view=base_view,
                budget=2_000,
            )
    assert str(anchor_error) == "unfiltered refresh error payload"
    assert "Current" not in str(callback_error.value)
    assert "unfiltered refresh error payload" not in str(callback_error.value)

    coordinator.render_error = None
    coordinator.todo_state = [{"content": "Recovered", "activeForm": "Recovered", "status": "completed"}]
    second_result, second_messages = await render("three")
    assert second_result.action == "continue"
    assert second_messages[0]["content"].count("✓ Recovered") == 1
    assert "Current" not in second_messages[0]["content"]

    await hook.on_tool_post("tool:post", {"tool": "TodoWrite"})
    coordinator.todo_state = None
    third_result, third_messages = await render("four")
    assert third_result.action == "continue"
    assert third_messages == base
