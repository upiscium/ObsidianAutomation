from pathlib import Path

import pytest

from obsidian_automation.publication_node_sandbox import (
    SandboxUnavailable,
    _approved,
)


def test_validator_invocation_is_fixed(tmp_path: Path) -> None:
    validator = tmp_path / "98-System/99-dev/validate-repo.mjs"
    validator.parent.mkdir(parents=True)
    validator.write_text("// test")
    assert _approved(tmp_path, ["98-System/99-dev/validate-repo.mjs"]) == (
        "98-System/99-dev/validate-repo.mjs",
    )
    with pytest.raises(SandboxUnavailable):
        _approved(tmp_path, ["node", "98-System/99-dev/validate-repo.mjs"])


def test_only_immediate_test_files_are_approved(tmp_path: Path) -> None:
    test = tmp_path / "98-System/99-dev/test/sample.test.mjs"
    test.parent.mkdir(parents=True)
    test.write_text("// test")
    assert _approved(tmp_path, ["--test", "98-System/99-dev/test/sample.test.mjs"]) == (
        "--test", "98-System/99-dev/test/sample.test.mjs",
    )
    for path in (
        "../escape.test.mjs",
        "98-System/99-dev/test/sub/sample.test.mjs",
        "98-System/99-dev/test/sample.js",
    ):
        with pytest.raises(SandboxUnavailable):
            _approved(tmp_path, ["--test", path])


def test_symlinked_checkout_input_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.mjs"
    target.write_text("// target")
    test = tmp_path / "98-System/99-dev/test/linked.test.mjs"
    test.parent.mkdir(parents=True)
    test.symlink_to(target)
    with pytest.raises(SandboxUnavailable):
        _approved(tmp_path, ["--test", "98-System/99-dev/test/linked.test.mjs"])
