"""Nudge agent: personal reminders for tasks that are overdue, due soon, or urgent and not started.

Code decides WHICH tasks need a reminder (and when it is time to escalate); the AI writes a short, kind
message per person. Sent on its own by default (an admin can switch that off), except when an admin asks
for a reminder from the assistant, or the safety check flags something: then it waits for approval.
"""
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone

from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import notifications
from ..models import AgentAction, Organization, Task, User
from .base import AGENT_RULES, AgentDeps, Proposal, clean_body, clean_text, messages, org_agent_settings, run_agent

log = logging.getLogger(__name__)

OVERDUE_REPEAT_DAYS = 3     # remind about an overdue task again every 3 days
URGENT_REPEAT_DAYS = 2
ESCALATE_AFTER_DAYS = 3     # overdue this long...
ESCALATE_AFTER_NUDGES = 2   # ...and reminded this often -> ask an admin what to do


class NudgeDraft(BaseModel):
    subject: str = Field(description="Short email subject, max 70 characters, no exclamation marks")
    message: str = Field(description="2-4 friendly sentences: what needs attention (most pressing first) and an "
                                     "offer to say if they are blocked. Do not list every task; the list is added below.")


PROMPT = f"""You write a short reminder email to one colleague about their open tasks.
{AGENT_RULES}
- Be kind and specific, never blaming. Mention the most pressing task by name.
- If there is a NOTE FROM AN ADMIN, it is shown separately: don't repeat it, but keep a matching tone."""


def task_state(t: Task, today: date) -> tuple[str, str]:
    """(state, human wording) for a reminder."""
    if t.due_date and t.due_date < today:
        days = (today - t.due_date).days
        return "overdue", f"Overdue · was due {t.due_date:%a %d %b} ({days} day{'s' if days != 1 else ''} ago)"
    if t.due_date and t.due_date <= today + timedelta(days=1):
        return "due_soon", "Due today" if t.due_date == today else "Due tomorrow"
    if t.priority == "urgent" and t.status == "open":
        return "urgent", "Urgent · not started yet" + (f" · due {t.due_date:%a %d %b}" if t.due_date else "")
    return "open", f"Due {t.due_date:%a %d %b}" if t.due_date else "No due date"


class NudgeAgent:
    name = "nudge"

    def gather(self, deps: AgentDeps, target: dict) -> dict | None:
        today = date.fromisoformat(target["today"]) if target.get("today") else date.today()
        with deps.session_factory() as db:
            user = db.get(User, uuid.UUID(target["user_id"]))
            if user is None or user.status != "active":
                return None
            q = select(Task).where(Task.assignee_id == user.id, Task.approved.is_(True), Task.status != "done")
            if target.get("task_ids"):
                q = q.where(Task.id.in_([uuid.UUID(i) for i in target["task_ids"]]))
            tasks = []
            for t in db.scalars(q):
                state, when = task_state(t, today)
                tasks.append({"id": str(t.id), "title": t.title, "priority": t.priority, "state": state,
                              "when": when, "meeting": t.meeting.title if t.meeting else None})
            if not tasks:
                return None
            order = {"overdue": 0, "due_soon": 1, "urgent": 2, "open": 3}
            tasks.sort(key=lambda x: order[x["state"]])
            return {"org_id": str(user.organization_id), "user": {"email": user.email, "name": user.name},
                    "tasks": tasks, "today": today.isoformat(), "note": target.get("note"),
                    "sender": target.get("sender")}

    def screen_texts(self, context: dict) -> list[str]:
        return [t["title"] for t in context["tasks"]] + ([context["note"]] if context.get("note") else [])

    def draft(self, deps: AgentDeps, context: dict) -> Proposal:
        user = context["user"]
        lines = "\n".join(f"- {t['title']} ({t['when']}{', ' + t['priority'] if t['priority'] in ('urgent', 'high') else ''})"
                          for t in context["tasks"])
        prompt = (f"COLLEAGUE: {user['name'] or user['email'].split('@')[0]}\nTODAY: {context['today']}\n"
                  f"TASKS:\n{lines}" + (f"\n\nNOTE FROM AN ADMIN: {context['note']}" if context.get("note") else ""))
        draft, model = deps.structured(NudgeDraft, messages(PROMPT, prompt), "nudge-agent")
        n = len(context["tasks"])
        payload = {"to": user["email"], "name": user["name"], "tasks": context["tasks"], "today": context["today"],
                   "subject": clean_text(draft.subject, 100) or f"Reminder: {n} task{'s' if n != 1 else ''} need attention",
                   "message": clean_body(draft.message, 900), "note": clean_text(context.get("note"), 500) or None,
                   "sender": context.get("sender")}
        return Proposal(kind="nudge_email", title=f"Reminder to {user['name'] or user['email']} about {n} task{'s' if n != 1 else ''}",
                        summary=payload["message"], payload=payload, model=model)

    def apply(self, deps: AgentDeps, action: AgentAction, payload: dict, db) -> dict:
        original = action.payload or {}
        today = date.fromisoformat(original.get("today") or date.today().isoformat())
        sent = notifications.send_task_nudge(
            deps.settings, original["to"], subject=clean_text(payload.get("subject"), 100) or original["subject"],
            name=original.get("name"), message=clean_body(payload.get("message"), 900) or original["message"],
            tasks=original["tasks"], note=clean_text(payload.get("note", original.get("note")), 500) or None,
            sender=original.get("sender"))
        for item in original["tasks"]:
            t = db.get(Task, uuid.UUID(item["id"]))
            if t is None:
                continue
            t.last_nudged_on, t.nudge_count = today, (t.nudge_count or 0) + 1
            if item["state"] == "overdue":
                t.overdue_reminder_sent_on = today
            elif item["state"] == "due_soon":
                t.due_reminder_sent_on = today
        db.flush()
        return {"sent": bool(sent), "tasks": len(original["tasks"])}


