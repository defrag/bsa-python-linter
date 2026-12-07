"""Extraction failures must not produce a passing architecture."""

from pathlib import Path

import pytest

from bsa_linter.extract import extract

from .support import TACH, findings, tree, violations


def test_parse_issue_fails_closed(tmp_path: Path) -> None:
    root = tree(tmp_path, {"app/one/item.py": "this is not valid python!\n"})
    assert "ownership" in findings(root)


def test_module_and_package_cannot_define_the_same_capability(tmp_path: Path) -> None:
    root = tree(tmp_path, {"app/connectivity.py": "", "app/connectivity/__init__.py": ""})
    reported = violations(extract(root, tach=TACH))
    assert any(
        v.rule == "python-layout"
        and v.src == "app.connectivity"
        and "app/connectivity.py" in v.reason
        and "app/connectivity/__init__.py" in v.reason
        for v in reported
    )


def test_dynamic_import_fails_closed(tmp_path: Path) -> None:
    root = tree(tmp_path, {"app/one/item.py": "x = __import__('app.two')\n"})
    assert "explicit-imports" in findings(root)


def test_tach_failure_is_not_a_pass(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Tach map failed"):
        extract(tree(tmp_path), tach="/usr/bin/false")
