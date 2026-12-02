"""Textual application shell for the modular operator screens."""

from __future__ import annotations

import asyncio
from typing import Any

from textual.app import App
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.screen import Screen

from dark_factory.control.base import ControllerError
from dark_factory.ui.screens import (
    Confirm,
    DoneScreen,
    IssueScreen,
    NewWorkScreen,
    OverviewScreen,
    ReleasesScreen,
    SettingsScreen,
    TextPrompt,
    WorkerScreen,
    WorkersScreen,
)
from dark_factory.ui.transport import OperatorTransport


class DarkFactoryApp(App[None]):
    CSS_PATH = "dark_factory.tcss"
    TITLE = "dark-factory"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+q", "quit", "Quit", priority=True, show=False),
        Binding("ctrl+c", "quit", "Quit", priority=True, show=False),
    ]

    def __init__(
        self,
        transport: OperatorTransport,
        actor: str = "operator",
        initial_snapshot: dict[str, Any] | None = None,
        initial_work_item_id: str | None = None,
    ) -> None:
        super().__init__()
        self.transport = transport
        self.actor = actor
        self.snapshot_data: dict[str, Any] = initial_snapshot or {}
        self.initial_work_item_id = initial_work_item_id
        self.connection_error: str | None = None
        self._refreshing = False
        self._refresh_pending = False

    async def on_mount(self) -> None:
        if self.initial_work_item_id:
            await self.refresh_snapshot(
                show_error=False, detail_id=self.initial_work_item_id
            )
        elif not self.snapshot_data:
            await self.refresh_snapshot(show_error=False)
        self.push_screen(OverviewScreen())
        if self.initial_work_item_id:
            self.push_screen(IssueScreen(self.initial_work_item_id))
        self.set_interval(2.0, self.refresh_snapshot)

    def _render_mounted_screen(self, disconnected: bool) -> None:
        screen = self.screen
        if not screen.is_mounted:
            return
        render = getattr(screen, "render_snapshot", None)
        if render:
            try:
                render()
            except NoMatches:
                # A timer may finish while Textual is removing the old screen's
                # children. Its on_mount or the next refresh renders the replacement.
                return
        connection = getattr(screen, "show_connection_state", None)
        if connection:
            connection(disconnected)

    async def refresh_snapshot(
        self, show_error: bool = True, detail_id: str | None = None
    ) -> bool:
        if self._refreshing:
            self._refresh_pending = True
            return False
        self._refreshing = True
        result = False
        try:
            while True:
                self._refresh_pending = False
                wanted_detail = detail_id
                if wanted_detail is None:
                    issue = next(
                        (
                            s
                            for s in reversed(self.screen_stack)
                            if isinstance(s, IssueScreen)
                        ),
                        None,
                    )
                    wanted_detail = issue.work_item_id if issue else None
                try:
                    snapshot = await asyncio.to_thread(
                        self.transport.snapshot, wanted_detail
                    )
                except Exception as exc:
                    message = str(exc)
                    changed = message != self.connection_error
                    self.connection_error = message
                    self._render_mounted_screen(True)
                    if show_error and changed:
                        self.notify(message, severity="error", timeout=8)
                    result = False
                else:
                    self.snapshot_data = snapshot
                    was_disconnected = self.connection_error is not None
                    self.connection_error = None
                    self._render_mounted_screen(False)
                    if was_disconnected:
                        self.notify("Controller connection restored")
                    result = True
                if not self._refresh_pending:
                    return result
        finally:
            self._refreshing = False

    def _show(self, screen: Screen[Any]) -> None:
        if isinstance(self.screen, type(screen)):
            return
        self.push_screen(screen)

    def show_overview(self) -> None:
        if len(self.screen_stack) > 1:
            self.pop_screen()
        elif not isinstance(self.screen, OverviewScreen):
            self.push_screen(OverviewScreen())

    def show_issue(self, work_item_id: str) -> None:
        if (
            isinstance(self.screen, IssueScreen)
            and self.screen.work_item_id == work_item_id
        ):
            return
        self._show(IssueScreen(work_item_id))

    def show_settings(self) -> None:
        self._show(SettingsScreen())

    def show_new_work(self) -> None:
        self._show(NewWorkScreen())

    def show_done(self) -> None:
        self._show(DoneScreen())

    def show_workers(self) -> None:
        self._show(WorkersScreen())

    def show_releases(self) -> None:
        self._show(ReleasesScreen())

    def show_worker(self, worker_id: str) -> None:
        if isinstance(self.screen, WorkerScreen) and self.screen.worker_id == worker_id:
            return
        self._show(WorkerScreen(worker_id))

    async def toggle(self, on: str, off: str, label: str) -> None:
        current = self.snapshot_data.get("dispatch", {}).get(label) == "on"
        command = off if current else on
        prompts = {
            "pause": "Pause? Running steps finish; nothing new starts.",
            "resume": "Resume starting new steps?",
            "drain": "Drain? Running steps finish, then the factory stays idle.",
            "undrain": "Stop draining and start new steps again?",
        }
        await self.confirm_command(command, prompts.get(command, f"{command}?"))

    async def _run(self, name: str, params: dict[str, Any]) -> Any:
        result = await asyncio.to_thread(
            self.transport.command, name, params, self.actor
        )
        await self.refresh_snapshot()
        return result

    async def decide(self, item: dict[str, Any]) -> None:
        """The one forward decision a person can make on this item, if any."""

        status = item["status"]
        number = f"#{item['number']}"
        if status == "awaiting_approval":
            await self.confirm_command(
                "approve",
                f"Approve the plan for {number}? Building starts within its "
                f"{item['cap_cents'] / 100:,.2f} dollar limit.",
                {"work_item_id": item["id"]},
            )
        elif status == "awaiting_review":
            if item["next_action"].get("kind") != "human_review":
                self.notify(
                    "Automated evidence is missing; this can't be accepted",
                    severity="warning",
                )
                return
            remaining = item.get("packet", {}).get("manual_remaining", [])
            if remaining:
                self.notify(
                    f"Record {len(remaining)} manual check(s) with m first",
                    severity="warning",
                )
                return
            outside = item.get("packet", {}).get("external_remaining", [])
            if outside:
                self.notify(
                    f"Waiting on {', '.join(outside)} in the PR; o reads it again",
                    severity="warning",
                )
                return
            packet = item.get("packet", {})
            external = packet.get("external_reviews", {})
            phase = external.get("review_phase")
            outstanding = external.get("outstanding_reviewers") or []
            open_findings = external.get("unresolved_findings") or []
            prompt = f"Accept {number} as it is? Merging stays with you."
            if phase == "pending" or outstanding or open_findings:
                notes = []
                if phase == "pending":
                    notes.append("external remediation reviews are still pending")
                if outstanding:
                    notes.append("outstanding reviewers: " + ", ".join(outstanding))
                if open_findings:
                    notes.append(f"{len(open_findings)} open finding(s)")
                prompt = (
                    f"Accept {number} early ({'; '.join(notes)})? "
                    "Merging stays with you."
                )
            await self.confirm_command(
                "accept",
                prompt,
                {"work_item_id": item["id"], "allow_pending_reviews": True},
            )
        elif status in {"selected", "rejected", "failed", "cancelled"}:
            await self.confirm_command(
                "plan",
                f"{'Replan' if status != 'selected' else 'Start planning'} {number}?",
                {"work_item_id": item["id"]},
            )
        elif status == "interrupted":
            questions = item.get("questions") or []
            if questions:
                first = questions[0] if isinstance(questions[0], dict) else {}
                q_text = str(first.get("question") or "Answer the planner's question")
                rec = str(first.get("recommendation") or "")
                prompt = f"{number}: {q_text}"
                if rec:
                    prompt += f"\nSuggested: {rec}"

                async def submit_answer(reply: str | None) -> None:
                    if not reply:
                        return
                    try:
                        await self._run(
                            "answer", {"work_item_id": item["id"], "message": reply}
                        )
                        self.notify(f"Answer saved; planning {number} again")
                    except (ControllerError, OSError, ValueError) as exc:
                        self.notify(str(exc), severity="error", timeout=8)

                self.push_screen(
                    TextPrompt(
                        prompt,
                        "Type your decision so planning can continue",
                    ),
                    submit_answer,
                )
                return
            blockers = (item.get("interruption") or {}).get("blockers") or []
            if blockers:
                self.notify(
                    "Can't resume: " + "; ".join(blockers) + ". Stop it with n.",
                    severity="warning",
                )
                return
            await self.confirm_command(
                "continue-work",
                f"Resume {number} from its saved work? It stays within the "
                "approved budget and time limit.",
                {"work_item_id": item["id"]},
            )
        else:
            self.notify("Nothing needs your decision here", severity="warning")

    async def intervene(self, item: dict[str, Any]) -> None:
        if item["status"] in {"accepted", "rejected", "cancelled", "failed"}:
            self.notify("Cannot intervene on a terminal item", severity="warning")
            return

        async def send(message: str | None) -> None:
            if not message:
                return
            try:
                await self._run(
                    "intervene", {"work_item_id": item["id"], "message": message}
                )
                self.notify(f"Guidance sent to #{item['number']}")
            except (ControllerError, OSError, ValueError) as exc:
                self.notify(str(exc), severity="error", timeout=8)

        self.push_screen(
            TextPrompt(
                f"Intervene in #{item['number']}?",
                "Guidance to keep the agent moving forward",
            ),
            send,
        )

    async def reject(self, item: dict[str, Any]) -> None:
        if item["status"] == "interrupted":

            async def stop(reason: str | None) -> None:
                if not reason:
                    return
                try:
                    await self._run(
                        "stop-work", {"work_item_id": item["id"], "reason": reason}
                    )
                    self.notify(f"#{item['number']} stopped; replan to continue")
                except (ControllerError, OSError, ValueError) as exc:
                    self.notify(str(exc), severity="error", timeout=8)

            self.push_screen(
                TextPrompt(
                    f"Why are you stopping #{item['number']}?",
                    "This goes to the next plan",
                ),
                stop,
            )
            return
        if item["status"] not in {"awaiting_approval", "awaiting_review"}:
            self.notify(
                "Only a plan or result waiting for you can be rejected",
                severity="warning",
            )
            return

        async def run(reason: str | None) -> None:
            if not reason:
                return
            try:
                await self._run(
                    "reject", {"work_item_id": item["id"], "reason": reason}
                )
                self.notify(f"#{item['number']} sent back")
            except (ControllerError, OSError, ValueError) as exc:
                self.notify(str(exc), severity="error", timeout=8)

        self.push_screen(
            TextPrompt(
                f"Why are you rejecting #{item['number']}?",
                "This goes to the next plan",
            ),
            run,
        )

    async def record_manual_gate(self, item: dict[str, Any]) -> None:
        if item["status"] != "awaiting_review":
            self.notify(
                "Manual checks are recorded when the result is ready",
                severity="warning",
            )
            return
        remaining = item.get("packet", {}).get("manual_remaining", [])
        candidate = item.get("candidates", {}).get(item["repo"], {}).get("commit")
        if not remaining:
            self.notify("No manual checks remain")
            return
        if not candidate:
            self.notify("The candidate isn't available", severity="error")
            return
        gate = remaining[0]

        async def run(evidence: str | None) -> None:
            if not evidence:
                return
            try:
                await self._run(
                    "manual-gate",
                    {
                        "work_item_id": item["id"],
                        "name": gate,
                        "candidate": candidate,
                        "evidence": evidence,
                    },
                )
                self.notify(f"Recorded: {gate}")
            except (ControllerError, OSError, ValueError) as exc:
                self.notify(str(exc), severity="error", timeout=8)

        self.push_screen(
            TextPrompt(
                f"What did you check for “{gate}”?", "What you inspected and saw"
            ),
            run,
        )

    async def add_task(self, item: dict[str, Any], owner_kind: str) -> None:
        async def run(title: str | None) -> None:
            if not title:
                return
            try:
                await self._run(
                    "task-add",
                    {
                        "work_item_id": item["id"],
                        "title": title,
                        "owner_kind": owner_kind,
                        "expected_revision": item["task_revision"],
                    },
                )
                self.notify("Task added to the inbox")
            except (ControllerError, OSError, ValueError) as exc:
                self.notify(str(exc), severity="error", timeout=8)

        self.push_screen(
            TextPrompt(
                "What should the agent do?"
                if owner_kind == "agent"
                else "What do you need to do?",
                "Describe one concrete task",
            ),
            run,
        )

    async def complete_task(self, item: dict[str, Any]) -> None:
        available = [
            task
            for task in item.get("tasks", [])
            if task["owner_kind"] == "human"
            and task["state"] not in {"done", "cancelled"}
        ]
        if not available:
            self.notify("No human task is ready to complete")
            return

        async def choose(value: str | None) -> None:
            if not value:
                return
            try:
                index = int(value)
            except ValueError:
                index = 0
            if index < 1 or index > len(available):
                self.notify(
                    "Enter a task number shown in the Tasks tab", severity="warning"
                )
                return
            task = available[index - 1]

            async def finish(evidence: str | None = "") -> None:
                if task.get("manual_gate") and not evidence:
                    return
                try:
                    await self._run(
                        "task-complete",
                        {
                            "work_item_id": item["id"],
                            "task_id": task["id"],
                            "expected_revision": item["task_revision"],
                            "evidence": evidence or "",
                        },
                    )
                    self.notify(f"Completed: {task['title']}")
                except (ControllerError, OSError, ValueError) as exc:
                    self.notify(str(exc), severity="error", timeout=8)

            if task.get("manual_gate"):
                self.push_screen(
                    TextPrompt(
                        "What did you verify on the exact candidate?",
                        "Required evidence",
                    ),
                    finish,
                )
            else:
                await finish()

        if len(available) == 1:
            await choose("1")
            return
        self.push_screen(
            TextPrompt(
                "Which human task did you complete?", "Task number from the Tasks tab"
            ),
            choose,
        )

    async def read_outside_reviews(self, item: dict[str, Any]) -> None:
        if item["status"] != "awaiting_review":
            self.notify(
                "Outside reviews are read once the result is ready",
                severity="warning",
            )
            return
        pr = (item.get("packet", {}).get("external_reviews") or {}).get("pr")

        async def run(number: int | None) -> bool:
            """Read the PR; False when the controller needs a PR number."""
            try:
                result = await self._run(
                    "pr-evidence", {"work_item_id": item["id"], "number": number}
                )
            except (ControllerError, OSError, ValueError) as exc:
                if number is None and "name the pull request" in str(exc):
                    return False
                self.notify(str(exc), severity="error", timeout=8)
                return True
            waiting = result.get("remaining", [])
            self.notify(
                f"Still waiting on {', '.join(waiting)}"
                if waiting
                else "Outside reviews passed on this candidate"
            )
            return True

        # A known PR, or one opened by create-pr, is read without asking.
        if await run(pr["number"] if pr else None):
            return

        async def ask(answer: str | None) -> None:
            digits = (answer or "").strip().lstrip("#")
            if digits.isdigit():
                await run(int(digits))
            elif digits:
                self.notify("Enter a PR number", severity="warning")

        self.push_screen(
            TextPrompt(
                f"Which pull request holds the candidate for #{item['number']}?",
                "PR number, e.g. 42",
            ),
            ask,
        )

    async def start_planning(self, issues: list[dict[str, Any]]) -> None:
        async def run(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                result = await asyncio.to_thread(
                    self.transport.command, "intake", {"issues": issues}, self.actor
                )
                for work_item_id in result["ids"]:
                    await asyncio.to_thread(
                        self.transport.command,
                        "plan",
                        {"work_item_id": work_item_id},
                        self.actor,
                    )
                await self.refresh_snapshot()
                self.show_overview()
                self.notify(f"Planning started for {len(result['ids'])}")
            except Exception as exc:  # Textual must surface controller errors.
                self.notify(str(exc), severity="error", timeout=8)

        count = len(issues)
        self.push_screen(
            Confirm(
                f"Start planning {count} issue{'s' if count != 1 else ''}? "
                "Nothing is built until you approve each plan."
            ),
            run,
        )

    async def confirm_command(
        self,
        name: str,
        prompt: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        async def run(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                await asyncio.to_thread(
                    self.transport.command, name, params or {}, self.actor
                )
                await self.refresh_snapshot()
                self.notify(f"{name} recorded")
            except (ControllerError, OSError, ValueError) as exc:
                self.notify(str(exc), severity="error", timeout=8)

        self.push_screen(Confirm(prompt), run)


def run_tui(
    transport: OperatorTransport,
    actor: str = "operator",
    initial_work_item_id: str | None = None,
) -> None:
    # Connect before switching the terminal into application mode. A mistyped
    # URL or stopped controller should fail as a normal CLI error, not leave a
    # blank TUI refreshing forever.
    snapshot = transport.snapshot()
    DarkFactoryApp(transport, actor, snapshot, initial_work_item_id).run()
