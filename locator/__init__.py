"""Ableo locator: maps scanner issues to source file + line."""

from .locate import RepoIndex, locate

__all__ = ["RepoIndex", "locate"]
