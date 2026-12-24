"""Textual screens for ``continuity board`` (optional ``tui`` extra)."""

from __future__ import annotations

import asyncio
import signal
import sys
from typing import Any

try:
    import termios
except ImportError:
    termios = None

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, ListItem, ListView, Select, Static

from .board import CLOSE_KINDS, FILTERS, BoardModel


def _bar(done: int, total: int, width: int = 10) -> str:
    filled = round(width * done / total) if total else 0
    return "#" * filled + "." * (width - filled)


class FormScreen(ModalScreen[dict | None]):
    """A small form: text inputs and selects, OK or Cancel. Returns the values or None."""

    DEFAULT_CSS = """
    FormScreen { align: center middle; }
    #form { width: 70; height: auto; border: round $accent; padding: 1 2; background: $surface; }
    #form Label { margin-top: 1; }
    #buttons { height: auto; margin-top: 1; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, fields: list[tuple[str, str, Any]], message: str = "") -> None:
        super().__init__()
        self.form_title = title
        self.fields = fields
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="form"):
            yield Static(f"[b]{self.form_title}[/b]")
            if self.message:
                yield Static(self.message)
            for name, label, spec in self.fields:
                yield Label(label)
                if isinstance(spec, (list, tuple)):
                    yield Select([(str(v), v) for v in spec], value=spec[0], allow_blank=False, id=f"f-{name}")
                else:
                    yield Input(value=str(spec or ""), id=f"f-{name}")
            with Horizontal(id="buttons"):
                yield Button("OK", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    def values(self) -> dict:
        out = {}
        for name, _, _ in self.fields:
            widget = self.query_one(f"#f-{name}")
            out[name] = widget.value
        return out

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self.values() if event.button.id == "ok" else None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(self.values())

    def action_cancel(self) -> None:
        self.dismiss(None)


class BoardApp(App):
    """Projects | goal, milestones and cards | card detail."""

    TITLE = "Continuity board"
    CSS = """
    #projects { width: 24; border-right: solid $primary; }
    #middle { width: 1fr; }
    #goal { height: auto; max-height: 9; padding: 0 1; border-bottom: solid $primary; }
    #cards { height: 1fr; }
    #detail-scroll { width: 45%; border-left: solid $primary; }
    #detail { padding: 0 1; }
    """
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("1", "filter('open')", "Open"),
        Binding("2", "filter('review')", "Review"),
        Binding("3", "filter('queued')", "Queued"),
        Binding("4", "filter('blocked')", "Blocked"),
        Binding("0", "filter('all')", "All"),
        Binding("slash", "search", "Search"),
        Binding("a", "accept", "Accept"),
        Binding("c", "close_card", "Close"),
        Binding("o", "reopen", "Reopen"),
        Binding("p", "priority", "Priority"),
        Binding("m", "milestone", "Milestone"),
        Binding("x", "archive", "Archive"),
        Binding("B", "bulk", "Bulk"),
        Binding("g", "goal", "Goal"),
        Binding("M", "add_milestone", "Add milestone", show=False),
        Binding("f", "cycle_milestone", "Milestone filter", show=False),
    ]

    def __init__(self, model: BoardModel, project_id: str | None = None) -> None:
        super().__init__()
        self.model = model
        self.initial_project = project_id
        self.status_filter = "open"
        self.query_text = ""
        self.milestone_filter: str | None = None
        self._previous_sighup_handler = None
        self._watch_terminal = False
        self.terminal_lost = False

    # ------------------------------------------------------------- layout

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield ListView(id="projects")
            with Vertical(id="middle"):
                yield Static(id="goal")
                yield DataTable(id="cards", cursor_type="row", zebra_stripes=True)
            with VerticalScroll(id="detail-scroll"):
                yield Static("Select a card", id="detail")
        yield Footer()

    def on_mount(self) -> None:
        self._watch_terminal = sys.stdin.isatty()
        if self._watch_terminal and hasattr(signal, "SIGHUP"):
            try:
                asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, self._handle_sighup)
                self._previous_sighup_handler = True
            except (NotImplementedError, RuntimeError, ValueError):
                self._previous_sighup_handler = None
        if self._watch_terminal:
            self.set_interval(1, self._check_terminal)
        table = self.query_one("#cards", DataTable)
        table.add_columns("ID", "Title", "Status", "Assignee", "Pri", "Updated", "Milestone")
        projects = self.model.projects()
        view = self.query_one("#projects", ListView)
        for project_id in projects:
            view.append(ListItem(Label(project_id), name=project_id))
        if projects:
            start = self.initial_project if self.initial_project in projects else projects[0]
            view.index = projects.index(start)
            self.open_project(start)

    def on_unmount(self) -> None:
        if self._previous_sighup_handler:
            try:
                asyncio.get_running_loop().remove_signal_handler(signal.SIGHUP)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
            self._previous_sighup_handler = None

    def _handle_sighup(self) -> None:
        # Runs on the event loop via add_signal_handler, not inside a raw signal frame.
        self.terminal_lost = True
        self.exit(return_code=1)

    def _check_terminal(self) -> None:
        if not self._watch_terminal:
            return
        try:
            if termios is not None:
                termios.tcgetattr(sys.stdin.fileno())
            elif not sys.stdin.isatty():
                raise OSError("stdin is no longer a terminal")
        except (OSError, ValueError, termios.error if termios is not None else OSError):
            self.terminal_lost = True
            self.exit(return_code=1)

    # ------------------------------------------------------------- rendering

    def open_project(self, project_id: str) -> None:
        try:
            self.model.load(project_id)
        except Exception as exc:
            self.notify(f"{project_id}: {exc}", severity="error")
            return
        self.milestone_filter = None
        self.render_all()

    def render_all(self, keep: str | None = None) -> None:
        self.render_goal()
        self.render_cards(keep)

    def render_goal(self) -> None:
        goal = self.model.goals.get("goal")
        counts = self.model.counts()
        lines = [
            f"[b]{self.model.project_id}[/b]  open {counts['open']} · review {counts['review']} · "
            f"queued {counts['queued']} · blocked {counts['blocked']} · all {counts['all']} · archived {counts['archived']}"
        ]
        lines.append(f"Goal: {goal['title']}" if goal else "No goal yet — press g to set one")
        for item in self.model.milestone_progress()[:6]:
            mark = ">" if item["milestone_id"] == self.milestone_filter else " "
            done = item["counts"]["done"]
            lines.append(f"{mark} [{_bar(done, item['total'])}] {done}/{item['total']}  {item['milestone_id']}: {item['title']} ({item['status']})")
        filt = f"filter: {self.status_filter}" + (f" · search: {self.query_text}" if self.query_text else "")
        if self.milestone_filter:
            filt += f" · milestone: {self.milestone_filter}"
        lines.append(f"[dim]{filt}[/dim]")
        self.query_one("#goal", Static).update("\n".join(lines))

    def render_cards(self, keep: str | None = None) -> None:
        table = self.query_one("#cards", DataTable)
        table.clear()
        rows = self.model.rows(self.status_filter, self.query_text, self.milestone_filter)
        for row in rows:
            table.add_row(row["task_id"], row["title"][:60], row["status"], row["assignee"],
                          row["priority"], row["updated"], row["milestone"], key=row["task_id"])
        if keep and any(r["task_id"] == keep for r in rows):
            table.move_cursor(row=[r["task_id"] for r in rows].index(keep))
        self.render_detail(self.selected_id())

    def selected_id(self) -> str | None:
        table = self.query_one("#cards", DataTable)
        if not table.row_count:
            return None
        try:
            key, _ = table.coordinate_to_cell_key((table.cursor_row, 0))
        except Exception:
            return None
        return key.value

    def render_detail(self, task_id: str | None) -> None:
        widget = self.query_one("#detail", Static)
        if not task_id:
            widget.update("No card selected")
            return
        d = self.model.detail(task_id)
        if not d:
            widget.update("Card not found")
            return
        task = d["task"]
        lines = [
            f"[b]{task['task_id']}[/b]",
            task.get("title", ""),
            f"status {task['status']} · {task.get('assignee') or 'unassigned'} · {task.get('priority', '')}",
            f"milestone {d['milestone'] or '-'}",
            f"verification: {d['stamp']}",
        ]
        if d["gaps"]:
            lines.append("gate gaps: " + "; ".join(d["gaps"]))
        if d["review"]:
            rev = d["review"]
            verdict_label = rev.get("verdict") or rev.get("state")
            stale_suffix = " (stale)" if rev.get("stale") and rev.get("verdict") else ""
            lines.append(f"verdict: {verdict_label}{stale_suffix}")
            for finding in rev.get("findings") or []:
                if not isinstance(finding, dict):
                    continue
                loc = f"{finding.get('file', '')}:{finding['line']}" if finding.get("line") else str(finding.get("file", ""))
                lines.append(f"  [{finding.get('severity')}] {loc} — {finding.get('summary')}")
            if rev.get("not_verified"):
                lines.append("  not_verified: " + "; ".join(str(x) for x in rev["not_verified"]))
        if d["check_changes"]:
            lines.append("checks changed: " + ", ".join(f["path"] for f in d["check_changes"][:5]))
        if d.get("writing_warnings"):
            lines.append(
                "writing warnings: "
                + "; ".join(
                    f"[{w.get('code')}] {w.get('location')}: {w.get('suggestion')}"
                    for w in d["writing_warnings"][:8]
                )
            )
        if d["close"]:
            lines.append(f"closed: {d['close'].get('kind')} — {d['close'].get('reason')}")
        if d["report_headings"]:
            lines += ["", "[b]Report[/b]", *d["report_headings"]]
        lines += ["", "[b]Body[/b]", d["body"]]
        widget.update("\n".join(lines))

    # ------------------------------------------------------------- events

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.item and event.item.name:
            self.open_project(event.item.name)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.render_detail(event.row_key.value if event.row_key else None)

    # ------------------------------------------------------------- actions

    def run_action_safely(self, label: str, func, *args, **kwargs):
        keep = self.selected_id()
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            self.notify(f"{label}: {exc}", severity="error", timeout=8)
            return None
        self.model.refresh()
        self.render_all(keep)
        return result

    def action_refresh(self) -> None:
        self.model.refresh()
        self.render_all(self.selected_id())

    def action_filter(self, name: str) -> None:
        if name in FILTERS:
            self.status_filter = name
            self.render_all()

    def action_cycle_milestone(self) -> None:
        ids = [None, *[m["milestone_id"] for m in self.model.goals.get("milestones") or []]]
        current = ids.index(self.milestone_filter) if self.milestone_filter in ids else 0
        self.milestone_filter = ids[(current + 1) % len(ids)]
        self.render_all()

    def action_search(self) -> None:
        def done(values):
            if values is not None:
                self.query_text = values["q"]
                self.render_all()
        self.push_screen(FormScreen("Search cards", [("q", "ID or title contains", self.query_text)]), done)

    def action_accept(self) -> None:
        task_id = self.selected_id()
        if task_id and self.run_action_safely("accept", self.model.accept, task_id) is not None:
            self.notify(f"{task_id} accepted")

    def action_close_card(self) -> None:
        task_id = self.selected_id()
        if not task_id:
            return

        def done(values):
            if values and values["reason"].strip():
                if self.run_action_safely("close", self.model.close, task_id, values["kind"], values["reason"]) is not None:
                    self.notify(f"{task_id} closed ({values['kind']})")
        self.push_screen(FormScreen(f"Close {task_id}", [("kind", "Kind", list(CLOSE_KINDS)), ("reason", "Reason", "")]), done)

    def action_reopen(self) -> None:
        task_id = self.selected_id()
        if not task_id:
            return

        def done(values):
            if values and values["reason"].strip():
                if self.run_action_safely("reopen", self.model.reopen, task_id, values["reason"]) is not None:
                    self.notify(f"{task_id} reopened")
        self.push_screen(FormScreen(f"Reopen {task_id}", [("reason", "Reason", "")]), done)

    def action_priority(self) -> None:
        task_id = self.selected_id()
        if task_id:
            new = self.run_action_safely("priority", self.model.cycle_priority, task_id)
            if new:
                self.notify(f"{task_id} priority {new}")

    def action_milestone(self) -> None:
        task_id = self.selected_id()
        milestones = [m["milestone_id"] for m in self.model.goals.get("milestones") or []]
        if not task_id:
            return
        if not milestones:
            self.notify("No milestones yet — press M to add one", severity="warning")
            return

        def done(values):
            if values:
                choice = None if values["m"] == "(none)" else values["m"]
                done_ok = self.run_action_safely("milestone", lambda: self.model.set_milestone(task_id, choice) or True)
                if done_ok:
                    self.notify(f"{task_id} → {choice or 'no milestone'}")
        self.push_screen(FormScreen(f"Milestone for {task_id}", [("m", "Milestone", [*milestones, "(none)"])]), done)

    def action_archive(self) -> None:
        task_id = self.selected_id()
        if not task_id:
            return

        def done(values):
            if values is not None and self.run_action_safely("archive", self.model.archive, [task_id], None, True) is not None:
                self.notify(f"{task_id} archived")
        self.push_screen(FormScreen(f"Archive {task_id}?", [], "Ended cards move to the archive file and stay readable."), done)

    def action_bulk(self) -> None:
        def chosen(values):
            if not values or not values["reason"].strip():
                return
            days = values["days"].strip()
            criteria = dict(status=values["status"] or None,
                            updated_before=f"{days}d" if days else None,
                            query=values["query"] or None, assignee=values["assignee"] or None,
                            kind=values["kind"], reason=values["reason"])
            try:
                preview = self.model.bulk_close(**criteria, apply=False)
            except Exception as exc:
                self.notify(f"bulk: {exc}", severity="error", timeout=8)
                return
            count = preview.get("count", 0)
            sample = ", ".join((preview.get("ids") or [])[:8])
            if not count:
                self.notify("No card matches")
                return

            def confirmed(answer):
                if answer is not None:
                    result = self.run_action_safely("bulk", self.model.bulk_close, **criteria, apply=True)
                    if result is not None:
                        self.notify(f"closed {result.get('count')} cards · batch {result.get('batch_id', '')[:8]}")
            self.push_screen(FormScreen(f"Close {count} cards?", [], f"{sample}{' …' if count > 8 else ''}"), confirmed)

        fields = [("status", "Status (queued, blocked, ready-for-review …)", "queued"),
                  ("days", "Not updated for N days", "30"), ("query", "Title contains", ""),
                  ("assignee", "Assignee", ""), ("kind", "Close as", list(CLOSE_KINDS)), ("reason", "Reason", "")]
        self.push_screen(FormScreen("Bulk close — preview first", fields), chosen)

    def action_goal(self) -> None:
        goal = self.model.goals.get("goal") or {}

        def done(values):
            if values and values["title"].strip():
                self.run_action_safely("goal", self.model.set_goal, values["title"].strip())
        self.push_screen(FormScreen("Project goal", [("title", "Title", goal.get("title", ""))]), done)

    def action_add_milestone(self) -> None:
        def done(values):
            if values and values["id"].strip() and values["title"].strip():
                self.run_action_safely("milestone", self.model.add_milestone, values["id"].strip(), values["title"].strip())
        self.push_screen(FormScreen("Add milestone", [("id", "Milestone ID", ""), ("title", "Title", "")]), done)
