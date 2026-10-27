"""Enums for the `categories` module."""

from enum import StrEnum


class CategoryListStatus(StrEnum):
    """Which categories `GET /categories` returns.

    ACTIVE    -> active system categories + the user's own active ones (default).
    ARCHIVED  -> only the user's OWN archived (soft-deleted) categories; system
                 categories are managed by admins and never shown as archived.
    ALL       -> ACTIVE plus the user's own archived ones.
    """

    ACTIVE = "active"
    ARCHIVED = "archived"
    ALL = "all"
