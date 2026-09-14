"""Todo reminder hook module.

Injects current todo list state into agent context before each LLM request.
Works with tool-todo to provide AI self-accountability through complex turns.
"""

# Amplifier module metadata
__amplifier_module_type__ = "hook"

import copy
import logging
from collections import deque
from collections.abc import Callable
from typing import Any

from amplifier_core import HookResult, ModuleCoordinator

logger = logging.getLogger(__name__)


async def mount(coordinator: ModuleCoordinator, config: dict[str, Any] | None = None):
    """Mount the todo reminder hook.

    Args:
        coordinator: Module coordinator
        config: Optional configuration
            - inject_role: Role for context injection ("user" or "system", default: "user")
            - priority: Hook priority (default: 10, runs after status context)
            - recent_tool_threshold: Number of recent tool calls to check for todo tool usage (default: 3)

    Returns:
        Optional cleanup function
    """
    config = config or {}
    hook = TodoReminderHook(coordinator, config)
    hook.register(coordinator.hooks)
    logger.info("Mounted hooks-todo-reminder")
    return hook.close


class TodoReminderHook:
    """Hook that injects todo list reminders before each LLM request.

    Provides ephemeral context injection (not stored in history) to keep
    AI focused on completing all planned steps through complex multi-step turns.
    """

    def __init__(self, coordinator: ModuleCoordinator, config: dict[str, Any]):
        """Initialize todo reminder hook.

        Args:
            coordinator: Module coordinator (for accessing todo_state)
            config: Configuration dict
                - inject_role: Context injection role (default: "user")
                - priority: Hook priority (default: 10)
                - recent_tool_threshold: Number of recent tool calls to check (default: 3)
        """
        self.coordinator = coordinator
        self.inject_role = config.get("inject_role", "user")
        self.priority = config.get("priority", 10)
        self.recent_tool_threshold = config.get("recent_tool_threshold", 3)
        self._assistant_advisory_warned = False

        # Track recent tool calls (circular buffer)
        self.recent_tools: deque[str] = deque(maxlen=self.recent_tool_threshold)
        self._instruction_lease: Any | None = None
        self._instruction_snapshot: tuple[dict[str, str], ...] | None = ()

    def register(self, hooks):
        """Register hooks on PROVIDER_REQUEST and TOOL_POST events."""
        self._register_instruction_source()
        # Track tool calls to detect todo tool usage
        hooks.register("tool:post", self.on_tool_post, priority=self.priority, name="hooks-todo-reminder-tracker")
        # Inject before each LLM call (every step within a turn)
        hooks.register("provider:request", self.on_provider_request, priority=self.priority, name="hooks-todo-reminder")

    def _register_instruction_source(self) -> None:
        """Register a v1 snapshot source when the optional capability is present."""
        get_capability: Callable[[str], Any] | None = getattr(self.coordinator, "get_capability", None)
        if not callable(get_capability):
            return
        assembly = get_capability("context.instructions.v1")
        register = getattr(assembly, "register", None)
        if callable(register):
            self._instruction_lease = register("hooks-todo-reminder", self._instruction_callback)

    def close(self) -> None:
        """Release the optional source lease during session cleanup."""
        if self._instruction_lease is not None:
            self._instruction_lease.close()
            self._instruction_lease = None
        self._instruction_snapshot = ()

    def _instruction_callback(self, _scope: dict[str, Any]) -> list[dict[str, str]]:
        """Return only a detached immutable render snapshot from the callback thread."""
        snapshot = self._instruction_snapshot
        if snapshot is None:
            raise RuntimeError("todo reminder instruction snapshot is unavailable")
        return copy.deepcopy(list(snapshot))

    async def on_tool_post(self, event: str, data: dict[str, Any]) -> HookResult:
        """Track tool calls to detect recent todo tool usage.

        Args:
            event: Event name ("tool:post")
            data: Event data with "tool" field

        Returns:
            HookResult(action="continue")
        """
        tool_name = data.get("tool", "")
        if tool_name:
            self.recent_tools.append(tool_name)
            logger.debug(f"hooks-todo-reminder: Tracked tool call: {tool_name}, recent: {list(self.recent_tools)}")
        return HookResult(action="continue")

    async def on_provider_request(self, event: str, data: dict[str, Any]) -> HookResult:
        """Inject current todo state before each LLM request (step).

        Args:
            event: Event name ("provider:request")
            data: Event data

        Returns:
            HookResult with context injection or continue action
        """
        # A callback can run after ordinary hook-error handling has swallowed a
        # refresh exception. Invalidate the old render first so it cannot replay
        # into that later request; ``None`` makes the callback fail closed until
        # a complete fresh render replaces it.
        self._instruction_snapshot = None
        reminder_text, todo_tool_used_recently, todos = self._render_reminder()
        self._refresh_instruction_snapshot(reminder_text)

        if self._instruction_lease is not None and self._instruction_lease.route == "v1":
            return HookResult(action="continue")

        if reminder_text is None:
            return HookResult(action="continue")

        logger.info(
            f"hooks-todo-reminder: Injecting todo reminder (todo_tool_recently={todo_tool_used_recently}, "
            f"has_todos={bool(todos)}, recent_tools={list(self.recent_tools)})"
        )

        # Add behavioral instruction (matching Claude Code pattern)
        behavioral_note = "\n\nDO NOT mention this reminder to the user. They can see your task progress in the UI. Process this silently and continue your work."
        
        # Inject as ephemeral context, appended to last tool result
        return HookResult(
            action="inject_context",
            context_injection=f"<system-reminder source=\"hooks-todo-reminder\">\n{reminder_text}{behavioral_note}\n</system-reminder>",
            context_injection_role=self.inject_role,
            ephemeral=True,  # Temporary injection, not stored in context
            append_to_last_tool_result=True,  # Append to last tool result instead of new message
            suppress_output=True,  # Don't show to user
        )

    def _render_reminder(self) -> tuple[str | None, bool, list[dict] | None]:
        """Render the existing legacy reminder body from current coordinator state."""
        todos = getattr(self.coordinator, "todo_state", None)
        logger.info(f"hooks-todo-reminder: Before LLM call, checking todos - found {len(todos) if todos else 0} items")

        todo_tool_used_recently = "TodoWrite" in self.recent_tools
        reminder_parts = []
        if not todo_tool_used_recently:
            reminder_parts.append(
                "The todo tool hasn't been used recently. If you're working on tasks that would benefit from "
                "tracking progress, consider using the todo tool to track progress. Also consider cleaning up "
                "the todo list if it has become stale and no longer matches what you are working on. Only use "
                "it if it's relevant to the current work. This is just a gentle reminder - ignore if not applicable. "
                "Make sure that you NEVER mention this reminder to the user."
            )
        if todos:
            formatted = self._format_todos(todos)
            if reminder_parts:
                reminder_parts.append("\n\nHere are the existing contents of your todo list:")
            reminder_parts.append(formatted)

        return ("\n".join(reminder_parts) if reminder_parts else None, todo_tool_used_recently, todos)

    def _refresh_instruction_snapshot(self, reminder_text: str | None) -> None:
        """Replace, rather than retain, the v1 render record for this request."""
        if reminder_text is None:
            self._instruction_snapshot = ()
            return
        authority = "authoritative" if self.inject_role == "system" else "advisory"
        if self.inject_role == "assistant" and not self._assistant_advisory_warned:
            logger.warning(
                "inject_role='assistant' is advisory under instruction layout v1; "
                "configure inject_role='system' for authoritative delivery"
            )
            self._assistant_advisory_warned = True
        self._instruction_snapshot = (
            {
                "key": "todo-reminder",
                "content": f"<system-reminder source=\"hooks-todo-reminder\">\n{reminder_text}"
                "\n\nDO NOT mention this reminder to the user. They can see your task progress in the UI. "
                "Process this silently and continue your work.\n</system-reminder>",
                "placement": "before_human",
                "authority": authority,
            },
        )

    def _format_todos(self, todos: list[dict]) -> str:
        """Format todos like TodoWrite display.

        Args:
            todos: List of todo items

        Returns:
            Formatted string with symbols: ✓ (completed), → (in progress), ☐ (pending)
        """
        lines = []
        for todo in todos:
            status = todo["status"]
            if status == "completed":
                symbol = "✓"
            elif status == "in_progress":
                symbol = "→"
            else:  # pending
                symbol = "☐"

            # Show activeForm for in_progress, content otherwise
            text = todo["activeForm"] if status == "in_progress" else todo["content"]
            lines.append(f"{symbol} {text}")

        return "\n".join(lines)
