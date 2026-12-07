"""Root-package and direct-owner checks."""

from pathlib import Path

import pytest

from bsa_linter.architecture import WellFormed, lint_architecture, owner_of
from bsa_linter.extract import extract

from .support import TACH, VALID, findings, tree, violations


def test_empty_tree_fails(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="exactly one application root package"):
        findings(tmp_path)


def test_multiple_application_roots_fail_closed(tmp_path: Path) -> None:
    root = tree(tmp_path, {"other/__init__.py": ""})
    with pytest.raises(ValueError, match="exactly one application root package"):
        extract(root, tach=TACH)


def test_new_capability_is_inferred_from_tree(tmp_path: Path) -> None:
    architecture = extract(tree(tmp_path, {"app/three/__init__.py": ""}), tach=TACH)
    assert "app.three" in architecture.boundaries
    assert lint_architecture(architecture) == WellFormed()


@pytest.mark.parametrize(
    "name", ["_loose", "testing", "commands", "queries", "api_routes", "mcp_tools", "services"]
)
def test_reserved_or_private_root_file_is_not_a_capability(tmp_path: Path, name: str) -> None:
    architecture = extract(tree(tmp_path, {f"app/{name}.py": ""}), tach=TACH)
    assert f"app.{name}" not in architecture.boundaries
    assert any(v.rule == "ownership" and v.src == f"app.{name}" for v in violations(architecture))


def test_root_factory_keeps_its_role(tmp_path: Path) -> None:
    architecture = extract(
        tree(tmp_path, {"app/deps.py": "from app.one.deps import get_items\n"}), tach=TACH
    )
    assert owner_of(architecture, "app.deps") == "app"
    assert violations(architecture) == []


def test_file_capability_obeys_privacy_direction_and_cycle_rules(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        {
            "app/connectivity.py": "def _probe(): pass\n",
            "app/one/item.py": "from app.connectivity import _probe\n" + VALID["app/one/item.py"],
            "app/shared.py": "import app.connectivity\n",
        },
    )
    architecture = extract(root, tach=TACH)
    assert ("app.one", "app.connectivity") in architecture.owner_dependencies
    assert {(v.rule, v.src, v.tgt) for v in violations(architecture)} == {
        ("private-access", "app.one.item", "app.connectivity"),
        ("direction", "app.shared", "app.connectivity"),
    }

    (root / "app/connectivity.py").write_text("from app.one import Item\ndef _probe(): pass\n")
    architecture = extract(root, tach=TACH)
    result = lint_architecture(architecture, scope="app.connectivity")
    assert isinstance(result, list)
    assert not any(v.rule == "direction" and v.src == "app.connectivity" for v in result)
    assert {"cycles", "owner-dependency-cycle"} <= {v.rule for v in result}


@pytest.mark.parametrize("namespace", ["testshop", "testsuite"])
def test_application_name_starting_with_tests_is_not_test_code(
    tmp_path: Path, namespace: str
) -> None:
    root = tree(tmp_path)
    for path in (root / "app").rglob("*.py"):
        path.write_text(path.read_text().replace("app.", f"{namespace}."))
    for path in (root / "tests").rglob("*.py"):
        path.write_text(path.read_text().replace("app.", f"{namespace}."))
    (root / "app").rename(root / namespace)
    architecture = extract(root, tach=TACH)
    assert architecture.namespace == namespace
    assert f"{namespace}.one" in architecture.boundaries
    assert isinstance(lint_architecture(architecture), WellFormed)
    # A similarly named production owner still cannot import actual test code.
    source = root / namespace / "one/item.py"
    source.write_text(source.read_text() + "from tests.testkit import get_items\n")
    reported = lint_architecture(extract(root, tach=TACH))
    assert isinstance(reported, list)
    assert any(v.rule == "ownership" and v.src == f"{namespace}.one.item" for v in reported)
