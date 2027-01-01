"""MeetMind agents: LangGraph workflows that notice what needs doing, prepare it, and act after an admin
approves (or on their own, where an admin allowed it). See base.py for the shared graph."""
from .base import AGENTS, AgentDeps, decide, default_agent_deps, org_agent_settings, run_agent
from .escalation import EscalationAgent
from .followup import FollowupAgent
from .nudge import NudgeAgent
from .prep import PrepAgent

REGISTRY = {"followup": FollowupAgent(), "nudge": NudgeAgent(), "escalation": EscalationAgent(), "prep": PrepAgent()}


def get_agent(name: str):
    return REGISTRY[name]


__all__ = ["AGENTS", "REGISTRY", "AgentDeps", "decide", "default_agent_deps", "get_agent", "org_agent_settings",
           "run_agent"]
