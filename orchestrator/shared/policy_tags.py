"""Deployment tag policy helpers."""

from __future__ import annotations

from collections.abc import Mapping

REQUIRED_POLICY_TAG_KEY = "SecurityControl"
REQUIRED_POLICY_TAG_VALUE = "Ignore"


def user_tags(tags: Mapping[str, str] | None) -> dict[str, str]:
    """Exclude the reserved Azure tag, including variants from old drafts."""
    return {k: v for k, v in (tags or {}).items() if k.strip().lower() != REQUIRED_POLICY_TAG_KEY.lower()}


def normalize_policy_tags(tags: Mapping[str, str] | None) -> dict[str, str]:
    """Apply only to a deployment already approved for public access."""
    normalized = user_tags(tags)
    normalized[REQUIRED_POLICY_TAG_KEY] = REQUIRED_POLICY_TAG_VALUE
    return normalized
