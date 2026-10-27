"""Data-access layer for the `categories` module.

Repositories only translate between the ORM and plain Python — no business
rules, no HTTP concerns. `CategoryService` composes these to implement
behavior.
"""

import uuid

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.categories.enums import CategoryListStatus
from src.modules.categories.models import Category
from src.modules.expenses.models import Expense
from src.modules.recurring_expenses.models import RecurringExpense


class CategoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, category_id: uuid.UUID) -> Category | None:
        return await self._session.get(Category, category_id)

    async def list_visible_to_user(
        self,
        user_id: uuid.UUID,
        *,
        search: str | None = None,
        status: CategoryListStatus = CategoryListStatus.ACTIVE,
    ) -> list[Category]:
        active_visible = and_(
            Category.is_active.is_(True),
            or_(Category.user_id.is_(None), Category.user_id == user_id),
        )
        own_archived = and_(Category.user_id == user_id, Category.is_active.is_(False))
        scope = {
            CategoryListStatus.ACTIVE: active_visible,
            CategoryListStatus.ARCHIVED: own_archived,
            CategoryListStatus.ALL: or_(active_visible, own_archived),
        }[status]
        conditions = [scope]
        if search:
            conditions.append(func.lower(Category.name).like(f"%{search.lower()}%"))
        result = await self._session.execute(
            select(Category).where(*conditions).order_by(Category.name)
        )
        return list(result.scalars().all())

    async def list_system(
        self, *, is_active: bool | None = None, search: str | None = None
    ) -> list[Category]:
        conditions = [Category.user_id.is_(None)]
        if is_active is not None:
            conditions.append(Category.is_active.is_(is_active))
        if search:
            conditions.append(func.lower(Category.name).like(f"%{search.lower()}%"))
        result = await self._session.execute(
            select(Category).where(*conditions).order_by(Category.name)
        )
        return list(result.scalars().all())

    async def find_by_name(
        self,
        user_id: uuid.UUID | None,
        name: str,
        *,
        exclude_id: uuid.UUID | None = None,
    ) -> Category | None:
        conditions = [
            Category.user_id.is_(None) if user_id is None else Category.user_id == user_id,
            func.lower(Category.name) == name.lower(),
        ]
        if exclude_id is not None:
            conditions.append(Category.id != exclude_id)
        result = await self._session.execute(select(Category).where(*conditions))
        return result.scalar_one_or_none()

    async def is_in_use(self, category_id: uuid.UUID) -> bool:
        """Whether any expense or recurring expense still points at this
        category — i.e. whether hard-deleting it would break (or orphan)
        existing data.
        """
        used = await self._session.scalar(
            select(
                or_(
                    exists().where(Expense.category_id == category_id),
                    exists().where(RecurringExpense.category_id == category_id),
                )
            )
        )
        return bool(used)

    async def delete(self, category: Category) -> None:
        await self._session.delete(category)

    def create(self, *, user_id: uuid.UUID | None, name: str, icon: str | None) -> Category:
        category = Category(user_id=user_id, name=name, icon=icon)
        self._session.add(category)
        return category

    async def flush(self) -> None:
        await self._session.flush()
