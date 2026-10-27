"""Business logic for the `categories` module.

Depends only on the repository + shared infra — never on FastAPI request /
response objects — so it stays fully unit-testable.
"""

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.logger import get_logger
from src.modules.categories.enums import CategoryListStatus
from src.modules.categories.exceptions import (
    CategoryAlreadyExistsError,
    CategoryNotFoundError,
    SystemCategoryReadOnlyError,
)
from src.modules.categories.models import Category
from src.modules.categories.repository import CategoryRepository
from src.modules.categories.schemas import AdminCategoryUpdate, CategoryCreate, CategoryUpdate
from src.modules.users.models import User

logger = get_logger(__name__)


class CategoryService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._categories = CategoryRepository(session)

    # ── User-facing ──────────────────────────────────────────────────────

    async def list_for_user(
        self,
        user: User,
        *,
        search: str | None,
        status: CategoryListStatus = CategoryListStatus.ACTIVE,
    ) -> list[Category]:
        """Defaults to active only — the expense/recurring forms and the AI
        assistant's tools rely on that and never pass `status`.
        """
        return await self._categories.list_visible_to_user(user.id, search=search, status=status)

    async def get_for_user(self, category_id: uuid.UUID, user: User) -> Category:
        category = await self._categories.get_by_id(category_id)
        if category is None or not category.is_active:
            raise CategoryNotFoundError()
        if category.user_id is not None and category.user_id != user.id:
            raise CategoryNotFoundError()
        return category

    async def create_for_user(self, user: User, data: CategoryCreate) -> Category:
        await self._ensure_name_available(user.id, data.name)
        category = self._categories.create(user_id=user.id, name=data.name, icon=data.icon)
        await self._flush_checked()
        logger.info("category.created", category_id=str(category.id), user_id=str(user.id))
        return category

    async def update_for_user(
        self, category_id: uuid.UUID, user: User, data: CategoryUpdate
    ) -> Category:
        category = await self._get_owned_by_user(category_id, user)
        updates = data.model_dump(exclude_unset=True)
        new_name = updates.get("name")
        if new_name is not None:
            await self._ensure_name_available(user.id, new_name, exclude_id=category.id)
        for field, value in updates.items():
            setattr(category, field, value)
        await self._flush_checked()
        logger.info("category.updated", category_id=str(category.id), user_id=str(user.id))
        return category

    async def restore_for_user(self, category_id: uuid.UUID, user: User) -> Category:
        """Un-archives one of the user's own categories. Idempotent for an
        already-active one. Refuses (409) when the name is now taken — by
        another category of theirs or by an active system category — so the
        user renames it first; a rename works on an archived category.
        """
        user_id = user.id
        category = await self._get_owned_by_user(category_id, user)
        if category.is_active:
            return category

        name_taken = (
            "Another category already uses this name. Rename this category before restoring it."
        )
        await self._ensure_name_available(
            user_id, category.name, exclude_id=category.id, message=name_taken
        )
        system = await self._categories.find_by_name(None, category.name)
        if system is not None and system.is_active:
            raise CategoryAlreadyExistsError(name_taken)

        category.is_active = True
        await self._flush_checked()
        logger.info("category.restored", category_id=str(category.id), user_id=str(user_id))
        return category

    async def ensure_name_available_for_user(
        self, user: User, name: str, *, exclude_id: uuid.UUID | None = None
    ) -> None:
        """The same duplicate-name rule `create_for_user`/`update_for_user`
        enforce, exposed so a caller can check it up front.
        """
        await self._ensure_name_available(user.id, name, exclude_id=exclude_id)

    async def get_owned_by_user(self, category_id: uuid.UUID, user: User) -> Category:
        """A category the user may modify (their own); 403 for a system one."""
        return await self._get_owned_by_user(category_id, user)

    async def delete_for_user(self, category_id: uuid.UUID, user: User) -> None:
        """A category nothing references is deleted for good (its name
        becomes reusable). One still used by expenses/recurring expenses is
        only soft-deleted (`is_active=False`), so history keeps its label.
        """
        user_id = user.id  # captured: a rollback below expires `user`
        category = await self._get_owned_by_user(category_id, user)
        if not await self._categories.is_in_use(category.id):
            try:
                await self._categories.delete(category)
                await self._categories.flush()
            except IntegrityError:
                # An expense was attached between the check and the delete.
                await self._session.rollback()
                category = await self._get_owned_by_user(category_id, user)
            else:
                logger.info(
                    "category.deleted_permanently",
                    category_id=str(category_id),
                    user_id=str(user_id),
                )
                return
        category.is_active = False
        await self._categories.flush()
        logger.info("category.deleted", category_id=str(category.id), user_id=str(user_id))

    async def _get_owned_by_user(self, category_id: uuid.UUID, user: User) -> Category:
        """Fetch a category the given user may modify (their own, active or
        not), distinguishing "doesn't exist / belongs to someone else"
        (404, never reveals another user's private category) from "exists
        but is a system category" (403, since that's public, expected
        information — system categories are visibly read-only).
        """
        category = await self._categories.get_by_id(category_id)
        if category is None:
            raise CategoryNotFoundError()
        if category.user_id is None:
            raise SystemCategoryReadOnlyError()
        if category.user_id != user.id:
            raise CategoryNotFoundError()
        return category

    # ── Admin-facing ─────────────────────────────────────────────────────

    async def list_system(self, *, is_active: bool | None, search: str | None) -> list[Category]:
        return await self._categories.list_system(is_active=is_active, search=search)

    async def create_system(self, data: CategoryCreate) -> Category:
        await self._ensure_name_available(None, data.name)
        category = self._categories.create(user_id=None, name=data.name, icon=data.icon)
        await self._flush_checked()
        logger.info("admin.category.created", category_id=str(category.id))
        return category

    async def update_system(self, category_id: uuid.UUID, data: AdminCategoryUpdate) -> Category:
        category = await self._get_system(category_id)
        updates = data.model_dump(exclude_unset=True)
        new_name = updates.get("name")
        if new_name is not None:
            await self._ensure_name_available(None, new_name, exclude_id=category.id)
        for field, value in updates.items():
            setattr(category, field, value)
        await self._flush_checked()
        logger.info("admin.category.updated", category_id=str(category.id))
        return category

    async def deactivate_system(self, category_id: uuid.UUID) -> None:
        category = await self._get_system(category_id)
        category.is_active = False
        await self._categories.flush()
        logger.info("admin.category.deactivated", category_id=str(category.id))

    async def _get_system(self, category_id: uuid.UUID) -> Category:
        """Only ever resolves a system category — a user-owned category ID
        is treated as not-found through this endpoint, never modified.
        """
        category = await self._categories.get_by_id(category_id)
        if category is None or category.user_id is not None:
            raise CategoryNotFoundError()
        return category

    # ── Shared ─────────────────────────────────────────────────────────────

    async def _ensure_name_available(
        self,
        user_id: uuid.UUID | None,
        name: str,
        *,
        exclude_id: uuid.UUID | None = None,
        message: str | None = None,
    ) -> None:
        existing = await self._categories.find_by_name(user_id, name, exclude_id=exclude_id)
        if existing is not None:
            raise CategoryAlreadyExistsError(message)

    async def _flush_checked(self) -> None:
        """Flush, translating a DB-level unique-index violation — a race
        between two concurrent requests that both passed the app-level
        pre-check — into the same clean `CategoryAlreadyExistsError`
        instead of a raw integrity error.
        """
        try:
            await self._categories.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise CategoryAlreadyExistsError() from exc
