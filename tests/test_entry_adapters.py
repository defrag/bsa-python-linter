"""The CLI and worker entries own their respective private adapter packages."""

from pathlib import Path

import pytest

from bsa_linter.architecture import (
    OwnershipTree,
    WellFormed,
    establish_ownership_tree,
    lint_architecture,
    owner_of,
)
from bsa_linter.extract import extract

from .support import TACH, tree, violations

pytestmark = pytest.mark.parametrize("entry", ["cli", "worker"])


def split_entry(entry: str) -> dict[str, str]:
    return {
        f"app/{entry}.py": f"from ._{entry}.list_items import run\n",
        f"app/_{entry}/__init__.py": "",
        f"app/_{entry}/list_items.py": (
            "from .display import display\n"
            "from app.one.deps import get_items\n"
            "def run(): return display(get_items())\n"
        ),
        f"app/_{entry}/display.py": "def display(items): return str(items)\n",
    }


@pytest.mark.parametrize(
    "wiring",
    [
        "from ._{entry}.list_items import run",
        "from app._{entry} import list_items\nrun = list_items.run",
        "import app._{entry}.list_items\nrun = app._{entry}.list_items.run",
    ],
)
def test_entry_owns_its_private_adapters(tmp_path: Path, entry: str, wiring: str) -> None:
    root = tree(tmp_path, split_entry(entry) | {f"app/{entry}.py": wiring.format(entry=entry)})
    architecture = extract(root, tach=TACH)
    result = establish_ownership_tree(architecture)
    assert isinstance(result, OwnershipTree), result
    assert owner_of(architecture, f"app._{entry}") == f"app.{entry}"
    assert owner_of(architecture, f"app._{entry}.list_items") == f"app.{entry}"
    assert (f"app.{entry}", "app.one") in result.dependencies
    assert f"app._{entry}" not in {child.owner for child in result.children}


def test_adapter_imports_a_single_file_capability(tmp_path: Path, entry: str) -> None:
    app = tmp_path / "app"
    adapters = app / f"_{entry}"
    adapters.mkdir(parents=True)
    (app / "__init__.py").write_text("")
    (adapters / "__init__.py").write_text("")
    (app / f"{entry}.py").write_text(f"from ._{entry}.check_connectivity import run\n")
    (app / "connectivity.py").write_text("def check(): return True\n")
    (adapters / "check_connectivity.py").write_text(
        "from app.connectivity import check\ndef run(): return check()\n"
    )
    architecture = extract(tmp_path, tach=TACH)
    assert architecture.boundaries == {"app.connectivity"}
    assert "app.connectivity" not in architecture.packages
    result = establish_ownership_tree(architecture)
    assert isinstance(result, OwnershipTree), result
    assert {child.owner for child in result.children} == {f"app.{entry}", "app.connectivity"}
    assert result.dependencies == {(f"app.{entry}", "app.connectivity")}


@pytest.mark.parametrize(
    "caller",
    [
        "app/{other}.py",
        "app/_{other}/list_items.py",
        "app/one/deps.py",
        "app/bootstrap.py",
        "tests/testkit.py",
    ],
)
def test_only_owner_can_import_private_adapters(tmp_path: Path, entry: str, caller: str) -> None:
    caller = caller.format(other="cli" if entry == "worker" else "worker")
    target = f"app._{entry}.list_items"
    root = tree(
        tmp_path, split_entry("cli") | split_entry("worker") | {caller: f"from {target} import run"}
    )
    findings = lint_architecture(extract(root, tach=TACH), scope=f"app.{entry}")
    assert isinstance(findings, list)
    assert any(
        v.rule == "private-access" and v.file == caller and v.tgt == target for v in findings
    )


@pytest.mark.parametrize(
    "target, rule",
    [
        ("app.one._commands.add", "private-access"),
        ("app.one.item", "public-surfaces"),
        ("app.api", "direction"),
        ("app.one.api_routes", "direction"),
        ("app.one.mcp_tools", "direction"),
        ("fastapi", "composition"),
    ],
)
def test_private_adapters_obey_entry_import_rules(
    tmp_path: Path, entry: str, target: str, rule: str
) -> None:
    root = tree(
        tmp_path,
        split_entry("cli")
        | split_entry("worker")
        | {
            f"app/_{entry}/list_items.py": f"import {target}\n",
            "app/one/_commands/__init__.py": "",
            "app/one/_commands/add.py": "",
            "app/one/api_routes.py": "",
            "app/one/mcp_tools.py": "",
        },
    )
    architecture = extract(root, tach=TACH)
    findings = lint_architecture(architecture, scope=f"app.{entry}")
    assert isinstance(findings, list)
    assert any(
        v.rule == rule and v.src == f"app._{entry}.list_items" and v.tgt == target for v in findings
    )
    other = "cli" if entry == "worker" else "worker"
    assert isinstance(lint_architecture(architecture, scope=f"app.{other}"), WellFormed)


def test_scoped_entry_includes_adapter_cycles(tmp_path: Path, entry: str) -> None:
    root = tree(
        tmp_path,
        split_entry(entry)
        | {
            f"app/_{entry}/display.py": "from .list_items import run\n",
            "app/one/queries.py": f"from app._{entry}.display import display\n",
        },
    )
    findings = lint_architecture(extract(root, tach=TACH), scope=f"app.{entry}")
    assert isinstance(findings, list)
    assert any(v.rule == "cycles" and f"app._{entry}.list_items" in v.reason for v in findings)
    assert any(v.rule == "owner-dependency-cycle" and f"app.{entry}" in v.reason for v in findings)


@pytest.mark.parametrize("entry_package", [False, True], ids=["absent", "package-instead-of-file"])
def test_adapter_package_requires_matching_entry_file(
    tmp_path: Path, entry: str, entry_package: bool
) -> None:
    files = split_entry(entry)
    del files[f"app/{entry}.py"]
    if entry_package:
        files[f"app/{entry}/__init__.py"] = ""
    root = tree(tmp_path, files)
    assert any(
        v.rule == "ownership" and v.src == f"app._{entry}.list_items"
        for v in violations(extract(root, tach=TACH))
    )


def test_adapter_directory_requires_initializer(tmp_path: Path, entry: str) -> None:
    files = split_entry(entry)
    del files[f"app/_{entry}/__init__.py"]
    architecture = extract(tree(tmp_path, files), tach=TACH)
    assert owner_of(architecture, f"app._{entry}.list_items") != f"app.{entry}"
    assert any(
        v.rule == "python-layout" and v.src == f"app._{entry}" for v in violations(architecture)
    )


def test_nested_private_branch_keeps_its_capability_owner(tmp_path: Path, entry: str) -> None:
    root = tree(
        tmp_path,
        split_entry(entry)
        | {
            f"app/two/_{entry}/__init__.py": "",
            f"app/two/_{entry}/list_items.py": "from app.one.deps import get_items\n",
        },
    )
    architecture = extract(root, tach=TACH)
    assert owner_of(architecture, f"app.two._{entry}.list_items") == "app.two"
    assert any(
        v.rule == "public-surfaces" and v.src == f"app.two._{entry}.list_items"
        for v in violations(architecture)
    )
