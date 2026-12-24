"""The fixed set of tools, what they may import, and what their schemas accept."""

import ast
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models import CaseStatus
from app.services import case_policy, errors
from app.services.case_policy import Actor, Operation
from app.tools import registry, runner, schemas
from app.tools.registry import REGISTRY, Kind
from tests.conftest import make_settings

TOOLS_DIR = Path(registry.__file__).parent
IDENTITY = {"user_id", "user", "role", "roles", "team", "amount", "currency", "customer_id"}


def test_the_tools_are_exactly_the_approved_ones():
    assert {name: (tool.kind, tool.needs_approval) for name, tool in REGISTRY.items()} == {
        "get_case_details": (Kind.READ, False),
        "get_order_status": (Kind.READ, False),
        "get_customer_profile": (Kind.READ, False),
        "search_company_policy": (Kind.READ, False),  # D46
        "update_case_status": (Kind.WRITE, False),
        "assign_case": (Kind.WRITE, False),
        "escalate_case": (Kind.WRITE, False),
        "add_case_note": (Kind.WRITE, False),
        "create_refund_request": (Kind.WRITE, True),
    }
    with pytest.raises(TypeError):
        REGISTRY["another"] = REGISTRY["get_case_details"]


def test_no_tool_can_approve_reject_cancel_or_run_a_refund():
    """The tool layer cannot reach that code: of approvals it uses only propose_refund."""
    used, imported = set(), set()
    for path in TOOLS_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "approvals":
                    used.add(node.attr)
            elif isinstance(node, ast.ImportFrom):
                imported |= {f"{node.module}.{alias.name}" for alias in node.names}
            elif isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            if isinstance(node, ast.Name) and path.name == "registry.py":
                assert node.id not in {"getattr", "eval", "exec", "__import__"}, path
    assert used == {"propose_refund"}
    assert {name for name in imported if name.startswith("app.services.approvals")} == {
        "app.services.approvals",
        "app.services.approvals.ApprovalView",
    }
    for name in imported:
        assert not name.startswith(
            ("app.services.refunds", "app.services.payment_provider", "app.repositories")
        )
        # Nor may a tool query the database.
        assert not name.startswith("sqlalchemy") or name in {
            "sqlalchemy.orm.Session",
            "sqlalchemy.exc.DBAPIError",
            "sqlalchemy.exc.TimeoutError",
        }


@pytest.mark.parametrize("tool", REGISTRY.values(), ids=REGISTRY)
def test_inputs_never_name_a_person_who_acts_or_an_amount(tool):
    assert not IDENTITY & set(tool.input.model_fields)
    assert tool.input.model_json_schema()["additionalProperties"] is False


@pytest.mark.parametrize("name", IDENTITY)
def test_unknown_fields_are_refused_by_every_schema(name):
    for tool in REGISTRY.values():
        with pytest.raises(ValidationError) as refusal:
            tool.input.model_validate_json(f'{{"{name}": "x"}}')
        assert "extra_forbidden" in {error["type"] for error in refusal.value.errors()}


def test_saved_outputs_have_no_field_for_free_text():
    """Of all output fields, only the currency is an arbitrary string."""
    for tool in REGISTRY.values():
        if tool.kind is Kind.WRITE:
            properties = tool.output.model_fields
            assert [n for n, field in properties.items() if field.annotation is str] == (
                ["currency"] if tool.needs_approval else []
            )


def test_retry_advice_for_every_domain_error():
    advice = {
        name: runner._error_for(error(), "tool", uuid4()).retry.value
        for name, error in vars(errors).items()
        if isinstance(error, type) and issubclass(error, errors.DomainError)
    }
    assert {name: value for name, value in advice.items() if value != "no"} == {
        "ConcurrentUpdateError": "same_request",
        "SearchLimitError": "same_request",
        "SearchUnavailableError": "same_request",
        "StaleCaseError": "read_again",
    }


def test_the_hash_key_is_derived_and_never_shown():
    first, second = make_settings(), make_settings()
    assert first.tool_call_key == first.tool_call_key != second.tool_call_key
    assert len(first.tool_call_key) == 32
    assert first.tool_call_key != first.jwt_secret_key.get_secret_value().encode()
    shown = repr(first) + str(first.model_dump())
    assert "tool_call_key" not in shown and first.tool_call_key.hex() not in shown


@pytest.mark.parametrize("value", [0, -1, 121, "soon"])
def test_invalid_time_limits_are_refused(value):
    with pytest.raises(ValidationError):
        make_settings(tool_timeout_seconds=value)
    assert make_settings().tool_timeout_seconds == 15


def test_status_and_escalation_operations_have_actors():
    for operation in (Operation.CHANGE_STATUS, Operation.ESCALATE):
        assert case_policy.OPERATION_ACTORS[operation] - {Actor.SYSTEM} == {
            Actor.ASSIGNEE,
            Actor.MANAGER,
        }
    assert schemas.UpdateCaseStatusInput.model_fields["status"].annotation is CaseStatus
