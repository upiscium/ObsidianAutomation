import pytest

from obsidian_automation.subscription_dav import (
    QualifiedSubscriptionScope, SubscriptionReadTransport, SubscriptionWriteTransport,
)
from obsidian_automation.subscription_plans import MAX_MONTHLY_BYTES, REGISTRY_ROOT, SubscriptionMonth
from test_303_v1d_vault_root_activation import NC
from test_periodic_note_create import VAULT


TARGET = SubscriptionMonth("2025-06")
SAVED = {**NC, "vault_folder": VAULT}


def test_read_edge_has_only_fixed_subscription_scopes():
    edge = SubscriptionReadTransport(SAVED, TARGET, connection_factory=lambda *a, **k: None)
    base = edge._prefix + VAULT + "/"
    allowed = (
        VAULT + "/", VAULT + "/96-Global/", VAULT + "/" + REGISTRY_ROOT + "/",
        VAULT + "/" + REGISTRY_ROOT + "/nested/", VAULT + "/01-MonthlyNote/",
        VAULT + "/01-MonthlyNote/2025/", VAULT + "/01-MonthlyNote/2025/",
    )
    assert edge._allowed_directory(edge._prefix)
    for path in allowed:
        assert edge._allowed_directory(base + path[len(VAULT) + 1:])
    refused = (
        VAULT + "/02-Task/", VAULT + "/03-template/", VAULT + "/01-MonthlyNote/2024/",
        VAULT + "/.hidden/", VAULT + "/" + REGISTRY_ROOT + "/../elsewhere/",
    )
    for path in refused:
        assert not edge._allowed_directory(base + path[len(VAULT) + 1:])
    assert edge._file_limit(TARGET.path) == MAX_MONTHLY_BYTES
    assert edge._file_limit(REGISTRY_ROOT + "/item.md") == 64 * 1024
    for path in (REGISTRY_ROOT + "/.secret.md", REGISTRY_ROOT + "/x.txt",
                 REGISTRY_ROOT + "/../x.md", "01-MonthlyNote/2024/2024-01.md"):
        assert edge._file_limit(path) == 0


def test_read_edge_requires_typed_target():
    for value in (TARGET.path, None, object()):
        with pytest.raises(ValueError):
            SubscriptionReadTransport(SAVED, value, connection_factory=lambda *a, **k: None)


def test_qualified_scope_is_distinct_frozen_value():
    scope = QualifiedSubscriptionScope("a" * 64, "container", ("root",))
    with pytest.raises(AttributeError):
        scope.container_id = "other"


def test_write_edge_fixed_path_and_strong_conditions():
    edge = SubscriptionWriteTransport(SAVED, TARGET, connection_factory=lambda *a, **k: None)
    calls = []

    class HTTP:
        def _exchange(self, method, href, body, headers, timeout, limit):
            calls.append((method, href, body, headers, timeout, limit))
            return type("Response", (), {"status": 204})()

    edge._http = HTTP()
    assert edge.put_monthly(b"updated", etag='"file"', parent_tag='"parent"', timeout=2) == 204
    method, href, body, headers, _, limit = calls[0]
    assert method == "PUT" and body == b"updated" and href.endswith("/Selected%20Vault/01-MonthlyNote/2025/2025-06.md")
    assert headers["If-Match"] == '"file"'
    assert headers["If"].endswith("([\"parent\"])")
    assert headers["Cache-Control"] == "no-cache"
    assert limit <= MAX_MONTHLY_BYTES
    assert not hasattr(edge, "delete") and not hasattr(edge, "mkcol")


@pytest.mark.parametrize("kwargs", [
    {"etag": 'W/"weak"', "parent_tag": '"p"', "content": b"x", "timeout": 1},
    {"etag": '"f"', "parent_tag": 'W/"weak"', "content": b"x", "timeout": 1},
    {"etag": '"f"', "parent_tag": '"p"', "content": b"", "timeout": 1},
    {"etag": '"f"', "parent_tag": '"p"', "content": b"x" * (MAX_MONTHLY_BYTES + 1), "timeout": 1},
    {"etag": '"f"', "parent_tag": '"p"', "content": b"x", "timeout": 0},
])
def test_write_rejects_invalid_conditions_before_io(kwargs):
    edge = SubscriptionWriteTransport(SAVED, TARGET, connection_factory=lambda *a, **k: None)
    with pytest.raises(ValueError):
        edge.put_monthly(**kwargs)
