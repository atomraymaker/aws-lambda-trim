"""Dependency graph traversal for first-party bundle selection."""

from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
import sys
from threading import Lock

from lambdatrim.imports import extract_import_references_from_file, root_module
from lambdatrim.module_resolver import (
    module_name_from_path,
    parent_init_files,
    resolve_module_to_file,
)


@dataclass
class FirstPartyAnalysisCache:
    """Thread-safe lazy cache shared by handler graph walks in one run."""

    project_root: Path
    module_to_file: dict[str, Path | None] = field(default_factory=dict)
    resolving_modules: dict[str, Future[Path | None]] = field(default_factory=dict)
    imports_by_file: dict[Path, Future[set[str]]] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)

    def resolve(self, module: str) -> Path | None:
        owner = False
        with self.lock:
            if module in self.module_to_file:
                return self.module_to_file[module]
            future = self.resolving_modules.get(module)
            if future is None:
                future = Future()
                self.resolving_modules[module] = future
                owner = True
        if owner:
            try:
                resolved = resolve_module_to_file(module, self.project_root)
                with self.lock:
                    self.module_to_file[module] = resolved
                future.set_result(resolved)
            except BaseException as exc:
                future.set_exception(exc)
                raise
        return future.result()

    def imports(self, path: Path) -> set[str]:
        owner = False
        with self.lock:
            future = self.imports_by_file.get(path)
            if future is None:
                future = Future()
                self.imports_by_file[path] = future
                owner = True
        if owner:
            try:
                future.set_result(imported_modules_for_path(path, self.project_root))
            except BaseException as exc:
                future.set_exception(exc)
                raise
        return set(future.result())


def resolve_relative_import_base_module(
    current_module: str,
    level: int,
    module: str | None,
    is_package: bool = False,
) -> str | None:
    """Resolve the absolute module base for a relative import reference."""

    if level <= 0:
        return module

    module_parts = current_module.split(".")
    if is_package:
        current_package_parts = list(module_parts)
    elif len(module_parts) == 1:
        current_package_parts = []
    else:
        current_package_parts = module_parts[:-1]

    parent_hops = level - 1
    if parent_hops > len(current_package_parts):
        return None

    base_parts = current_package_parts[: len(current_package_parts) - parent_hops]
    if module:
        base_parts.extend(module.split("."))
    if not base_parts:
        return None
    return ".".join(base_parts)


def imported_module_candidates(
    current_module: str,
    level: int,
    module: str | None,
    imported_names: tuple[str, ...],
    is_package: bool = False,
) -> list[str]:
    """Return candidate absolute modules implied by an import statement."""

    base = resolve_relative_import_base_module(
        current_module,
        level,
        module,
        is_package=is_package,
    )
    if base is None:
        return []

    candidates: list[str] = [base]
    for imported_name in imported_names:
        if imported_name == "*":
            continue
        candidates.append(f"{base}.{imported_name}")

    unique_candidates: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        unique_candidates.append(candidate)

    return unique_candidates


def collect_reachable_first_party_files(
    entrypoint_module: str,
    entrypoint_file: Path,
    project_root: Path,
    extra_modules: set[str] | None = None,
    analysis_cache: FirstPartyAnalysisCache | None = None,
) -> tuple[set[Path], set[str]]:
    """Walk imports from the entrypoint and collect files plus third-party roots."""

    project_root = project_root.resolve()
    entrypoint_file = entrypoint_file.resolve()
    cache = analysis_cache or build_first_party_analysis_cache(project_root)
    if cache.project_root != project_root:
        raise ValueError("Analysis cache belongs to a different project root.")
    if cache.resolve(entrypoint_module) is None:
        raise ValueError(f"Entrypoint module {entrypoint_module!r} does not resolve locally.")

    selected_files: set[Path] = set()
    third_party_roots: set[str] = set()

    to_visit: list[Path] = [entrypoint_file]
    for module in sorted(extra_modules or set()):
        resolved = resolve_module_to_file_with_cache(module, project_root, cache)
        if resolved is None or not _is_runtime_project_file(resolved, project_root):
            continue

        to_visit.append(resolved)

    while to_visit:
        current_file = to_visit.pop()
        if current_file in selected_files:
            continue

        selected_files.add(current_file)

        imported_modules = imported_modules_from_file(current_file, project_root, cache)

        first_party_roots: set[str] = set()
        unresolved_roots: set[str] = set()
        for module in imported_modules:
            root = root_module(module)
            if cache.resolve(module) is not None:
                first_party_roots.add(root)
            elif root not in sys.stdlib_module_names:
                unresolved_roots.add(root)
        third_party_roots.update(unresolved_roots - first_party_roots)

        for module in sorted(imported_modules):
            resolved = resolve_module_to_file_with_cache(module, project_root, cache)
            if (
                resolved is None
                or resolved in selected_files
                or not _is_runtime_project_file(resolved, project_root)
            ):
                continue
            to_visit.append(resolved)

    files_to_copy = set(selected_files)
    for module_path in selected_files:
        files_to_copy.update(parent_init_files(module_path, project_root))

    return files_to_copy, third_party_roots


def build_first_party_analysis_cache(
    project_root: Path,
) -> FirstPartyAnalysisCache:
    """Create an empty shared cache; files are parsed only when reachable."""
    return FirstPartyAnalysisCache(project_root=project_root.resolve())


def resolve_module_to_file_with_cache(
    module: str,
    project_root: Path,
    cache: FirstPartyAnalysisCache,
) -> Path | None:
    """Resolve and memoize a local module path, including misses."""
    if cache.project_root != project_root:
        raise ValueError("Analysis cache belongs to a different project root.")
    return cache.resolve(module)


def imported_modules_from_file(
    current_file: Path,
    project_root: Path,
    cache: FirstPartyAnalysisCache,
) -> set[str]:
    """Get absolute imported module candidates for a source file."""

    if cache.project_root != project_root:
        raise ValueError("Analysis cache belongs to a different project root.")
    return cache.imports(current_file)


def imported_modules_for_path(current_file: Path, project_root: Path) -> set[str]:
    imported_modules: set[str] = set()
    current_module = module_name_from_path(current_file, project_root)
    is_package = current_file.name == "__init__.py"
    for ref in extract_import_references_from_file(current_file):
        if ref.module is None and ref.level == 0:
            continue

        for candidate in imported_module_candidates(
            current_module=current_module,
            level=ref.level,
            module=ref.module,
            imported_names=ref.imported_names,
            is_package=is_package,
        ):
            imported_modules.add(candidate)

    return imported_modules


def _is_runtime_project_file(path: Path, project_root: Path) -> bool:
    try:
        relative = path.relative_to(project_root)
    except ValueError:
        return False

    if path.suffix != ".py" or not relative.parts:
        return False

    excluded_roots = {"tests", "build", "dist", "venv", ".venv"}
    if relative.parts[0] in excluded_roots:
        return False

    for part in relative.parts:
        if part.startswith(".") or part == "__pycache__":
            return False

    return True
