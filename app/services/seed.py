"""Load synthetic customers and orders from `data/`. Safe to run repeatedly."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Customer, Order, OrderStatus

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def seed(session: Session, data_dir: Path = DATA_DIR) -> tuple[int, int]:
    """Insert missing records and return (customers added, orders added)."""
    now = datetime.now(UTC)
    customers = [
        {"id": UUID(c["id"]), "name": c["name"], "email": c["email"], "is_sample": True}
        for c in json.loads((data_dir / "customers.json").read_text())
    ]
    orders = [
        {
            "order_number": o["id"],
            "customer_id": UUID(o["customer_id"]),
            "status": OrderStatus(o["status"].lower().replace(" ", "_")),
            "category": o["category"],
            "amount": o["amount"],
            "currency": o["currency"],
            "delivered_at": now - timedelta(days=o["days_since_delivery"])
            if o["delivered"]
            else None,
            "refunded": o["refunded"],
        }
        for o in json.loads((data_dir / "orders.json").read_text(), parse_float=Decimal)
    ]
    added = (
        len(
            session.scalars(
                insert(Customer).on_conflict_do_nothing().returning(Customer.id), customers
            ).all()
        ),
        len(
            session.scalars(
                insert(Order)
                .on_conflict_do_nothing(index_elements=["order_number"])
                .returning(Order.id),
                orders,
            ).all()
        ),
    )
    # Those loaded before there was such a mark (migration 0007).
    ours = tuple_(Customer.id, Customer.email).in_([(c["id"], c["email"]) for c in customers])
    session.execute(update(Customer).where(ours, ~Customer.is_sample).values(is_sample=True))
    session.commit()
    return added
