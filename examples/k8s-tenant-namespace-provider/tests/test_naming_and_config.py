from __future__ import annotations

import pytest
from pydantic import ValidationError

from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig
from omnigent.community.sandbox.acme_k8s.naming import DNS_LABEL_RE, owner_slug, tenant_namespace


def test_safe_owner_maps_to_itself() -> None:
    assert tenant_namespace("alice", "omnigent-u-{owner}") == "omnigent-u-alice"


def test_lossy_owners_get_distinct_hash_suffixes() -> None:
    dotted = owner_slug("a.b@x")
    dashed = owner_slug("a-b@x")
    assert dotted != dashed
    assert dotted.startswith("a-b-x-") and len(dotted) == len("a-b-x-") + 8
    assert owner_slug("Alice") != owner_slug("alice")


def test_long_owner_is_truncated_within_63_characters() -> None:
    namespace = tenant_namespace("x" * 200 + "@example.com", "omnigent-u-{owner}")
    assert len(namespace) <= 63
    assert DNS_LABEL_RE.fullmatch(namespace)
    assert namespace != tenant_namespace("x" * 199 + "@example.com", "omnigent-u-{owner}")


def test_owner_with_no_safe_characters_is_only_a_hash() -> None:
    slug = owner_slug("@@@")
    assert len(slug) == 8 and DNS_LABEL_RE.fullmatch(slug)


def test_default_config_is_valid() -> None:
    config = AcmeK8sConfig()
    assert config.namespace_provisioning == "external"
    assert config.idle_reclaim_s is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"namespace_template": "omnigent-users"},
        {"namespace_template": "{owner}-{owner}"},
        {"namespace_template": "Omnigent-{owner}"},
        {"namespace_template": "x" * 50 + "-{owner}"},
        {"unknown_key": True},
        {"namespace_defaults": {"resource_quota": {"pods": 10}}},
        {"namespace_provisioning": "lazy"},
        {"namespace_provisioning": "server"},
        {"credentials_secret_sync": True, "server_service_account": "omnigent/server"},
        {"idle_reclaim_s": 900},
        {"namespace_labels": {"team": "{owner}!"}},
        {"server_service_account": "no-slash"},
    ],
)
def test_invalid_config_is_rejected(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        AcmeK8sConfig(**overrides)


def test_idle_reclaim_follows_keepalive_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S", "300")
    assert AcmeK8sConfig(idle_reclaim_s=900).idle_reclaim_s == 900
