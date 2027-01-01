"""Escalation agent: a task is still overdue after several reminders. It suggests what to do (reassign it,
extend the deadline, or check in with the owner) and always waits for an admin, who can change the choice.
Code checks the suggestion: a new owner must be an active member of the team, dates are computed in code."""
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import notifications
from ..ai.analysis import add_working_days, match_owner, resolve_due_date
from ..models import AgentAction, Task, User
from . import memory
from .base import AGENT_RULES, AgentDeps, Proposal, clean_body, clean_text, messages

OPTIONS = ("reassign", "extend", "check_in")


class EscalationDraft(BaseModel):
    option: Literal["reassign", "extend", "check_in"] = Field(
        description="reassign = give it to someone else; extend = new deadline; check_in = ask the owner what blocks them")
    new_owner: str | None = Field(default=None, description="For reassign: a person from CANDIDATES (name or email); else null")
    new_deadline: str | None = Field(default=None, description="For extend: words like 'Friday' or 'in 3 days'; else null")
    reason: str = Field(description="One sentence for the admin explaining the suggestion")
    message: str = Field(description="2-3 sentences to the person who will receive the task or the check-in")


PROMPT = f"""A task is overdue and its owner has already been reminded. Suggest what the admin should do.
{AGENT_RULES}
- Prefer check_in when the owner has few other tasks; reassign when someone else is a better fit or less busy
  (use 'usually handles' and the open task counts); extend when the work just needs more time.
- Only pick a new owner from CANDIDATES."""


