"""Agent maintenance commands.

    python -m meetmind.agents setup-memory   create/upgrade the team-memory store tables (run by the migrate service)
    python -m meetmind.agents learn-memory   fill team memory from every task already approved; run it once on
                                             an empty memory (running it again would count the same tasks twice)
"""
import logging
import sys

from ..config import Settings
from . import memory


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = Settings()
    if argv == ["setup-memory"]:
        memory.setup_store(settings.database_url)
        return 0
    if argv == ["learn-memory"]:
        from sqlalchemy import select

        from ..db import make_engine, make_session_factory
        from ..models import Task

        with make_session_factory(make_engine(settings.database_url))() as db:
            tasks = db.scalars(select(Task).where(Task.approved.is_(True))).all()
            memory.remember_tasks(settings, tasks)
            print(f"Learned from {len(tasks)} approved task(s)")
        return 0
    print(__doc__)
    return 1


sys.exit(main(sys.argv[1:]))
