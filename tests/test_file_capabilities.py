"""A single-file capability consumes public vocabulary and exposes its own definitions."""

from pathlib import Path

import pytest

from bsa_linter.architecture import OwnershipTree, establish_ownership_tree, lint_architecture
from bsa_linter.extract import extract

from .support import TACH, tree

FILES = {
    "app/cli.py": "from ._cli.check_connectivity import run\n",
    "app/_cli/__init__.py": "",
    "app/_cli/check_connectivity.py": "from app.connectivity import check as run\n",
    "app/foundation.py": "class AccessTokenError(Exception): pass\n",
    "app/shared.py": "class Status: pass\n",
    "app/one/commands.py": "class Measure: pass\n",
    "app/connectivity.py": (
        "from app.foundation import AccessTokenError\n"
        "from app.shared import Status\n"
        "from app.one import Item\n"
        "from app.one.commands import Measure\n"
        "async def check(item: Item, command: Measure) -> Status:\n"
        "    try: return Status()\n"
        "    except AccessTokenError: raise\n"
    ),
}


def test_cli_uses_file_capability_with_support_and_foreign_vocabulary(tmp_path: Path) -> None:
    architecture = extract(tree(tmp_path, FILES), tach=TACH)
    result = establish_ownership_tree(architecture)
    assert isinstance(result, OwnershipTree), result
    assert {
        ("app.cli", "app.connectivity"),
        ("app.connectivity", "app.foundation"),
        ("app.connectivity", "app.shared"),
        ("app.connectivity", "app.one"),
    } <= result.dependencies


@pytest.mark.parametrize(
    "target,rule",
    [
        ("app.one.deps", "composition"),
        ("app.scope", "composition"),
        ("app.bootstrap", "composition"),
        ("app.settings", "composition"),
        ("app.one.item", "public-surfaces"),
        ("app.one._store", "private-access"),
        ("app.worker", "direction"),
        ("app.api_support", "direction"),
    ],
)
def test_single_file_cannot_reach_wiring_or_implementation(
    tmp_path: Path, target: str, rule: str
) -> None:
    root = tree(
        tmp_path,
        FILES
        | {
            "app/settings.py": "",
            "app/scope.py": "",
            "app/bootstrap.py": "",
            "app/one/_store.py": "",
            "app/worker.py": "",
            "app/api_support.py": "",
            "app/connectivity.py": f"import {target}\n",
        },
    )
    result = lint_architecture(extract(root, tach=TACH), scope="app.connectivity")
    assert isinstance(result, list) and any(v.tgt == target and v.rule == rule for v in result)


@pytest.mark.parametrize(
    "forward",
    [
        "from app.foundation import AccessTokenError as AccessTokenError",
        'from .foundation import AccessTokenError as Error\n__all__ = ["Error"]',
        'from .foundation import AccessTokenError as Error\n__all__ = []\n__all__.append("Error")',
        "import app.foundation as support\n_private = support.AccessTokenError\nError = _private",
    ],
)
def test_file_cannot_explicitly_export_foreign_vocabulary(tmp_path: Path, forward: str) -> None:
    root = tree(tmp_path, FILES | {"app/connectivity.py": forward + "\n"})
    result = lint_architecture(extract(root, tach=TACH), scope="app.connectivity")
    assert isinstance(result, list)
    assert any(
        v.rule == "public-surfaces" and v.src == "app.connectivity" and v.tgt == "app.foundation"
        for v in result
    )


@pytest.mark.parametrize(
    "caller",
    [
        "from app.connectivity import Error",
        "from app import connectivity as c\nerror = c.Error",
    ],
)
def test_caller_cannot_import_foreign_symbol_through_file(tmp_path: Path, caller: str) -> None:
    root = tree(
        tmp_path,
        FILES
        | {
            "app/connectivity.py": (
                "from .foundation import AccessTokenError as Error\ndef check(): return Error()\n"
            ),
            "app/_cli/check_connectivity.py": caller,
        },
    )
    result = lint_architecture(extract(root, tach=TACH), scope="app.connectivity")
    assert isinstance(result, list)
    assert any(
        v.rule == "public-surfaces"
        and v.src == "app._cli.check_connectivity"
        and "app.foundation.AccessTokenError" in v.reason
        for v in result
    )


def test_locally_defined_name_can_shadow_an_import(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        FILES
        | {
            "app/connectivity.py": (
                'from app.shared import Status as check\ndef check(): pass\n__all__ = ["check"]\n'
            )
        },
    )
    assert isinstance(establish_ownership_tree(extract(root, tach=TACH)), OwnershipTree)


def test_module_import_does_not_select_same_named_symbol(tmp_path: Path) -> None:
    root = tree(
        tmp_path,
        FILES
        | {
            "app/connectivity.py": (
                "from app.shared import Status as connectivity\ndef check(): pass\n"
            ),
            "app/_cli/check_connectivity.py": (
                "from app import connectivity\nrun = connectivity.check\n"
            ),
        },
    )
    assert isinstance(establish_ownership_tree(extract(root, tach=TACH)), OwnershipTree)
