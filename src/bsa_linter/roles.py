"""Infer BSA roles from the Python source tree."""

from __future__ import annotations

from bsa_linter.architecture import (
    NOT_ANCHOR,
    Architecture,
    is_technical_bucket,
    leaf,
    parent,
    under,
)

ENTRY_NAMES = {"api", "cli", "worker", "server", "main", "application"}
ROUTE_NAMES = {"api_routes"}
SUPPORT_NAMES = {"foundation", "shared", "settings", "errors", "database"}
HTTP_SUPPORT_NAMES = {"api_support"}
COMPOSITION_NAMES = {"scope", "bootstrap"}
# Preserve the placement of capability surfaces, the legacy test adapter, and role aliases.
NON_CAPABILITY_FILES = (
    NOT_ANCHOR
    | ROUTE_NAMES
    | {
        "mcp_tools",
        "testing",
        "composition",
        "http_support",
        "routes",
        "http_routes",
    }
)


class SourceLayoutError(ValueError):
    """Candidate source cannot establish an application namespace."""


def infer_architecture(modules: set[str], packages: set[str]) -> Architecture:
    owner_packages = {
        package
        for package in packages
        if not any(part.startswith("_") for part in package.split("."))
    }
    roots = {package for package in owner_packages if "." not in package}
    if len(roots) != 1:
        raise SourceLayoutError("Source tree must contain exactly one application root package")
    namespace = roots.pop()
    root_modules = {module for module in modules if parent(module) == namespace}
    support = {m for m in root_modules if leaf(m) in SUPPORT_NAMES}
    http_support = {m for m in root_modules if leaf(m) in HTTP_SUPPORT_NAMES}
    composition = {m for m in root_modules if leaf(m) in COMPOSITION_NAMES}
    entries = {m for m in root_modules if leaf(m) in ENTRY_NAMES}
    excluded = support | http_support | composition
    boundaries = {
        package
        for package in owner_packages
        if package.startswith(f"{namespace}.")
        and not any(package == role or package.startswith(f"{role}.") for role in excluded)
    }
    boundaries.update(
        module
        for module in root_modules - packages - entries - excluded
        if not leaf(module).startswith("_")
        and leaf(module) not in NON_CAPABILITY_FILES
        and not is_technical_bucket(leaf(module))
    )

    def private_entry_modules(entry: str) -> frozenset[str]:
        package = f"{namespace}._{entry}"
        if f"{namespace}.{entry}" in entries - packages and package in packages:
            return frozenset(module for module in modules if under(package, module))
        return frozenset()

    api_entries = {f"{namespace}.api"} & entries
    routes = {
        module
        for module in modules
        if module.rsplit(".", 1)[-1] in ROUTE_NAMES and module.rpartition(".")[0] in boundaries
    }
    return Architecture(
        namespace=namespace,
        mcp_entries=frozenset({f"{namespace}.server"} & entries),
        mcp_tools=frozenset(
            module
            for module in modules - packages
            if module.rsplit(".", 1)[-1] == "mcp_tools" and module.rpartition(".")[0] in boundaries
        ),
        modules=frozenset(modules),
        packages=frozenset(owner_packages),
        boundaries=frozenset(boundaries),
        entries=frozenset(entries),
        cli_commands=private_entry_modules("cli"),
        worker_jobs=private_entry_modules("worker"),
        api_entries=frozenset(api_entries),
        routes=frozenset(routes),
        support=frozenset(support),
        http_support=frozenset(http_support),
        composition=frozenset(composition),
    )
