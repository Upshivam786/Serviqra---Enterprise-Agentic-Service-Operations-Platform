from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Customer


def get_by_id(session: Session, customer_id: UUID) -> Customer | None:
    return session.get(Customer, customer_id)


def get_by_user_id(session: Session, user_id: UUID) -> Customer | None:
    return session.scalar(select(Customer).where(Customer.user_id == user_id))
