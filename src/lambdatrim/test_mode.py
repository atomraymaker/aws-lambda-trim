"""Helpers for selecting and copying handler-relevant project tests."""

import shutil
from pathlib import Path

from lambdatrim.graph import imported_module_candidates
from lambdatrim.imports import (
    classify_roots,
    extract_import_references_from_file,
    extract_imports_from_file,
)
from lambdatrim.module_resolver import (
    module_name_from_path,
    parent_init_files,
    resolve_module_to_file,
)


def module_names_from_files(
    files: set[Path],
    project_root: Path,
) -> set[str]:
    """Convert selected source files to importable module names."""

    modules: set[str] = set()

    for file_path in files:
        if file_path.name == "__init__.py":
            continue
        relative = file_path.relative_to(project_root)
        if not relative.parts or relative.parts[0] == "tests":
            continue
        modules.add(module_name_from_path(file_path, project_root))

    return modules


def test_file_is_relevant(test_file: Path, selected_modules: set[str]) -> bool:
    """Return True when a test imports a selected runtime module lineage."""

    if not selected_modules:
        return False

    source_tests = next(
        (parent for parent in test_file.parents if parent.name == "tests"),
        test_file.parent,
    )
    for imported_module in _test_import_closure(test_file, source_tests):
        for selected_module in selected_modules:
            if modules_are_related(imported_module, selected_module):
                return True

    return False


def _imports_are_relevant(
    imported_modules: set[str],
    selected_modules: set[str],
) -> bool:
    if not selected_modules:
        return False

    for imported_module in imported_modules:
        for selected_module in selected_modules:
            if modules_are_related(imported_module, selected_module):
                return True

    return False


def copy_relevant_tests(
    project_root: Path,
    build_target: Path,
    selected_modules: set[str],
    test_imports_index: dict[Path, set[str]] | None = None,
) -> Path | None:
    """Copy tests related to selected modules into the build target."""

    source_tests = project_root / "tests"
    if not source_tests.is_dir():
        return None

    if test_imports_index is None:
        relevant_tests = [
            path
            for path in sorted(source_tests.rglob("test*.py"))
            if test_file_is_relevant(path, selected_modules)
        ]
    else:
        relevant_tests = [
            path
            for path, imported_modules in sorted(
                test_imports_index.items(),
                key=lambda item: str(item[0]),
            )
            if _imports_are_relevant(imported_modules, selected_modules)
        ]
    if not relevant_tests:
        return None

    destination_tests = build_target / "tests"

    for source_test in relevant_tests:
        destination = destination_tests / source_test.relative_to(source_tests)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_test, destination)

    for init_file in _required_parent_init_files(relevant_tests, source_tests):
        destination = destination_tests / init_file.relative_to(source_tests)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(init_file, destination)

    source_fixtures = source_tests / "fixtures"
    if source_fixtures.is_dir():
        shutil.copytree(
            source_fixtures,
            destination_tests / "fixtures",
            dirs_exist_ok=True,
        )

    support_entries = list(relevant_tests)
    for conftest in _required_conftest_files(relevant_tests, source_tests):
        destination = destination_tests / conftest.relative_to(source_tests)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(conftest, destination)
        support_entries.append(conftest)
    _copy_test_support_modules(support_entries, source_tests, destination_tests)
    return destination_tests


def build_test_imports_index(project_root: Path) -> dict[Path, set[str]]:
    """Precompute imports for all `tests/**/test*.py` files."""

    source_tests = project_root / "tests"
    if not source_tests.is_dir():
        return {}

    return {
        path: _test_import_closure(path, source_tests)
        for path in sorted(source_tests.rglob("test*.py"))
    }


def _test_import_closure(test_file: Path, source_tests: Path) -> set[str]:
    """Collect imports from a test and its local helper modules."""
    imported_modules: set[str] = set()
    pending = [test_file]
    visited: set[Path] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        current_module = module_name_from_path(current, source_tests)
        for ref in extract_import_references_from_file(current):
            candidates = imported_module_candidates(
                current_module,
                ref.level,
                ref.module,
                ref.imported_names,
                is_package=current.name == "__init__.py",
            )
            for candidate in candidates:
                imported_modules.add(candidate)
                helper = resolve_module_to_file(
                    candidate.removeprefix("tests."),
                    source_tests,
                )
                if helper is not None and helper not in visited:
                    pending.append(helper)
    return imported_modules


def modules_are_related(imported_module: str, selected_module: str) -> bool:
    """Return True when imported and selected modules overlap by ancestry."""

    return (
        imported_module == selected_module
        or imported_module.startswith(f"{selected_module}.")
        or selected_module.startswith(f"{imported_module}.")
    )


def _required_parent_init_files(
    test_files: list[Path], source_tests: Path
) -> list[Path]:
    """Collect package ``__init__.py`` files needed for copied test imports."""

    init_files: set[Path] = set()

    for test_file in test_files:
        current = test_file.parent
        while True:
            init_file = current / "__init__.py"
            if init_file.exists():
                init_files.add(init_file)
            if current == source_tests:
                break
            current = current.parent

    return sorted(init_files)


def _required_conftest_files(
    test_files: list[Path],
    source_tests: Path,
) -> list[Path]:
    """Collect pytest conftest files along paths to selected tests."""
    conftest_files: set[Path] = set()
    for test_file in test_files:
        current = test_file.parent
        while True:
            conftest = current / "conftest.py"
            if conftest.is_file():
                conftest_files.add(conftest)
            if current == source_tests:
                break
            current = current.parent
    return sorted(conftest_files)


def _copy_test_support_modules(
    test_files: list[Path],
    source_tests: Path,
    destination_tests: Path,
) -> None:
    """Copy local helper modules imported by selected tests and helpers."""
    pending = list(test_files)
    copied: set[Path] = set(test_files)
    while pending:
        current = pending.pop()
        current_module = module_name_from_path(current, source_tests)
        is_package = current.name == "__init__.py"
        for ref in extract_import_references_from_file(current):
            candidates = imported_module_candidates(
                current_module,
                ref.level,
                ref.module,
                ref.imported_names,
                is_package=is_package,
            )
            for candidate in candidates:
                normalized = candidate.removeprefix("tests.")
                helper = resolve_module_to_file(normalized, source_tests)
                if helper is None or helper in copied:
                    continue
                copied.add(helper)
                pending.append(helper)
                destination = destination_tests / helper.relative_to(source_tests)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(helper, destination)
                for init_file in parent_init_files(helper, source_tests):
                    init_destination = destination_tests / init_file.relative_to(source_tests)
                    init_destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(init_file, init_destination)


def collect_third_party_roots_from_tests(
    tests_dir: Path,
    project_root: Path,
) -> set[str]:
    """Extract third-party import roots referenced by copied tests."""

    third_party_roots: set[str] = set()

    for path in sorted(tests_dir.rglob("*.py")):
        modules = extract_imports_from_file(path)
        _, _, third_party = classify_roots(modules, project_root)
        third_party_roots.update(third_party)

    return third_party_roots
