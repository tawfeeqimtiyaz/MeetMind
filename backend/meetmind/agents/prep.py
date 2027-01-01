"""Meeting-prep agent: the day before a scheduled meeting, an agenda built from the participants' open
tasks, and the decisions and open questions of their recent meetings. After approval the agenda is saved
on the meeting (so the AI analysis knows it too) and emailed to the participants."""
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import notifications
from ..ai.analysis import match_owner
from ..models import AgentAction, Meeting, MeetingParticipant, Task
from .base import AGENT_RULES, AgentDeps, Proposal, clean_text, messages

MAX_ITEMS = 8
MAX_MINUTES = 90


class AgendaItem(BaseModel):
    title: str = Field(description="Short agenda point")
    minutes: int = Field(description="Time to spend, 2-30")
    owner: str | None = Field(default=None, description="Participant who leads this point (name or email), or null")
    why: str = Field(description="One short sentence: why this point is on the agenda (e.g. 'overdue since Tue')")


class AgendaDraft(BaseModel):
    goal: str = Field(description="One sentence: what the meeting should achieve")
    items: list[AgendaItem] = Field(description="3-7 agenda points, most important first")
    prep_notes: list[str] = Field(description="Up to 4 things participants should check or bring; empty if none")


PROMPT = f"""You prepare the agenda for an upcoming meeting.
{AGENT_RULES}
- Build points from what is open: overdue or due-soon tasks, open questions and decisions to follow up.
- Respect the admin's existing agenda text if there is one (keep its points).
- Keep it realistic: 30-60 minutes in total."""


def _when(meeting: Meeting) -> str:
    at = meeting.scheduled_at if meeting.scheduled_at.tzinfo else meeting.scheduled_at.replace(tzinfo=timezone.utc)
    try:
        at = at.astimezone(ZoneInfo(meeting.timezone)) if meeting.timezone else at
    except Exception:  # noqa: BLE001
        pass
    return at.strftime("%A %d %B %Y, %H:%M") + (f" ({meeting.timezone})" if meeting.timezone else " UTC")


def agenda_text(payload: dict) -> str:
    lines = [f"Goal: {payload['goal']}", ""] if payload.get("goal") else []
    for i, item in enumerate(payload.get("items", []), 1):
        who = f", {item['owner_name']}" if item.get("owner_name") else ""
        lines.append(f"{i}. {item['title']} ({item['minutes']} min{who})")
    if payload.get("prep_notes"):
        lines += ["", "Before the meeting:", *[f"- {n}" for n in payload["prep_notes"]]]
    return "\n".join(lines)[:5000]