class EscalationAgent:
    name = "escalation"

    def gather(self, deps: AgentDeps, target: dict) -> dict | None:
        today = date.fromisoformat(target["today"]) if target.get("today") else date.today()
        with deps.session_factory() as db:
            task = db.get(Task, uuid.UUID(target["task_id"]))
            if task is None or task.status == "done" or not task.approved:
                return None
            owner_email = (task.assignee.email if task.assignee else task.assignee_email) or ""
            users = db.scalars(select(User).where(User.organization_id == task.organization_id,
                                                  User.status == "active")).all()
            open_counts = {}
            for t in db.scalars(select(Task).where(Task.organization_id == task.organization_id,
                                                   Task.approved.is_(True), Task.status != "done")):
                if t.assignee_id:
                    open_counts[t.assignee_id] = open_counts.get(t.assignee_id, 0) + 1
            try:
                with memory.open_store(deps.settings.database_url) as store:
                    hints = memory.hints(store, task.organization_id)
                    suggestion = memory.suggest_owner(store, task.organization_id, task.title,
                                                      {u.email: u.name for u in users if u.email != owner_email})
            except Exception:  # noqa: BLE001 - memory is optional
                hints, suggestion = {}, None
            candidates = [{"email": u.email, "name": u.name, "open_tasks": open_counts.get(u.id, 0),
                           "usually_handles": hints.get(u.email, [])} for u in users if u.email != owner_email]
            return {
                "org_id": str(task.organization_id), "today": today.isoformat(),
                "task": {"id": str(task.id), "title": task.title, "priority": task.priority,
                         "due": task.due_date.isoformat() if task.due_date else None,
                         "overdue_days": (today - task.due_date).days if task.due_date else 0,
                         "nudges": task.nudge_count or 0, "owner_email": owner_email,
                         "owner_name": task.assignee.name if task.assignee else None,
                         "owner_open_tasks": open_counts.get(task.assignee_id, 0),
                         "meeting": task.meeting.title if task.meeting else None,
                         "meeting_id": str(task.meeting_id)},
                "candidates": candidates[:12], "memory_suggestion": suggestion,
            }

    def screen_texts(self, context: dict) -> list[str]:
        return [context["task"]["title"]]

    def draft(self, deps: AgentDeps, context: dict) -> Proposal:
        t, today = context["task"], date.fromisoformat(context["today"])
        cands = "\n".join(f"- {c['name'] or c['email']} <{c['email']}>: {c['open_tasks']} open task(s)"
                          + (f", usually handles {', '.join(c['usually_handles'])}" if c["usually_handles"] else "")
                          for c in context["candidates"]) or "(nobody else)"
        prompt = (f"TODAY: {today:%A %Y-%m-%d}\nTASK: {t['title']} (priority {t['priority']}, from meeting "
                  f"'{t['meeting']}')\nOWNER: {t['owner_name'] or t['owner_email']} ({t['owner_open_tasks']} open task(s))\n"
                  f"OVERDUE: {t['overdue_days']} days, reminded {t['nudges']} times\nCANDIDATES:\n{cands}")
        draft, model = deps.structured(EscalationDraft, messages(PROMPT, prompt), "escalation-agent")

        warnings, option = [], draft.option
        people = [(c["name"], c["email"]) for c in context["candidates"]]
        new_owner = match_owner(draft.new_owner, people) if draft.new_owner else None
        if option == "reassign" and not new_owner and context.get("memory_suggestion"):
            new_owner = context["memory_suggestion"]["email"]
        if option == "reassign" and not new_owner:
            warnings.append("The AI suggested reassigning but named nobody from the team; check in instead or pick someone.")
            option = "check_in"
        new_due = None
        if option == "extend":
            new_due = (resolve_due_date(draft.new_deadline, today, deps.settings.asap_working_days)
                       or add_working_days(today, 3))
            if new_due <= today:
                new_due = add_working_days(today, 3)
        names = {c["email"]: c["name"] for c in context["candidates"]}
        payload = {
            "option": option, "new_owner_email": new_owner, "new_owner_name": names.get(new_owner),
            "new_due": new_due.isoformat() if new_due else None, "reason": clean_text(draft.reason, 400),
            "message": clean_body(draft.message, 700), "task": t, "candidates": context["candidates"],
            "memory_suggestion": context.get("memory_suggestion"),
        }
        who = t["owner_name"] or t["owner_email"] or "unassigned"
        return Proposal(kind="escalation", title=f"Overdue {t['overdue_days']} days: “{t['title']}” ({who})",
                        summary=payload["reason"], payload=payload, meeting_id=t["meeting_id"], task_id=t["id"],
                        model=model, warnings=warnings)

    def apply(self, deps: AgentDeps, action: AgentAction, payload: dict, db) -> dict:
        original = action.payload or {}
        option = payload.get("option", original.get("option"))
        if option not in OPTIONS:
            raise ValueError("Unknown option")
        task = db.get(Task, uuid.UUID(original["task"]["id"]))
        if task is None:
            raise ValueError("The task no longer exists")
        message = clean_body(payload.get("message", original.get("message")), 700)
        allowed = {c["email"] for c in original.get("candidates", [])}
        if option == "reassign":
            email = payload.get("new_owner_email") or original.get("new_owner_email")
            if email not in allowed:
                raise ValueError("Pick a new owner from the team")
            user = db.scalar(select(User).where(User.organization_id == task.organization_id, User.email == email))
            task.assignee, task.assignee_email = user, email
        new_due = payload.get("new_due") if "new_due" in payload else original.get("new_due")
        if new_due and option in ("reassign", "extend"):
            task.due_date = date.fromisoformat(new_due)
        if option in ("reassign", "extend"):
            task.nudge_count, task.last_nudged_on = 0, None
            task.overdue_reminder_sent_on = task.due_reminder_sent_on = None
        db.flush()
        if option == "reassign":
            notifications.notify_tasks_assigned(deps.settings, task.meeting, [task], message=message)
            memory.remember_tasks(deps.settings, [task])
        elif task.assignee is not None:
            from .nudge import task_state

            state, when = task_state(task, date.today())
            subject = "New deadline: " + task.title if option == "extend" else "Checking in: " + task.title
            notifications.send_task_nudge(deps.settings, task.assignee.email, subject=subject[:100],
                                          name=task.assignee.name, message=message,
                                          tasks=[{"title": task.title, "priority": task.priority, "state": state,
                                                  "when": when, "meeting": task.meeting.title if task.meeting else None}])
        return {"option": option, "owner": task.assignee_email,
                "due": task.due_date.isoformat() if task.due_date else None}
