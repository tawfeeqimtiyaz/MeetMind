"""Team memory: what each person usually handles ("Maya: documentation, api, payments"), learned from the
tasks admins approved. Used to suggest owners for unassigned tasks, by the task assistant and by the
escalation agent when a task needs a new owner.

Stored in LangGraph's long-term memory Store (Postgres in Docker, in-memory for tests), namespaced per
organization: ("meetmind", <org id>, "people") -> key = email -> {"name", "topics": {topic: count}, "tasks"}.
Topics come from task titles with plain code (no AI), so memory is cheap, predictable and easy to inspect.
"""
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

log = logging.getLogger(__name__)

_memory_store = None

# words that say what to do, not what it is about
STOP = set("""
a an the to for of and or on in at by with from into about after before over under up down out off this that these
those our your their my his her its we you they it be is are was were will shall can could should would please also
new next last first final all any each every some more less quick small big draft finish finished fix fixed write
written prepare prepared send sent book booked check checked create created make made review reviewed set share
shared update updated add added get got do done start started plan planned own owner owns call meet meeting
meetings team asap urgent today tomorrow week weeks month friday monday tuesday wednesday thursday saturday sunday
end via per sure task tasks item items work thing things ensure follow following help need needs
""".split())


@contextmanager
def open_store(database_url: str) -> Iterator:
    """LangGraph Store: shared Postgres tables in Docker, an in-process store for tests (SQLite).

    The Postgres tables are created once by `setup_store` in the `migrate` step, NOT here: the store's setup
    builds an index with CREATE INDEX CONCURRENTLY, which waits for every other open transaction to finish,
    so running it inside an API request (whose own transaction is open) would wait forever."""
    global _memory_store
    if not database_url.startswith("postgresql"):
        if _memory_store is None:
            from langgraph.store.memory import InMemoryStore

            _memory_store = InMemoryStore()
        yield _memory_store
        return

    from langgraph.store.postgres import PostgresStore

    with PostgresStore.from_conn_string(_conn_string(database_url)) as store:
        yield store


def _conn_string(database_url: str) -> str:
    return re.sub(r"^postgresql\+\w+://", "postgresql://", database_url)  # SQLAlchemy URL -> libpq URL


def setup_store(database_url: str) -> None:
    """Create/upgrade the memory store's tables (safe to repeat). Run while nothing else is connected:
    `python -m meetmind.agents setup-memory` (the migrate service does this after the Alembic migrations)."""
    if not database_url.startswith("postgresql"):
        return
    from langgraph.store.postgres import PostgresStore

    with PostgresStore.from_conn_string(_conn_string(database_url)) as store:
        store.setup()
    log.info("Team memory store is ready")


def _ns(org_id) -> tuple[str, ...]:
    return ("meetmind", str(org_id), "people")


def topics_of(title: str) -> list[str]:
    """'Finish the API documentation by Friday' -> ['api', 'documentation']"""
    out = []
    for word in re.findall(r"[a-z0-9][a-z0-9+#-]*", (title or "").lower()):
        if word in STOP or len(word) < 3 or word.isdigit():
            continue
        if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]  # 'notes' -> 'note'
        if word not in out:
            out.append(word)
    return out[:5]


def learn(store, org_id, email: str, name: str | None, titles: list[str]) -> None:
    item = store.get(_ns(org_id), email)
    value = dict(item.value) if item else {"name": name, "topics": {}, "tasks": 0}
    topics = dict(value.get("topics") or {})
    for title in titles:
        for t in topics_of(title):
            topics[t] = topics.get(t, 0) + 1
        value["tasks"] = int(value.get("tasks") or 0) + 1
    value.update(name=name or value.get("name"), topics=topics, updated=datetime.now(timezone.utc).isoformat())
    store.put(_ns(org_id), email, value)


def remember_tasks(settings, tasks) -> None:
    """Learn from approved tasks with an owner. Best-effort: memory must never break the real work."""
    by_owner: dict[tuple, list[str]] = {}
    for t in tasks:
        email = (t.assignee.email if t.assignee else t.assignee_email) or ""
        if not email or not t.approved:
            continue
        name = t.assignee.name if t.assignee else None
        by_owner.setdefault((str(t.organization_id), email, name), []).append(t.title)
    if not by_owner:
        return
    try:
        with open_store(settings.database_url) as store:
            for (org_id, email, name), titles in by_owner.items():
                learn(store, org_id, email, name, titles)
    except Exception:  # noqa: BLE001
        log.warning("Could not update team memory", exc_info=True)


def profiles(store, org_id) -> list[dict]:
    people = []
    for item in store.search(_ns(org_id), limit=500):
        v = item.value or {}
        top = sorted((v.get("topics") or {}).items(), key=lambda kv: (-kv[1], kv[0]))
        people.append({"email": item.key, "name": v.get("name"), "tasks": v.get("tasks", 0),
                       "topics": [{"topic": k, "count": c} for k, c in top[:8]]})
    return sorted(people, key=lambda p: (-p["tasks"], p["email"]))


def hints(store, org_id) -> dict[str, list[str]]:
    """email -> the person's top topics (for prompts: 'Maya usually handles: api, documentation')."""
    return {p["email"]: [t["topic"] for t in p["topics"] if t["count"] >= 2][:4] for p in profiles(store, org_id)}


def suggest_owner(store, org_id, title: str, candidates: dict[str, str | None]) -> dict | None:
    """Best person among `candidates` (email -> name) for a task, if memory has real evidence (2+ past tasks
    on the same topic). Returns {"email", "name", "topics": [...shared topics]} or None."""
    wanted = set(topics_of(title))
    if not wanted:
        return None
    best = None
    for p in profiles(store, org_id):
        if p["email"] not in candidates:
            continue
        shared = [t for t in p["topics"] if t["topic"] in wanted]
        score = sum(t["count"] for t in shared)
        if score >= 2 and (best is None or score > best[0]):
            best = (score, {"email": p["email"], "name": candidates[p["email"]] or p["name"],
                            "topics": [t["topic"] for t in shared]})
    return best[1] if best else None


def forget(store, org_id, email: str) -> None:
    store.delete(_ns(org_id), email)
