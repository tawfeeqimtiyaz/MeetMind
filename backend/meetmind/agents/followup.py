"""Follow-up agent: after a meeting's tasks are approved, a recap email for every participant with the
decisions and that person's own tasks. The AI writes the words; the task lists and recipients come from code."""
import uuid

from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import notifications
from ..ai.pipeline import meeting_local_date
from ..models import AgentAction, Meeting
from .base import AGENT_RULES, AgentDeps, Proposal, clean_body, clean_text, messages


class RecapDraft(BaseModel):
    subject: str = Field(description="Email subject, max 90 characters, e.g. 'Recap: Product launch sync'")
    intro: str = Field(description="2-3 sentences: what the meeting was about and the main outcome")
    highlights: list[str] = Field(description="The decisions, one short sentence each (max 5); empty if none")
    closing: str = Field(description="One friendly closing sentence, e.g. inviting questions about the tasks")


PROMPT = f"""You write the recap email sent to everyone who attended a meeting.
{AGENT_RULES}
- Each person's task list is added automatically below your text: do NOT list tasks or owners yourself.
- Highlights are the final decisions (not discussions), in plain words."""


def _task_item(t) -> dict:
    return {"title": t.title, "due": t.due_date.strftime("%a %d %b") if t.due_date else None, "priority": t.priority}


class FollowupAgent:
    name = "followup"

    def gather(self, deps: AgentDeps, target: dict) -> dict | None:
        with deps.session_factory() as db:
            meeting = db.get(Meeting, uuid.UUID(target["meeting_id"]))
            if meeting is None or not meeting.summary:
                return None
            if not target.get("force"):
                if meeting.status != "completed":
                    return None
                exists = db.scalar(select(AgentAction.id).where(
                    AgentAction.meeting_id == meeting.id, AgentAction.agent == self.name,
                    AgentAction.status != "rejected"))
                if exists:
                    return None  # one recap per meeting
            tasks = [t for t in meeting.tasks if t.approved]
            recipients = []
            for p in meeting.participants:
                if p.user is not None and p.user.status == "disabled":
                    continue
                mine = [_task_item(t) for t in tasks
                        if ((t.assignee.email if t.assignee else t.assignee_email) or "").lower() == p.email.lower()]
                recipients.append({"email": p.email, "name": p.user.name if p.user else None, "tasks": mine})
            if not recipients:
                return None
            return {
                "org_id": str(meeting.organization_id), "meeting_id": str(meeting.id), "title": meeting.title,
                "date": meeting_local_date(meeting).strftime("%A %d %B %Y"), "summary": meeting.summary,
                "decisions": meeting.strategy_shifts or [], "open_questions": meeting.open_questions or [],
                "follow_ups": [f"{f.get('question')} -> {f.get('answer') or 'not answered'}" for f in (meeting.follow_ups or [])],
                "notes": [n.text for n in meeting.notes], "task_titles": [t.title for t in tasks],
                "recipients": recipients,
                "meeting_url": f"{deps.settings.app_base_url}/meeting.html?id={meeting.id}",
            }

    def screen_texts(self, context: dict) -> list[str]:
        return [context["summary"], *context["decisions"], *context["follow_ups"], *context["notes"],
                *context["task_titles"]]

    def draft(self, deps: AgentDeps, context: dict) -> Proposal:
        user = (f"MEETING: {context['title']} ({context['date']})\n"
                f"SUMMARY:\n{context['summary']}\n\n"
                "DECISIONS:\n" + ("\n".join(f"- {d}" for d in context["decisions"]) or "(none)") + "\n\n"
                "QUESTIONS & ANSWERS:\n" + ("\n".join(f"- {q}" for q in context["follow_ups"]) or "(none)") + "\n\n"
                "OPEN QUESTIONS:\n" + ("\n".join(f"- {q}" for q in context["open_questions"]) or "(none)"))
        draft, model = deps.structured(RecapDraft, messages(PROMPT, user), "followup-agent")
        payload = {
            "subject": clean_text(draft.subject, 120) or f"Recap: {context['title']}",
            "intro": clean_body(draft.intro, 800),
            "highlights": [h for h in (clean_text(x, 300) for x in draft.highlights[:5]) if h],
            "closing": clean_body(draft.closing, 300),
            "meeting_title": context["title"], "meeting_date": context["date"],
            "meeting_url": context["meeting_url"], "recipients": context["recipients"],
        }
        n = len(context["recipients"])
        return Proposal(kind="recap_email", title=f"Recap email for “{context['title']}” to {n} participant{'s' if n != 1 else ''}",
                        summary=payload["intro"], payload=payload, meeting_id=context["meeting_id"], model=model)

    def apply(self, deps: AgentDeps, action: AgentAction, payload: dict, db) -> dict:
        original = action.payload or {}
        allowed = {r["email"].lower(): r for r in original.get("recipients", [])}
        # an admin may edit the words and remove recipients, never add new ones or change their tasks
        chosen = [allowed[r["email"].lower()] for r in payload.get("recipients", original.get("recipients", []))
                  if r.get("email", "").lower() in allowed]
        sent = 0
        for r in chosen:
            if notifications.send_meeting_recap(
                    deps.settings, r["email"], subject=clean_text(payload.get("subject"), 120) or original["subject"],
                    name=r.get("name"), meeting_title=original["meeting_title"], meeting_date=original["meeting_date"],
                    intro=clean_body(payload.get("intro"), 800), closing=clean_body(payload.get("closing"), 300),
                    highlights=[h for h in (clean_text(x, 300) for x in payload.get("highlights", [])[:8]) if h],
                    tasks=r.get("tasks", []), meeting_url=original["meeting_url"]):
                sent += 1
        return {"sent": sent, "recipients": [r["email"] for r in chosen]}
