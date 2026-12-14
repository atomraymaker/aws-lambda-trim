"""Copy installed runtime distributions from the active Python environment."""

from importlib import metadata, util
from pathlib import Path
import shutil
import sys

from packaging.requirements import Requirement


def copy_dependencies(
    roots: set[str], output: Path, boto_services: set[str] | None = None
) -> None:
    """Copy the installed distributions that provide roots and their requirements."""
    package_map = metadata.packages_distributions()
    distributions: set[str] = set()

    for root in sorted(roots):
        try:
            spec = util.find_spec(root)
        except (ImportError, ModuleNotFoundError, ValueError):
            spec = None
        if spec is None:
            raise ValueError(
                f"Dependency {root!r} is not importable in the active Python "
                f"environment ({Path(sys.executable)})."
            )

        names = package_map.get(root, [])
        if not names:
            if spec.origin in {"built-in", "frozen"}:
                continue
            raise ValueError(
                f"Cannot identify an installed distribution for dependency {root!r}."
            )
        if spec.origin not in {None, "built-in", "frozen"}:
            origin = Path(spec.origin).resolve()
            distribution_files = {
                Path(dist.locate_file(item)).resolve()
                for name in names
                for dist in [metadata.distribution(name)]
                for item in (dist.files or [])
            }
            if origin not in distribution_files:
                raise ValueError(
                    f"Dependency {root!r} is available but its installed files cannot "
                    "be copied. Editable installs are not supported."
                )
        distributions.update(name.lower().replace("_", "-") for name in names)

    copied: set[str] = set()
    while distributions:
        canonical_name = distributions.pop()
        if canonical_name in copied:
            continue
        try:
            dist = metadata.distribution(canonical_name)
        except metadata.PackageNotFoundError as exc:
            raise ValueError(
                f"Distribution {canonical_name!r} is missing from the active environment."
            ) from exc
        copied.add(canonical_name)
        _copy_distribution_files(dist, output)
        for raw_requirement in dist.requires or []:
            requirement = Requirement(raw_requirement)
            if requirement.marker is None or requirement.marker.evaluate():
                try:
                    dependency = metadata.distribution(requirement.name)
                except metadata.PackageNotFoundError as exc:
                    raise ValueError(
                        f"Installed dependency {dist.metadata['Name']!r} requires "
                        f"{requirement}, which is missing from the active environment."
                    ) from exc
                distributions.add(
                    dependency.metadata["Name"].lower().replace("_", "-")
                )
    if boto_services is not None:
        _trim_boto_data(output, boto_services)


def _trim_boto_data(output: Path, services: set[str]) -> None:
    """Remove service-specific botocore and boto3 models not selected."""
    for package in ("botocore", "boto3"):
        data_root = output / package / "data"
        if not data_root.is_dir():
            continue
        for service_dir in data_root.iterdir():
            if (
                service_dir.is_dir()
                and not service_dir.name.startswith("_")
                and service_dir.name.lower() not in services
            ):
                shutil.rmtree(service_dir)


def _copy_distribution_files(dist: metadata.Distribution, output: Path) -> None:
    """Copy a distribution's files while keeping their site-packages paths."""
    for item in sorted(dist.files or [], key=str):
        relative = Path(str(item))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        source = Path(dist.locate_file(item))
        if source.is_file():
            destination = output / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
