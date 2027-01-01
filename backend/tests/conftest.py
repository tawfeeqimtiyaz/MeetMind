"""Test fixtures: the FastAPI app on in-memory SQLite, plus helpers to create orgs and users."""
import pytest
from fastapi.testclient import TestClient

from meetmind import create_app, notifications, task_queue
from meetmind.config import Settings
from meetmind.ai.rag import MemoryStore, RAGService
from meetmind.db import Base

PASSWORD = "correct-horse-battery"


class FakeEmbedder:
    """Deterministic bag-of-words vectors: texts sharing words get similar vectors (no AI service needed)."""

    DIM = 256

    def _vec(self, text):
        import hashlib
        import re

        v = [0.0] * self.DIM
        for w in re.findall(r"[a-z0-9]+", text.lower()):
            if len(w) > 2:
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.DIM] += 1.0
        return v

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        app_env="test",
        secret_key="test-secret-key-that-is-long-enough-for-hs256",
        database_url="sqlite+pysqlite:///:memory:",
        upload_dir=str(tmp_path / "uploads"),
        ratelimit_enabled=False,
    )


class FakeAgentAI:
    """Stands in for the agents' AI: returns a canned answer per output schema (tests can override)."""

    def __init__(self):
        self.answers = {}   # schema name -> object or callable(messages) -> object
        self.calls = []     # (schema name, user prompt)

    def __call__(self, schema, messages, purpose):
        from meetmind.agents.escalation import EscalationDraft
        from meetmind.agents.followup import RecapDraft
        from meetmind.agents.nudge import NudgeDraft
        from meetmind.agents.prep import AgendaDraft, AgendaItem
        from meetmind.agents.supervisor import Route

        prompt = messages[-1].content
        self.calls.append((schema.__name__, prompt))
        defaults = {
            "RecapDraft": RecapDraft(subject="Recap: launch plan", intro="We agreed the launch plan.",
                                     highlights=["Launch on January 12 without calendar sync"],
                                     closing="Reply if anything is unclear."),
            "NudgeDraft": NudgeDraft(subject="A quick reminder", message="Your task needs attention. Tell me if you're blocked."),
            "EscalationDraft": EscalationDraft(option="check_in", new_owner=None, new_deadline=None,
                                               reason="The owner has few other tasks.", message="How is it going?"),
            "AgendaDraft": AgendaDraft(goal="Unblock the launch.", items=[
                AgendaItem(title="Overdue tasks", minutes=10, owner="Maya", why="Some tasks are late"),
                AgendaItem(title="Open questions", minutes=15, owner=None, why="Still unanswered")],
                prep_notes=["Check your open tasks"]),
            "Route": Route(intent="question", person=None, meeting=None, about=None, note=None, instruction=None),
        }
        answer = self.answers.get(schema.__name__, defaults.get(schema.__name__))
        return (answer(prompt) if callable(answer) else answer), "fake:agent-model"


class FakeGuard:
    def __init__(self):
        self.flag = []   # words that make the check flag a text
        self.seen = []

    def __call__(self, texts):
        from meetmind.ai.guard import GuardResult

        self.seen += list(texts)
        hits = [t for t in texts if any(w in (t or "") for w in self.flag)]
        return GuardResult(checked=True, flagged=[h[:80] for h in hits])


@pytest.fixture
def app(settings):
    from meetmind.agents.base import AgentDeps

    app = create_app(settings)
    app.state.rag = RAGService(settings, MemoryStore(), FakeEmbedder())  # in-memory search index
    app.state.agent_ai, app.state.agent_guard = FakeAgentAI(), FakeGuard()
    app.state.agent_deps = AgentDeps(app.state.session_factory, settings, app.state.agent_ai, app.state.agent_guard)
    Base.metadata.create_all(app.state.engine)
    yield app
    Base.metadata.drop_all(app.state.engine)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def db_session(app):
    """A direct DB session, for arranging data the API can't create (e.g. AI-made tasks)."""
    with app.state.session_factory() as s:
        yield s


@pytest.fixture(autouse=True)
def outbox(monkeypatch):
    """Every email the app would send, instead of queueing it on Redis."""
    sent = []
    monkeypatch.setattr(notifications, "deliver",
                        lambda settings, to, subject, html, text: sent.append(
                            {"to": to, "subject": subject, "html": html, "text": text}))
    return sent


@pytest.fixture
def invites(monkeypatch):
    """Capture invite tokens instead of logging/emailing them."""
    sent = {}
    monkeypatch.setattr(notifications, "send_invite",
                        lambda user, token, inviter, settings: sent.__setitem__(user.email, token))
    return sent


@pytest.fixture
def enqueued(monkeypatch):
    """Capture background jobs instead of sending them to Redis."""
    jobs = []
    monkeypatch.setattr(task_queue, "enqueue", lambda settings, func, *args, **kw: jobs.append((func, args)))
    return jobs


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def signup(client, email="admin@acme.com", org="Acme"):
    res = client.post("/api/auth/signup", json={
        "organization_name": org, "name": "Ada Admin", "email": email, "password": PASSWORD,
    })
    assert res.status_code == 201, res.json()
    return res.json()["token"]


def add_member(client, admin_token, invites, email="maya@acme.com", role="member"):
    res = client.post("/api/users/invite", json={"email": email, "name": "Maya", "role": role},
                      headers=auth(admin_token))
    assert res.status_code == 201, res.json()
    res = client.post("/api/auth/accept-invite", json={"token": invites[email], "password": PASSWORD})
    assert res.status_code == 200, res.json()
    return res.json()["token"]


def create_meeting(client, admin_token, participants=("maya@acme.com",), title="Product Launch Sync"):
    res = client.post("/api/meetings", json={
        "title": title,
        "agenda": "Finalize roadmap",
        "scheduled_at": "2026-12-01T10:00:00Z",
        "participants": list(participants),
    }, headers=auth(admin_token))
    assert res.status_code == 201, res.json()
    return res.json()["meeting"]
