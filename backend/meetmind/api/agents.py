"""Agents: the Approvals inbox, agent settings, running an agent for a meeting, the supervisor chat and
team memory."""
import logging
import uuid

from fastapi import APIRouter, Request, Response
from sqlalchemy import func, select

from ..agents import AGENTS, decide, default_agent_deps, get_agent, org_agent_settings, run_agent
from ..agents import memory
from ..ai.llm import AIUnavailableError
from ..deps import AdminUser, CurrentUser, DbSession, SettingsDep, get_rag
from ..errors import APIError
from ..models import AgentAction, AgentRun, Organization, User
from ..ratelimit import rate_limit
from ..schemas import ActionDecisionIn, AgentRunIn, AgentSettingPatch, ChatIn
from .common import get_meeting_for

router = APIRouter()
log = logging.getLogger(__name__)


def agent_deps(request: Request):
    """The real agents (tests put fakes on app.state.agent_deps)."""
    deps = getattr(request.app.state, "agent_deps", None)
    return deps or default_agent_deps(request.app.state.settings, request.app.state.session_factory)


def action_out(a: AgentAction) -> dict:
    return {
        "id": str(a.id), "agent": a.agent, "agent_label": AGENTS.get(a.agent, {}).get("label", a.agent),
        "kind": a.kind, "status": a.status, "title": a.title, "summary": a.summary, "payload": a.payload,
        "warnings": a.warnings or [], "auto": a.auto,
        "meeting_id": str(a.meeting_id) if a.meeting_id else None,
        "meeting_title": a.meeting.title if a.meeting else None,
        "task_id": str(a.task_id) if a.task_id else None, "ai_model": a.ai_model,
        "decided_by": (a.decided_by.name or a.decided_by.email) if a.decided_by else None,
        "decided_at": a.decided_at.isoformat() if a.decided_at else None,
        "result": a.result, "error": a.error, "created_at": a.created_at.isoformat() if a.created_at else None,
    }


def _get_action(db, admin, action_id) -> AgentAction:
    a = db.get(AgentAction, action_id)
    if a is None or a.organization_id != admin.organization_id:
        raise APIError(404, "not_found", "Agent action not found")
    return a


# ---------- settings ----------

@router.get("/agents/settings")
def get_settings(admin: AdminUser, db: DbSession):
    return {"items": list(org_agent_settings(db.get(Organization, admin.organization_id)).values())}


@router.patch("/agents/settings/{name}")
def update_settings(name: str, data: AgentSettingPatch, admin: AdminUser, db: DbSession):
    if name not in AGENTS:
        raise APIError(404, "not_found", "Unknown agent")
    org = db.get(Organization, admin.organization_id)
    saved = dict(org.agent_settings or {})
    current = dict(saved.get(name) or {})
    if data.enabled is not None:
        current["enabled"] = data.enabled
    if data.auto is not None:
        if data.auto and not AGENTS[name]["can_auto"]:
            raise APIError(422, "validation_error", "This agent always waits for an admin")
        current["auto"] = data.auto
    saved[name] = current
    org.agent_settings = saved  # new dict: SQLAlchemy sees the change
    db.commit()
    return {"setting": org_agent_settings(org)[name]}


# ---------- approvals inbox ----------

@router.get("/agents/actions")
def list_actions(admin: AdminUser, db: DbSession, status: str = "pending", limit: int = 50):
    q = select(AgentAction).where(AgentAction.organization_id == admin.organization_id)
    q = q.where(AgentAction.status == "pending") if status == "pending" else q.where(AgentAction.status != "pending")
    items = db.scalars(q.order_by(AgentAction.created_at.desc()).limit(max(1, min(limit, 200)))).all()
    pending = db.scalar(select(func.count()).select_from(AgentAction).where(
        AgentAction.organization_id == admin.organization_id, AgentAction.status == "pending")) or 0
    return {"items": [action_out(a) for a in items], "pending": pending}


