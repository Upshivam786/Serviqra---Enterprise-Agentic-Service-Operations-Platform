"""Which agent may use which tool (FR-027, Phase 6 design, section 3).

The agents are the steps of our workflows. A model never gets a tool: code calls the
one that belongs to the step. This table is a second check, on top of what the person
may do. A tool that is not named here does not exist for that agent.
"""

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType


class Agent(StrEnum):
    SUPERVISOR = "supervisor"  # code that chooses the next step
    CLASSIFICATION = "classification"
    INVESTIGATION = "investigation"
    KNOWLEDGE = "knowledge"
    ACTION = "action"
    APPROVAL = "approval"
    RESPONSE = "response"


TOOLS_OF: Mapping[Agent, frozenset[str]] = MappingProxyType(
    {
        Agent.SUPERVISOR: frozenset(),
        Agent.CLASSIFICATION: frozenset(),
        Agent.INVESTIGATION: frozenset(
            {"get_case_details", "get_order_status", "get_customer_profile"}
        ),
        Agent.KNOWLEDGE: frozenset({"search_company_policy"}),
        # The only change the AI may make. It asks a manager, and refunds nothing (D98).
        Agent.ACTION: frozenset({"create_refund_request"}),
        Agent.APPROVAL: frozenset(),
        Agent.RESPONSE: frozenset(),
    }
)
