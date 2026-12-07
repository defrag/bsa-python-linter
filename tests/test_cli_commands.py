"""Split CLI adapters belong to the application CLI entry."""

from pathlib import Path

import pytest

from bsa_linter.architecture import OwnershipTree, establish_ownership_tree, owner_of
from bsa_linter.extract import extract

from .support import TACH, tree, violations

CLI = {
    "app/cli.py": "from ._cli.list_items import run\nCOMMANDS = {'list': run}\n",
    "app/_cli/__init__.py": "",
    "app/_cli/list_items.py": (
        "from .display import display\n"
        "from app.one.deps import get_items\n"
        "def run(): return display(get_items())\n"
    ),
    "app/_cli/display.py": "def display(items): return str(items)\n",
}


@pytest.mark.parametrize(
    "wiring",
    [
        CLI["app/cli.py"],
        "from app._cli import list_items\nCOMMANDS = {'list': list_items.run}\n",
        "import app._cli.list_items\nCOMMANDS = {'list': app._cli.list_items.run}\n",
    ],
)
def test_cli_owns_its_split_commands(tmp_path: Path, wiring: str) -> None:
    root = tree(tmp_path, CLI | {"app/cli.py": wiring})
    architecture = extract(root, tach=TACH)
    result = establish_ownership_tree(architecture)
    assert isinstance(result, OwnershipTree), result
    assert owner_of(architecture, "app._cli") == "app.cli"
    assert owner_of(architecture, "app._cli.list_items") == "app.cli"
    assert ("app.cli", "app.one") in result.dependencies
    assert "app._cli" not in {child.owner for child in result.children}


def test_cli_imports_a_single_file_capability(tmp_path: Path) -> None:
    app = tmp_path / "app"
    commands = app / "_cli"
    commands.mkdir(parents=True)
    (app / "__init__.py").write_text("")
    (commands / "__init__.py").write_text("")
    (app / "cli.py").write_text("from ._cli.check_connectivity import run\n")
    (app / "connectivity.py").write_text("def check(): return True\n")
    (commands / "check_connectivity.py").write_text(
        "from app.connectivity import check\ndef run(): return check()\n"
    )
    architecture = extract(tmp_path, tach=TACH)
    assert architecture.boundaries == {"app.connectivity"}
    assert "app.connectivity" not in architecture.packages
    assert establish_ownership_tree(architecture) == OwnershipTree(
        owner="app",
        children=(OwnershipTree("app.cli"), OwnershipTree("app.connectivity")),
        dependencies=frozenset({("app.cli", "app.connectivity")}),
    )


@pytest.mark.parametrize(
    "caller", ["app/worker.py", "app/one/deps.py", "app/bootstrap.py", "tests/testkit.py"]
)
def test_only_cli_can_import_its_private_commands(tmp_path: Path, caller: str) -> None:
    root = tree(tmp_path, CLI | {caller: "from app._cli.list_items import run\n"})
    assert any(
        v.rule == "private-access" and v.file == caller and v.tgt == "app._cli.list_items"
        for v in violations(extract(root, tach=TACH))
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
def test_split_commands_obey_cli_import_rules(tmp_path: Path, target: str, rule: str) -> None:
    root = tree(
        tmp_path,
        CLI
        | {
            "app/_cli/list_items.py": f"import {target}\n",
            "app/one/_commands/__init__.py": "",
            "app/one/_commands/add.py": "",
            "app/one/api_routes.py": "",
            "app/one/mcp_tools.py": "",
        },
    )
    assert any(
        v.rule == rule and v.src == "app._cli.list_items" and v.tgt == target
        for v in violations(extract(root, tach=TACH))
    )


def test_split_commands_still_participate_in_cycles(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        CLI
        | {
            "app/_cli/display.py": "from .list_items import run\n",
            "app/one/queries.py": "from app.cli import COMMANDS\n",
        },
    )
    findings = violations(extract(root, tach=TACH))
    assert any(v.rule == "cycles" and "app._cli.list_items" in v.reason for v in findings)
    assert any(v.rule == "owner-dependency-cycle" and "app.cli" in v.reason for v in findings)


def test_root_command_package_requires_cli_entry(tmp_path: Path) -> None:
    root = tree(tmp_path, {path: source for path, source in CLI.items() if path != "app/cli.py"})
    assert any(
        v.rule == "ownership" and v.src == "app._cli.list_items"
        for v in violations(extract(root, tach=TACH))
    )


def test_nested_cli_branch_keeps_its_capability_owner(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        CLI
        | {
            "app/two/_cli/__init__.py": "",
            "app/two/_cli/list_items.py": "from app.one.deps import get_items\n",
        },
    )
    architecture = extract(root, tach=TACH)
    assert owner_of(architecture, "app.two._cli.list_items") == "app.two"
    assert any(
        v.rule == "public-surfaces" and v.src == "app.two._cli.list_items"
        for v in violations(architecture)
    )
