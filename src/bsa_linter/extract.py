"""Use Tach for file dependencies and Python AST for policy-specific details."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import tomllib
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Protocol, cast

from bsa_linter.architecture import (
    Architecture,
    ImportEdge,
    Violation,
    is_file_capability,
    is_test,
    parent,
    under,
)
from bsa_linter.roles import infer_architecture

EXCLUDE = {".venv", ".git", "__pycache__", ".pytest_cache", ".ruff_cache", ".uv-cache", ".lake"}
DYNAMIC = {"__import__", "exec", "eval", "builtins.__import__", "builtins.exec", "builtins.eval"}


def _allow_type_checking_imports(root: Path) -> bool:
    path = root / "pyproject.toml"
    if not path.exists():
        return False
    with path.open("rb") as source:
        tool = tomllib.load(source).get("tool", {})
    if not isinstance(tool, dict):
        raise ValueError(f"{path}: tool must be a table")
    raw_config = cast(dict[str, object], tool).get("bsa", {})
    if not isinstance(raw_config, dict):
        raise ValueError(f"{path}: tool.bsa must be a table")
    config = cast(dict[str, object], raw_config)
    unknown = config.keys() - {"allow-type-checking-imports"}
    if unknown:
        raise ValueError(f"{path}: unknown tool.bsa settings: {', '.join(sorted(unknown))}")
    value = config.get("allow-type-checking-imports", False)
    if not isinstance(value, bool):
        raise ValueError(f"{path}: tool.bsa.allow-type-checking-imports must be a boolean")
    return value


def _type_checking_imports(tree: ast.Module) -> set[int]:
    """Recognize direct typing guards without evaluating arbitrary conditions.

    Be conservative about rebinding: an imported guard name must have exactly
    one binding anywhere in the source. Imports remain ordinary graph edges.
    """
    bindings: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id] += 1
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and isinstance(node.value, ast.Name)
        ):
            bindings[node.value.id] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[node.name] += 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bindings[alias.asname or alias.name.split(".")[0]] += 1
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            bindings[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bindings[node.rest] += 1

    guards: set[str] = set()
    imports: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name == "typing" and bindings[name] == 1:
                    guards.add(f"{name}.TYPE_CHECKING")
        elif isinstance(node, ast.ImportFrom) and node.module == "typing" and not node.level:
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name == "TYPE_CHECKING" and bindings[name] == 1:
                    guards.add(name)
        elif isinstance(node, ast.If) and attribute_name(node.test) in guards:
            imports.update(
                id(child) for child in node.body if isinstance(child, (ast.Import, ast.ImportFrom))
            )
    return imports


class IssueReporter(Protocol):
    def __call__(self, rule: str, module: str, reason: str, line: int = 1) -> None: ...


def module_name(path: Path) -> str:
    parts = list(path.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def attribute_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = attribute_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _tach_map(root: Path, tach: str) -> dict[str, list[str]]:
    result = subprocess.run(
        [tach, "map", "--output", "-"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    if result.returncode:
        raise ValueError(f"Tach map failed: {result.stderr.strip() or result.stdout.strip()}")
    try:
        raw_graph: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Tach map returned invalid JSON: {exc}") from exc
    if not isinstance(raw_graph, dict):
        raise ValueError("Tach map returned an invalid file dependency graph")
    graph: dict[str, list[str]] = {}
    for source, targets in cast(dict[object, object], raw_graph).items():
        if not isinstance(source, str) or not isinstance(targets, list):
            raise ValueError("Tach map returned an invalid file dependency graph")
        validated: list[str] = []
        for target in cast(list[object], targets):
            if not isinstance(target, str):
                raise ValueError("Tach map returned an invalid file dependency graph")
            validated.append(target)
        graph[source] = validated
    return graph


def _literal_export_names(value: ast.expr) -> dict[str, int]:
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        return _literal_export_names(value.left) | _literal_export_names(value.right)
    if isinstance(value, (ast.List, ast.Tuple)):
        return {
            item.value: item.lineno
            for item in value.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }
    return {}


def _file_surface(
    module: str,
    tree: ast.Module,
    path: Path,
    modules: set[str],
    origins: dict[ast.alias, str],
    imported_names: dict[str, str],
) -> list[ImportEdge]:
    """Track local imports separately from definitions owned by a single-file capability."""
    namespace = parent(module)
    declared: dict[str, int] = {}
    listed: dict[str, int] | None = None

    def bind(name: str, origin: str | None, line: int, *, exported: bool = False) -> None:
        declared.pop(name, None)
        if origin and under(namespace, origin) and not under(module, origin):
            imported_names[name] = origin
            if exported and not name.startswith("_"):
                declared[name] = line
        else:
            imported_names.pop(name, None)

    # Include recognized type-only imports. A function or class owns its inner bindings.
    for stmt in tree.body:
        for child in stmt.body if isinstance(stmt, ast.If) else [stmt]:
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    if alias in origins:
                        name = alias.asname or alias.name.split(".")[0]
                        bind(
                            name, origins[alias], child.lineno, exported=alias.asname == alias.name
                        )
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            bind(stmt.name, None, stmt.lineno)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and stmt.value:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            dotted = attribute_name(stmt.value)
            first, _, tail = (dotted or "").partition(".")
            origin = imported_names.get(first)
            if origin and tail:
                origin = f"{origin}.{tail}"
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id == "__all__":
                    names = _literal_export_names(stmt.value)
                    listed = (listed or {}) | names if isinstance(stmt, ast.AugAssign) else names
                elif not isinstance(stmt, ast.AugAssign):
                    bind(target.id, origin, stmt.lineno, exported=True)
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and listed is not None:
            call = stmt.value
            if len(call.args) == 1:
                arg = call.args[0]
                method = attribute_name(call.func)
                if method == "__all__.extend":
                    listed.update(_literal_export_names(arg))
                elif (
                    method == "__all__.append"
                    and isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                ):
                    listed[arg.value] = arg.lineno
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if target.id == "__all__":
                        listed = None
                    bind(target.id, None, stmt.lineno)

    edges: list[ImportEdge] = []
    for name, line in (declared if listed is None else listed).items():
        if origin := imported_names.get(name):
            target = origin
            while target not in modules:
                target = parent(target)
            edges.append(ImportEdge(module, target, file=str(path), line=line, reexport=name))
    return edges


def _imports_for_tree(
    module: str,
    path: Path,
    tree: ast.Module,
    modules: set[str],
    issue: IssueReporter,
    *,
    allow_type_checking_imports: bool = False,
    imported_names: dict[str, str] | None = None,
) -> list[ImportEdge]:
    found: list[ImportEdge] = []
    top_imports = {id(node) for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))}
    if allow_type_checking_imports:
        top_imports.update(_type_checking_imports(tree))
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    bindings: dict[str, str] = {}
    origins: dict[ast.alias, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if id(node) not in top_imports:
            issue("explicit-imports", module, "Import is not at module scope", node.lineno)
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(ImportEdge(module, alias.name, file=str(path), line=node.lineno))
                origin = alias.name if alias.asname else alias.name.split(".")[0]
                bindings[alias.asname or alias.name.split(".")[0]] = origin
                origins[alias] = origin
        else:
            try:
                target = (
                    importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                    if node.level
                    else node.module or ""
                )
            except (ValueError, ImportError):
                issue("explicit-imports", module, "Unresolvable relative import", node.lineno)
                continue
            for alias in node.names:
                if alias.name == "*":
                    issue(
                        "explicit-imports",
                        module,
                        "Wildcard import hides supported symbols",
                        node.lineno,
                    )
                    continue
                candidate = f"{target}.{alias.name}"
                found.append(
                    ImportEdge(
                        module,
                        candidate if candidate in modules else target,
                        None if candidate in modules else alias.name,
                        str(path),
                        node.lineno,
                    )
                )
                bindings[alias.asname or alias.name] = candidate
                origins[alias] = candidate

    class References(ast.NodeVisitor):
        """Resolve direct references and simple aliases without executing source."""

        def __init__(self) -> None:
            self.bindings: dict[str, str | None] = dict(bindings)
            self.local_modules = sorted(modules, key=len, reverse=True)

        def expand(self, node: ast.AST) -> str | None:
            name = attribute_name(node)
            if not name:
                return None
            first, _, tail = name.partition(".")
            resolved = self.bindings.get(first, first)
            return resolved + (f".{tail}" if tail else "") if resolved is not None else None

        def record(self, node: ast.expr, *, dependency: bool = True) -> None:
            expanded = self.expand(node)
            if not expanded:
                return
            if (
                expanded.startswith(("importlib.", "sys.modules", "sys.path"))
                or expanded in DYNAMIC
            ):
                issue(
                    "explicit-imports",
                    module,
                    f"Unsupported dynamic dependency mechanism: {expanded}",
                    node.lineno,
                )
            if not dependency or expanded == module:
                return
            if expanded in modules:
                # A qualified module reference has the same target as an explicit import.
                found.append(ImportEdge(module, expanded, file=str(path), line=node.lineno))
                return
            for target in self.local_modules:
                if target != module and expanded.startswith(f"{target}."):
                    symbol = expanded[len(target) + 1 :].partition(".")[0]
                    found.append(ImportEdge(module, target, symbol, str(path), node.lineno))
                    break

        def visit_Name(self, node: ast.Name) -> None:
            if isinstance(node.ctx, ast.Load):
                # Taking a reference to a dynamic loader already makes it unauditable,
                # including when the reference is later stored in a container or passed on.
                self.record(node, dependency=False)

        def visit_Attribute(self, node: ast.Attribute) -> None:
            self.record(node)
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            self.record(node.func)
            self.generic_visit(node)

        def bind(self, target: ast.AST, value: ast.AST | None) -> None:
            if isinstance(target, ast.Name):
                expanded = self.expand(value) if value is not None else None
                if expanded:
                    self.bindings[target.id] = expanded
                else:
                    self.bindings[target.id] = None
            else:
                self.visit(target)

        def visit_Assign(self, node: ast.Assign) -> None:
            self.visit(node.value)
            for target in node.targets:
                self.bind(target, node.value)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            self.visit(node.annotation)
            if node.value is not None:
                self.visit(node.value)
            self.bind(node.target, node.value)

        def shadow_arguments(self, args: ast.arguments) -> None:
            arguments = args.posonlyargs + args.args + args.kwonlyargs
            if args.vararg:
                arguments.append(args.vararg)
            if args.kwarg:
                arguments.append(args.kwarg)
            for argument in arguments:
                self.bindings[argument.arg] = None

        def function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            for decorator in node.decorator_list:
                self.visit(decorator)
            self.visit(node.args)
            if node.returns is not None:
                self.visit(node.returns)
            outer = self.bindings
            self.bindings = dict(outer)
            self.shadow_arguments(node.args)
            for statement in node.body:
                self.visit(statement)
            self.bindings = outer
            self.bindings[node.name] = None

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.function(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.function(node)

        def visit_Lambda(self, node: ast.Lambda) -> None:
            self.visit(node.args)
            outer = self.bindings
            self.bindings = dict(outer)
            self.shadow_arguments(node.args)
            self.visit(node.body)
            self.bindings = outer

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            for expression in [*node.bases, *node.decorator_list, *node.keywords]:
                self.visit(expression)
            outer = self.bindings
            self.bindings = dict(outer)
            for statement in node.body:
                self.visit(statement)
            self.bindings = outer
            self.bindings[node.name] = None

    References().visit(tree)
    if imported_names is not None:
        found.extend(_file_surface(module, tree, path, modules, origins, imported_names))
    return found


def extract(root: Path, *, tach: str = "tach") -> Architecture:
    root = root.resolve()
    allow_type_checking_imports = _allow_type_checking_imports(root)
    paths: dict[str, Path] = {}
    trees: dict[str, ast.Module] = {}
    issues: list[Violation] = []

    def issue(rule: str, module: str, reason: str, line: int = 1) -> None:
        finding = Violation(
            rule, module, module, reason, str(paths[module]) if module in paths else "", line
        )
        if finding not in issues:
            issues.append(finding)

    # rglob does not descend into directory symlinks. Reject them explicitly so
    # an entire hidden source owner cannot disappear from an otherwise valid tree.
    for directory in sorted(root.rglob("*")):
        relative = directory.relative_to(root)
        if any(part in EXCLUDE for part in relative.parts):
            continue
        if directory.is_symlink() and directory.is_dir():
            module = ".".join(relative.parts)
            issues.append(
                Violation(
                    "ownership",
                    module,
                    module,
                    "Source directory symlinks are outside this auditable profile",
                    str(relative),
                    1,
                )
            )

    for file in sorted(root.rglob("*.py")):
        relative = file.relative_to(root)
        if any(part in EXCLUDE for part in relative.parts):
            continue
        module = module_name(relative)
        if module in paths:
            issue("python-layout", module, f"{paths[module]} and {relative} both define {module}")
            continue
        paths[module] = relative
        if file.is_symlink():
            issue("ownership", module, "Source symlinks are outside this auditable profile")
            continue
        try:
            trees[module] = ast.parse(file.read_text(), filename=str(relative))
        except (OSError, SyntaxError, UnicodeError) as exc:
            issue("ownership", module, f"Cannot parse source: {exc}")
    modules = set(trees)
    packages = {
        module
        for module, path in paths.items()
        if module in modules and path.name == "__init__.py" and not is_test(module)
    }
    architecture = infer_architecture(modules, packages)
    for directory in {
        ancestor for path in paths.values() for ancestor in path.parents if ancestor != Path(".")
    }:
        if directory / "__init__.py" not in paths.values() and not (
            directory == Path("tests") and (root / directory / "__init__.py").is_file()
        ):
            issue(
                "python-layout",
                str(directory).replace("/", "."),
                "Package directory lacks __init__.py",
            )
    candidates: list[ImportEdge] = []
    imported_names: dict[str, dict[str, str]] = {}
    for module, tree in trees.items():
        path = paths[module]
        candidates.extend(
            _imports_for_tree(
                module,
                path,
                tree,
                modules,
                issue,
                allow_type_checking_imports=allow_type_checking_imports,
                imported_names=imported_names.setdefault(module, {})
                if is_file_capability(architecture, module)
                else None,
            )
        )
    tach_graph = _tach_map(root, tach)
    file_to_module = {str(path): module for module, path in paths.items() if module in modules}
    dependencies = {
        (file_to_module[src], file_to_module[tgt])
        for src, tgts in tach_graph.items()
        for tgt in tgts
        if src in file_to_module and tgt in file_to_module
    }
    # Tach sometimes treats an imported class as a path or stops at an alias's
    # package. The AST supplies precise imports; a Tach-only edge needs an AST
    # import of the same module or one of its ancestors. This prevents literal
    # module names in source-checking tools from becoming synthetic imports.
    imports = list(candidates)
    seen = {(edge.src, edge.tgt, edge.symbol, edge.line) for edge in imports}
    for src, tgt in sorted(dependencies):
        if not any(edge.src == src and edge.tgt == tgt for edge in imports):
            evidence = next(
                (
                    edge
                    for edge in candidates
                    if edge.src == src and (edge.tgt == tgt or tgt.startswith(f"{edge.tgt}."))
                ),
                None,
            )
            if evidence is None:
                continue
            edge = ImportEdge(src, tgt, file=evidence.file, line=evidence.line)
            key = (edge.src, edge.tgt, edge.symbol, edge.line)
            if key not in seen:
                imports.append(edge)
                seen.add(key)
    return replace(
        architecture,
        files={m: str(p) for m, p in paths.items() if m in modules},
        imports=tuple(dict.fromkeys(imports)),
        imported_names=imported_names,
        issues=tuple(issues),
    )
