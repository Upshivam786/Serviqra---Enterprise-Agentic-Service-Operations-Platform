from datetime import UTC, datetime
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.models import (
    ApprovalRequest,
    ApprovalStatus,
    Customer,
    Order,
    OrderStatus,
    Role,
    RoleName,
    User,
)
from app.services.seed import seed


def rejects(session, constraint, *objects):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.add_all(objects)
        session.flush()
    assert error.value.orig.diag.constraint_name == constraint


def make_order(customer_id, **overrides):
    values = {
        "order_number": "TEST-99",
        "customer_id": customer_id,
        "status": OrderStatus.PROCESSING,
        "category": "Books",
        "amount": 5,
        "currency": "INR",
    }
    return Order(**(values | overrides))


def test_connection_uses_utc(session):
    assert session.scalar(text("SHOW timezone")).upper() == "UTC"


def test_migrations_match_models_and_are_reversible(engine, alembic_config):
    command.check(alembic_config)
    command.downgrade(alembic_config, "base")
    with engine.connect() as connection:
        tables = connection.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).all()
    command.upgrade(alembic_config, "head")
    assert tables == ["alembic_version"]


def test_migration_creates_every_role(session):
    assert set(session.scalars(select(Role.name))) == set(RoleName)


def test_user_constraints(session, make_user, password_hash):
    make_user(email="taken@example.com")

    def user(email="new@example.com", password_hash=password_hash):
        return User(email=email, full_name="X", password_hash=password_hash)

    rejects(session, "uq_users_email", user(email="taken@example.com"))
    rejects(session, "ck_users_email_lowercase", user(email="Taken@example.com"))
    rejects(session, "ck_users_password_hash_argon2id", user(password_hash="plaintext"))


def test_customer_constraints(session, shop):
    rejects(session, "uq_customers_email", Customer(name="X", email="c1@example.com"))
    rejects(
        session,
        "uq_customers_user_id",
        Customer(name="X", email="x@example.com", user_id=shop.a.user.id),
    )


def test_order_constraints(session, shop):
    customer_id = shop.a.customer.id
    rejects(session, "fk_orders_customer_id_customers", make_order(uuid4()))
    rejects(session, "uq_orders_order_number", make_order(customer_id, order_number="TEST-1"))
    rejects(session, "ck_orders_amount_non_negative", make_order(customer_id, amount=-1))
    rejects(
        session,
        "ck_orders_delivered_at_matches_status",
        make_order(customer_id, status=OrderStatus.DELIVERED),
    )


@pytest.mark.parametrize("currency", ["inr", "IN", "", "I1R", "₹"])
def test_malformed_currency_is_rejected(session, shop, currency):
    order = make_order(shop.a.customer.id, currency=currency)
    rejects(session, "ck_orders_currency_format", order)


def test_currency_is_required_and_has_no_default(session, shop):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.add(make_order(shop.a.customer.id, currency=None))
        session.flush()
    assert error.value.orig.diag.column_name == "currency"
    default = session.scalar(
        text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'orders' AND column_name = 'currency'"
        )
    )
    assert default is None


def test_unknown_order_status_is_rejected_by_the_database(session, shop):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.execute(text("UPDATE orders SET status = 'teleported'"))
    assert error.value.orig.diag.constraint_name == "ck_orders_status"


def test_customer_order_relationship(session, shop):
    assert shop.a.customer.orders == [shop.a.order]
    assert shop.a.order.customer is shop.a.customer
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.execute(text("DELETE FROM customers WHERE id = :id"), {"id": shop.a.customer.id})
    assert error.value.orig.diag.constraint_name == "fk_orders_customer_id_customers"


def test_approval_decision_constraints(session, make_user):
    agent = make_user(email="agent@example.com")
    manager = make_user(email="manager@example.com")

    def approval(**overrides):
        return ApprovalRequest(
            action_type="refund", action_payload={}, requested_by_user_id=agent.id, **overrides
        )

    approved = {"status": ApprovalStatus.APPROVED, "decided_at": datetime.now(UTC)}
    rejects(session, "ck_approval_requests_decision_complete", approval(**approved))
    rejects(
        session,
        "ck_approval_requests_no_self_approval",
        approval(**approved, decided_by_user_id=agent.id),
    )
    valid = approval(**approved, decided_by_user_id=manager.id)
    pending = approval()
    session.add_all([valid, pending])
    session.flush()
    assert pending.status is ApprovalStatus.PENDING


def test_seed_links_every_order_and_is_repeatable(session):
    assert seed(session) == (10, 10)
    assert seed(session) == (0, 0)
    unlinked = session.scalar(
        select(func.count()).select_from(Order).outerjoin(Customer).where(Customer.id.is_(None))
    )
    assert unlinked == 0
    assert session.scalars(select(Order.currency)).all() == ["INR"] * 10
    order = session.scalars(select(Order).where(Order.order_number == "ORD-1001")).one()
    assert order.customer.name == "Customer 1"
    assert (datetime.now(UTC) - order.delivered_at).days == 12
