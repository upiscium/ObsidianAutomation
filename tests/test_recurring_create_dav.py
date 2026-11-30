from datetime import date

import pytest

from obsidian_automation.recurring_create_dav import RecurringCreateTransport
from obsidian_automation.recurring_inventory_dav import MAX_FILE
from obsidian_automation.recurring_task_plans import RecurringTarget
from test_303_v1d_vault_root_activation import NC
from test_periodic_note_create import VAULT

TARGET = RecurringTarget("rct_a", date(2024, 2, 29))
SAVED = {**NC, "vault_folder": VAULT}


def test_only_a_typed_logical_target_is_accepted():
    for invalid in (TARGET.path, 1, None):
        with pytest.raises(ValueError):
            RecurringCreateTransport(SAVED, invalid)
    with pytest.raises(ValueError):
        RecurringCreateTransport({**SAVED, "vault_folder": "../elsewhere"}, TARGET)


@pytest.mark.parametrize("op,value", [
    ("tag", "W/\"weak\""), ("tag", '"broken]tag"'), ("tag", '"v"\n'),
    ("level", 0), ("level", 3), ("level", True), ("body", b""), ("body", "str"),
    ("body", b"x" * (MAX_FILE + 1)), ("timeout", float("nan")), ("timeout", 0),
], ids=["weak", "bracket", "newline", "vault", "leaf_dir", "bool", "empty", "text", "oversized", "nan", "zero"])
def test_reject_before_any_connection(op, value):
    def never(*args, **kw):
        pytest.fail("opened DAV connection")
    edge = RecurringCreateTransport(SAVED, TARGET, connection_factory=never)
    assert not hasattr(edge, "delete") and not hasattr(edge, "propfind")
    with pytest.raises(ValueError):
        if op == "level":
            edge.create_date_folder(value, parent_tag='"p"', timeout=1)
        else:
            edge.create_task(value if op == "body" else b"body", parent_tag=value if op == "tag" else '"p"',
                             timeout=value if op == "timeout" else 1)