@router.post("/agents/actions/{action_id}/approve")
def approve(action_id: uuid.UUID, data: ActionDecisionIn, request: Request, admin: AdminUser, db: DbSession):
    action = _get_action(db, admin, action_id)
    if action.status != "pending":
        raise APIError(409, "not_pending", "This was already approved or rejected")
    decide(get_agent(action.agent), agent_deps(request), action, True, str(admin.id), data.payload)
    db.expire_all()
    return {"action": action_out(_get_action(db, admin, action_id))}


@router.post("/agents/actions/{action_id}/reject")
def reject(action_id: uuid.UUID, request: Request, admin: AdminUser, db: DbSession):
    action = _get_action(db, admin, action_id)
    if action.status != "pending":
        raise APIError(409, "not_pending", "This was already approved or rejected")
    decide(get_agent(action.agent), agent_deps(request), action, False, str(admin.id))
    db.expire_all()
    return {"action": action_out(_get_action(db, admin, action_id))}


@router.post("/agents/run/{name}", status_code=201, dependencies=[rate_limit("20/minute", "agents")])
def run(name: str, data: AgentRunIn, request: Request, admin: AdminUser, db: DbSession):
    """Ask the follow-up agent for a recap, or the prep agent for an agenda, right now (waits for approval)."""
    if name not in ("followup", "prep"):
        raise APIError(404, "not_found", "This agent can't be started by hand")
    meeting = get_meeting_for(db, admin, data.meeting_id)
    if name == "followup" and not meeting.summary:
        raise APIError(409, "not_ready", "The meeting needs AI results before a recap can be written")
    try:
        action_id = run_agent(get_agent(name), agent_deps(request), {"meeting_id": str(meeting.id), "force": True},
                              requested_by=str(admin.id), require_approval=True)
    except AIUnavailableError as exc:
        raise APIError(503, "ai_unavailable", str(exc))
    if not action_id:
        raise APIError(409, "nothing_to_do", "There's nothing for this agent to prepare for this meeting")
    return {"action": action_out(_get_action(db, admin, uuid.UUID(action_id)))}


# ---------- supervisor chat ----------

@router.post("/assistant/chat", dependencies=[rate_limit("30/minute", "ask")])
def chat(data: ChatIn, request: Request, user: CurrentUser, db: DbSession):
    from ..agents.supervisor import chat as supervise
    from .assistant import run_out

    try:
        reply = supervise(agent_deps(request), get_rag(request), str(user.id), data.message,
                          [t.model_dump() for t in data.history])
    except AIUnavailableError as exc:
        raise APIError(503, "ai_unavailable", str(exc))
    actions = [action_out(db.get(AgentAction, uuid.UUID(i))) for i in reply.pop("actions", []) if i]
    run_id = reply.pop("run_id", None)
    reply["actions"] = actions
    reply["run"] = run_out(db.get(AgentRun, uuid.UUID(run_id))) if run_id else None
    return reply


# ---------- team memory ----------

@router.get("/agents/memory")
def get_memory(admin: AdminUser, settings: SettingsDep):
    with memory.open_store(settings.database_url) as store:
        return {"people": memory.profiles(store, admin.organization_id)}


@router.delete("/agents/memory/{email}", status_code=204)
def forget_person(email: str, admin: AdminUser, settings: SettingsDep):
    with memory.open_store(settings.database_url) as store:
        memory.forget(store, admin.organization_id, email)
    return Response(status_code=204)


@router.get("/meetings/{meeting_id}/owner-suggestions")
def owner_suggestions(meeting_id: uuid.UUID, admin: AdminUser, db: DbSession, settings: SettingsDep):
    """For tasks without an owner: who usually handles this kind of work (from team memory)."""
    meeting = get_meeting_for(db, admin, meeting_id)
    people = {u.email: u.name for u in db.scalars(select(User).where(
        User.organization_id == admin.organization_id, User.status == "active"))}
    out = {}
    with memory.open_store(settings.database_url) as store:
        for t in meeting.tasks:
            if not (t.assignee or t.assignee_email):
                hit = memory.suggest_owner(store, admin.organization_id, t.title, people)
                if hit:
                    out[str(t.id)] = hit
    return {"suggestions": out}
