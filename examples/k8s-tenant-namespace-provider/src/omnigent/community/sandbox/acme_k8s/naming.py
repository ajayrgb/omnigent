"""Map a session owner onto a DNS-label-safe tenant namespace."""

from __future__ import annotations

import hashlib
import re

TENANT_LABEL = "omnigent.ai/tenant"
PROVISIONED_ANNOTATION = "omnigent.ai/provisioned"
OWNER_PLACEHOLDER = "{owner}"

DNS_LABEL_MAX_LEN = 63
DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_HASH_LEN = 8
# Smallest slug budget a template may leave: a hash suffix plus a few characters.
MIN_SLUG_LEN = _HASH_LEN + 8
_UNSAFE_RUN = re.compile(r"[^a-z0-9-]")
_DASH_RUN = re.compile(r"-+")


def owner_slug(owner: str, max_len: int = DNS_LABEL_MAX_LEN) -> str:
    """
    Normalize *owner* to at most *max_len* DNS-label characters.

    A lossy or truncated mapping gets a short hash of the raw owner appended,
    so owners like ``a.b@x`` and ``a-b@x`` never share a namespace.

    :param owner: The raw session owner, e.g. ``alice@example.com``.
    :param max_len: Character budget for the slug.
    :returns: A slug that is also a valid label value.
    """
    slug = _DASH_RUN.sub("-", _UNSAFE_RUN.sub("-", owner.lower())).strip("-")
    if slug == owner and len(slug) <= max_len:
        return slug
    digest = hashlib.sha256(owner.encode()).hexdigest()[:_HASH_LEN]
    head = slug[: max_len - _HASH_LEN - 1].rstrip("-")
    return f"{head}-{digest}" if head else digest


def split_template(template: str) -> tuple[str, str]:
    """Split a namespace template into its literal prefix and suffix."""
    prefix, suffix = template.split(OWNER_PLACEHOLDER)
    return prefix, suffix


def tenant_namespace(owner: str, template: str) -> str:
    """
    Render the tenant namespace for *owner*.

    :param owner: The raw session owner.
    :param template: A validated template containing ``{owner}`` once.
    :returns: A namespace name of at most 63 characters.
    """
    prefix, suffix = split_template(template)
    return prefix + owner_slug(owner, DNS_LABEL_MAX_LEN - len(prefix) - len(suffix)) + suffix