def _needs_nudge(t: Task, today: date) -> bool:
    last = t.last_nudged_on
    if t.due_date and t.due_date < today:
        return last is None or (today - last).days >= OVERDUE_REPEAT_DAYS
    if t.due_date and t.due_date <= today + timedelta(days=1):
        return t.due_reminder_sent_on is None and last != today
    if t.priority == "urgent" and t.status == "open":
        created = t.created_at.date() if t.created_at else today
        return created <= today - timedelta(days=1) and (last is None or (today - last).days >= URGENT_REPEAT_DAYS)
    return False


def _needs_escalation(db, t: Task, today: date) -> bool:
    if not (t.due_date and (today - t.due_date).days >= ESCALATE_AFTER_DAYS and (t.nudge_count or 0) >= ESCALATE_AFTER_NUDGES):
        return False
    week_ago = datetime.combine(today - timedelta(days=7), time.min, tzinfo=timezone.utc)
    recent = db.scalar(select(AgentAction.id).where(
        AgentAction.task_id == t.id, AgentAction.agent == "escalation",
        (AgentAction.status == "pending") | (AgentAction.created_at >= week_ago)))
    return recent is None


def daily(deps: AgentDeps, today: date, agents: dict) -> dict:
    """The morning round for every organization that has the nudge agent on. Returns what was done."""
    done = {"nudges": 0, "escalations": 0, "orgs": []}
    with deps.session_factory() as db:
        orgs = [o for o in db.scalars(select(Organization)) if org_agent_settings(o)["nudge"]["enabled"]]
        plan = []
        for org in orgs:
            done["orgs"].append(str(org.id))
            tasks = db.scalars(select(Task).join(User, Task.assignee_id == User.id).where(
                Task.organization_id == org.id, Task.approved.is_(True), Task.status != "done",
                User.status == "active")).all()
            by_user: dict[str, list[str]] = {}
            for t in tasks:
                if _needs_nudge(t, today):
                    by_user.setdefault(str(t.assignee_id), []).append(str(t.id))
            escalate = [str(t.id) for t in tasks
                        if org_agent_settings(org)["escalation"]["enabled"] and _needs_escalation(db, t, today)]
            plan.append((by_user, escalate))
    for by_user, escalate in plan:
        for user_id, task_ids in by_user.items():
            try:
                if run_agent(agents["nudge"], deps, {"user_id": user_id, "task_ids": task_ids, "today": today.isoformat()}):
                    done["nudges"] += 1
            except Exception:  # noqa: BLE001 - one person's reminder must not stop the others
                log.exception("Nudge for user %s failed", user_id)
        for task_id in escalate:
            try:
                if run_agent(agents["escalation"], deps, {"task_id": task_id, "today": today.isoformat()}):
                    done["escalations"] += 1
            except Exception:  # noqa: BLE001
                log.exception("Escalation for task %s failed", task_id)
    log.info("Nudge round %s: %d reminder(s), %d escalation(s)", today, done["nudges"], done["escalations"])
    return done
