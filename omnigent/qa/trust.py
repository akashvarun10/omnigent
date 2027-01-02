"""Server-side trust policy for QA runs."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

_REPOSITORY_SPLIT = re.compile(r"\s*,\s*")


@dataclass(frozen=True)
class QaTrustPolicy:
    """Admin-owned repositories whose PR metadata may produce trusted runs.

    Manual requests and PR metadata never grant trust themselves; both must
    match this policy, and webhook runs additionally require a verified
    non-fork head repository equal to the base repository.
    """

    trusted_repositories: frozenset[str] = frozenset()

    @classmethod
    def from_repositories(cls, repositories: Iterable[str]) -> QaTrustPolicy:
        """Build a policy from repository names, normalizing case and whitespace."""
        return cls(
            trusted_repositories=frozenset(
                repository.strip().lower() for repository in repositories if repository.strip()
            )
        )

    @classmethod
    def from_env(cls, raw: str | None) -> QaTrustPolicy:
        """Build a policy from an admin-owned comma-separated env setting."""
        if not raw or not raw.strip():
            return cls()
        return cls.from_repositories(_REPOSITORY_SPLIT.split(raw.strip()))

    def trusts(self, repository: str) -> bool:
        """Whether *repository* is approved by the admin trust policy."""
        return repository.strip().lower() in self.trusted_repositories