class PrepAgent:
    name = "prep"

    def gather(self, deps: AgentDeps, target: dict) -> dict | None:
        with deps.session_factory() as db:
            meeting = db.get(Meeting, uuid.UUID(target["meeting_id"]))
            if meeting is None:
                return None
            if not target.get("force"):
                at = meeting.scheduled_at if meeting.scheduled_at.tzinfo else meeting.scheduled_at.replace(tzinfo=timezone.utc)
                now = datetime.now(timezone.utc)
                if meeting.status != "scheduled" or not (now < at <= now + timedelta(hours=36)):
                    return None
                if db.scalar(select(AgentAction.id).where(AgentAction.meeting_id == meeting.id,
                                                          AgentAction.agent == self.name, AgentAction.status != "rejected")):
                    return None
            emails = {p.email.lower() for p in meeting.participants}
            participants = [{"email": p.email, "name": p.user.name if p.user else None} for p in meeting.participants
                            if not (p.user and p.user.status == "disabled")]
            today = datetime.now(timezone.utc).date()
            tasks = []
            for t in db.scalars(select(Task).where(Task.organization_id == meeting.organization_id,
                                                   Task.approved.is_(True), Task.status != "done")):
                owner = ((t.assignee.email if t.assignee else t.assignee_email) or "").lower()
                if owner in emails:
                    late = bool(t.due_date and t.due_date < today)
                    tasks.append({"title": t.title, "owner": (t.assignee.name if t.assignee else None) or owner,
                                  "due": t.due_date.isoformat() if t.due_date else None, "overdue": late,
                                  "status": t.status, "priority": t.priority})
            tasks.sort(key=lambda x: (not x["overdue"], x["due"] or "9999"))
            since = (meeting.scheduled_at if meeting.scheduled_at.tzinfo else meeting.scheduled_at.replace(tzinfo=timezone.utc)) - timedelta(days=60)
            earlier = db.scalars(
                select(Meeting).where(Meeting.organization_id == meeting.organization_id, Meeting.id != meeting.id,
                                      Meeting.status == "completed", Meeting.scheduled_at < meeting.scheduled_at,
                                      Meeting.scheduled_at >= since,
                                      Meeting.participants.any(MeetingParticipant.email.in_(list(emails))))
                .order_by(Meeting.scheduled_at.desc()).limit(3)).all()
            previous = [{"title": m.title, "date": m.scheduled_at.date().isoformat(),
                         "decisions": (m.strategy_shifts or [])[:5], "open_questions": (m.open_questions or [])[:5]}
                        for m in earlier]
            return {"org_id": str(meeting.organization_id), "meeting_id": str(meeting.id), "title": meeting.title,
                    "when": _when(meeting), "agenda": meeting.agenda or "", "participants": participants,
                    "tasks": tasks[:12], "previous": previous,
                    "meeting_url": f"{deps.settings.app_base_url}/meeting.html?id={meeting.id}"}

    def screen_texts(self, context: dict) -> list[str]:
        texts = [context["agenda"]] + [t["title"] for t in context["tasks"]]
        for p in context["previous"]:
            texts += p["decisions"] + p["open_questions"]
        return texts

    def draft(self, deps: AgentDeps, context: dict) -> Proposal:
        people = "\n".join(f"- {p['name'] or p['email'].split('@')[0]} <{p['email']}>" for p in context["participants"])
        tasks = "\n".join(f"- {t['title']} ({t['owner']}; {'OVERDUE, ' if t['overdue'] else ''}due {t['due'] or 'not set'}; "
                          f"{t['status']}{', ' + t['priority'] if t['priority'] in ('urgent', 'high') else ''})"
                          for t in context["tasks"]) or "(none)"
        prev = "\n".join(f"- {p['title']} ({p['date']}): decisions: {'; '.join(p['decisions']) or 'none'}; "
                         f"open questions: {'; '.join(p['open_questions']) or 'none'}" for p in context["previous"]) or "(none)"
        prompt = (f"MEETING: {context['title']} on {context['when']}\nEXISTING AGENDA FROM THE ADMIN: "
                  f"{context['agenda'] or '(none)'}\nPARTICIPANTS:\n{people}\n\nOPEN TASKS OF THE PARTICIPANTS:\n{tasks}"
                  f"\n\nRECENT RELATED MEETINGS:\n{prev}")
        draft, model = deps.structured(AgendaDraft, messages(PROMPT, prompt), "prep-agent")
        participants = [(p["name"], p["email"]) for p in context["participants"]]
        names = {p["email"]: p["name"] for p in context["participants"]}
        items = []
        for item in draft.items[:MAX_ITEMS]:
            title = clean_text(item.title, 200)
            if not title:
                continue
            owner = match_owner(item.owner, participants) if item.owner else None
            items.append({"title": title, "minutes": max(2, min(30, int(item.minutes or 5))),
                          "owner_email": owner, "owner_name": names.get(owner) or (owner.split("@")[0] if owner else None),
                          "why": clean_text(item.why, 200)})
        total = sum(i["minutes"] for i in items)
        if total > MAX_MINUTES:  # keep it realistic: scale every point down
            for i in items:
                i["minutes"] = max(2, round(i["minutes"] * MAX_MINUTES / total))
        payload = {"goal": clean_text(draft.goal, 300), "items": items,
                   "prep_notes": [n for n in (clean_text(x, 200) for x in draft.prep_notes[:4]) if n],
                   "recipients": context["participants"], "meeting_title": context["title"], "when": context["when"],
                   "meeting_url": context["meeting_url"]}
        return Proposal(kind="agenda", title=f"Agenda for “{context['title']}” ({len(items)} points)",
                        summary=payload["goal"], payload=payload, meeting_id=context["meeting_id"], model=model)

    def apply(self, deps: AgentDeps, action: AgentAction, payload: dict, db) -> dict:
        original = action.payload or {}
        allowed = {r["email"].lower(): r for r in original.get("recipients", [])}
        recipients = [allowed[r["email"].lower()] for r in payload.get("recipients", original.get("recipients", []))
                      if r.get("email", "").lower() in allowed]
        items = []
        for item in payload.get("items", original.get("items", []))[:12]:
            title = clean_text(item.get("title"), 200)
            if title:
                items.append({"title": title, "minutes": max(1, min(60, int(item.get("minutes") or 5))),
                              "owner_email": item.get("owner_email"), "owner_name": item.get("owner_name"),
                              "why": clean_text(item.get("why"), 200)})
        final = {"goal": clean_text(payload.get("goal", original.get("goal")), 300), "items": items,
                 "prep_notes": [n for n in (clean_text(x, 200) for x in payload.get("prep_notes", original.get("prep_notes", []))[:6]) if n]}
        meeting = db.get(Meeting, action.meeting_id)
        if meeting is None:
            raise ValueError("The meeting no longer exists")
        meeting.agenda = agenda_text(final)
        db.flush()
        sent = sum(1 for r in recipients if notifications.send_meeting_agenda(
            deps.settings, r["email"], subject=f"Agenda: {original['meeting_title']}"[:120], name=r.get("name"),
            meeting_title=original["meeting_title"], when=original["when"], goal=final["goal"], items=items,
            prep_notes=final["prep_notes"], meeting_url=original["meeting_url"]))
        return {"sent": sent, "agenda_saved": True, "items": len(items)}
