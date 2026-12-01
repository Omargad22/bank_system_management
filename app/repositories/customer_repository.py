"""Customer repository for customer CRUD operations."""

from __future__ import annotations

from sqlalchemy import select

from app.core.security import generate_reference
from app.models.orm import CustomerModel
from app.repositories.base import BaseRepository, utc_now


class CustomerRepository(BaseRepository):
    """Data-access operations for CustomerModel records."""

    def create(
        self,
        *,
        full_name: str,
        email: str | None = None,
        phone: str | None = None,
        customer_code: str | None = None,
        is_active: bool = True,
    ) -> CustomerModel:
        """Persist a new customer record and flush it to obtain its primary key."""
        now = utc_now()
        customer = CustomerModel(
            customer_code=customer_code or generate_reference("CUST"),
            full_name=full_name.strip(),
            email=email.strip() if isinstance(email, str) and email.strip() else None,
            phone=phone.strip() if isinstance(phone, str) and phone.strip() else None,
            is_active=is_active,
            created_at=now,
            updated_at=now,
        )
        self.session.add(customer)
        self.session.flush()
        self.session.refresh(customer)
        return customer

    def get_by_id(self, customer_id: int) -> CustomerModel | None:
        """Fetch a customer by primary key ID."""
        stmt = select(CustomerModel).where(CustomerModel.id == customer_id)
        return self.session.scalar(stmt)

    def get_by_customer_code(self, customer_code: str) -> CustomerModel | None:
        """Fetch a customer by unique customer_code."""
        stmt = select(CustomerModel).where(
            CustomerModel.customer_code == customer_code.strip()
        )
        return self.session.scalar(stmt)

    def get_by_email(self, email: str) -> CustomerModel | None:
        """Fetch the first customer matching an email address."""
        stmt = select(CustomerModel).where(CustomerModel.email == email.strip())
        return self.session.scalar(stmt)

    def update_fields(
        self,
        customer_model: CustomerModel,
        *,
        full_name: str | None = None,
        email: str | None = None,
        phone: str | None = None,
        is_active: bool | None = None,
    ) -> CustomerModel:
        """Update non-None customer attributes and flush changes."""
        if full_name is not None:
            customer_model.full_name = full_name.strip()
        if email is not None:
            customer_model.email = email.strip() or None
        if phone is not None:
            customer_model.phone = phone.strip() or None
        if is_active is not None:
            customer_model.is_active = is_active
        customer_model.updated_at = utc_now()
        self.session.flush()
        self.session.refresh(customer_model)
        return customer_model
