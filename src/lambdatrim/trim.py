"""Handler graph analysis and deterministic output copying."""

from dataclasses import dataclass
from pathlib import Path
import shutil

from lambdatrim.boto import find_boto_services
from lambdatrim.dependencies import copy_dependencies
from lambdatrim.graph import (
    FirstPartyAnalysisCache,
    collect_reachable_first_party_files,
)
from lambdatrim.module_resolver import module_name_from_path, resolve_module_to_file


@dataclass(frozen=True)
class HandlerPlan:
    """Files and external roots selected for one handler."""

    source_root: Path
    files: set[Path]
    dependency_roots: set[str]
    boto_services: set[str]
    boto_dynamic: bool


def analyze_handler(
    handler: Path,
    project_root: Path,
    analysis_cache: FirstPartyAnalysisCache | None = None,
    include_modules: set[str] | None = None,
) -> HandlerPlan:
    """Analyze one handler and its explicit module includes."""
    handler = handler.resolve()
    project_root = project_root.resolve()
    if not handler.is_file() or handler.suffix != ".py":
        raise ValueError(f"Handler must be an existing Python file: {handler}")
    try:
        handler.relative_to(project_root)
    except ValueError as exc:
        raise ValueError(f"Handler must be inside the project directory: {handler}") from exc

    src_root = project_root / "src"
    source_root = (
        src_root.resolve()
        if src_root.is_dir() and handler.is_relative_to(src_root)
        else project_root
    )
    module = module_name_from_path(handler, source_root)
    files, dependency_roots = collect_reachable_first_party_files(
        entrypoint_module=module,
        entrypoint_file=handler,
        project_root=source_root,
        extra_modules=include_modules,
        analysis_cache=analysis_cache,
    )
    for included in include_modules or set():
        if resolve_module_to_file(included, source_root) is None:
            dependency_roots.add(included.split(".", 1)[0])
    boto_services, boto_dynamic = find_boto_services(
        files,
        boto_available=bool(dependency_roots.intersection({"boto3", "botocore"})),
    )
    return HandlerPlan(source_root, files, dependency_roots, boto_services, boto_dynamic)


def copy_plan(
    plan: HandlerPlan,
    output: Path,
    project_root: Path,
    include_files: list[str] | None = None,
    trim_boto_data: bool = False,
    include_boto_services: set[str] | None = None,
) -> Path:
    """Copy planned project files, manual files, and installed dependencies."""
    output = output.resolve()
    project_root = project_root.resolve()
    if output == project_root:
        raise ValueError("Output cannot be the project root.")
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Output directory is not empty: {output}")
    if output.is_relative_to(plan.source_root) and output != plan.source_root:
        first_relative_part = output.relative_to(plan.source_root).parts[0]
        if first_relative_part not in {"build", "dist", ".build"}:
            raise ValueError(
                "When output is inside the source tree, place it under build/ or dist/."
            )

    output.mkdir(parents=True, exist_ok=True)
    for source in sorted(plan.files):
        relative = source.relative_to(plan.source_root)
        _copy_file(source, output / relative)

    for pattern in include_files or []:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError(f"Included file path must stay inside the project: {pattern}")
        matches = sorted(project_root.glob(pattern))
        if not matches:
            raise ValueError(f"Included file pattern matched nothing: {pattern}")
        sources = sorted(
            path
            for match in matches
            for path in ([match] if match.is_file() else match.rglob("*"))
            if path.is_file()
        )
        for source in sources:
            source = source.resolve()
            if not source.is_relative_to(project_root):
                raise ValueError(f"Included file resolves outside the project: {pattern}")
            relative = (
                source.relative_to(plan.source_root)
                if source.is_relative_to(plan.source_root)
                else source.relative_to(project_root)
            )
            _copy_file(source, output / relative)

    boto_services: set[str] | None = None
    if trim_boto_data:
        boto_services = plan.boto_services | (include_boto_services or set())
        if plan.boto_dynamic:
            raise ValueError(
                "Cannot trim boto3 data safely: a boto client/resource factory or "
                "service name could not be resolved. Disable trim_boto_data or "
                "make every service usage statically identifiable."
            )
        if (
            not boto_services
            and plan.dependency_roots.intersection({"boto3", "botocore"})
        ):
            raise ValueError(
                "Cannot trim boto3 data: no literal service usage was detected. "
                "Set include_boto_services or disable trim_boto_data."
            )
    copy_dependencies(plan.dependency_roots, output, boto_services)
    return output


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def trim_handler(
    handler: Path,
    output: Path,
    project_root: Path,
    analysis_cache: FirstPartyAnalysisCache | None = None,
    include_modules: set[str] | None = None,
    include_files: list[str] | None = None,
) -> Path:
    """Copy a handler's reachable source and installed dependencies to output."""
    handler = handler.resolve()
    project_root = project_root.resolve()
    output = output.resolve()
    if handler.is_relative_to(output):
        raise ValueError("Output cannot be the project root or a parent of the handler.")
    plan = analyze_handler(
        handler,
        project_root,
        analysis_cache=analysis_cache,
        include_modules=include_modules,
    )
    return copy_plan(plan, output, project_root, include_files)
