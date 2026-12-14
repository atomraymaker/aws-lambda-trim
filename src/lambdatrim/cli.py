"""Command-line interface."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import tomllib

from lambdatrim import __version__
from lambdatrim.graph import build_first_party_analysis_cache
from lambdatrim.pipeline import HandlerConfig, HandlerResult, run_handler
from lambdatrim.test_mode import build_test_imports_index


@dataclass(frozen=True)
class ProjectConfig:
    handlers: list[HandlerConfig]
    test_command: list[str] | None


def _string_list(value: object, key: str, handler_index: int | None = None) -> list[str]:
    prefix = f"handlers[{handler_index}]." if handler_index is not None else ""
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{prefix}{key} must be an array of strings.")
    return value


def _load_config(path: Path) -> ProjectConfig:
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    raw_handlers = data.get("handlers")
    if not isinstance(raw_handlers, list) or not raw_handlers:
        raise ValueError("Config must contain one or more [[handlers]] entries.")

    handlers: list[HandlerConfig] = []
    for index, item in enumerate(raw_handlers, start=1):
        if not isinstance(item, dict) or not isinstance(item.get("handler"), str):
            raise ValueError(f"handlers[{index}] needs a string handler path.")
        output = item.get("output")
        if output is not None and not isinstance(output, str):
            raise ValueError(f"handlers[{index}].output must be a string path.")
        handlers.append(
            HandlerConfig(
                handler=Path(item["handler"]),
                output=Path(output) if output else None,
                include_modules=set(
                    _string_list(item.get("include_modules", []), "include_modules", index)
                ),
                include_files=_string_list(
                    item.get("include_files", []), "include_files", index
                ),
                trim_boto_data=_boolean(
                    item.get("trim_boto_data", False), "trim_boto_data", index
                ),
                include_boto_services=set(
                    _string_list(
                        item.get("include_boto_services", []),
                        "include_boto_services",
                        index,
                    )
                ),
            )
        )

    test_command = data.get("test_command")
    if test_command is not None:
        test_command = _string_list(test_command, "test_command")
        if not test_command:
            raise ValueError("test_command cannot be empty.")
    return ProjectConfig(handlers, test_command)


def _boolean(value: object, key: str, handler_index: int) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"handlers[{handler_index}].{key} must be a boolean.")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lambda-trim",
        description="Build and/or test trimmed AWS Lambda packages from a project config.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("config", type=Path, help="TOML file listing Lambda handlers.")
    parser.add_argument(
        "--output",
        action="store_true",
        help="Write clean per-handler output folders configured in the TOML.",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Test each handler in a disposable trimmed copy.",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="With --output, also write deterministic sibling .zip files.",
    )
    parser.add_argument(
        "--jobs",
        default="auto",
        help="Parallel handlers: a positive integer or auto (default: auto).",
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=Path.cwd(),
        help="Project root for handler paths (default: current directory).",
    )
    args = parser.parse_args(argv)

    try:
        if not args.output and not args.test:
            raise ValueError("Choose at least one action: --output and/or --test.")
        if args.zip and not args.output:
            raise ValueError("--zip requires --output.")
        project_root = args.project_root.resolve()
        config_path = args.config
        if not config_path.is_absolute():
            config_path = project_root / config_path
        config = _load_config(config_path)
        if args.output:
            missing = [item.handler for item in config.handlers if item.output is None]
            if missing:
                raise ValueError(
                    "Every handler needs an output path when --output is selected: "
                    + ", ".join(map(str, missing))
                )
        if args.jobs == "auto":
            jobs = min(len(config.handlers), max(1, os.cpu_count() or 1))
        else:
            try:
                jobs = int(args.jobs)
            except ValueError as exc:
                raise ValueError("--jobs must be a positive integer or 'auto'.") from exc
            if jobs < 1:
                raise ValueError("--jobs must be a positive integer or 'auto'.")

        resolved_handlers = [
            HandlerConfig(
                handler=(
                    item.handler
                    if item.handler.is_absolute()
                    else project_root / item.handler
                ),
                output=(
                    item.output
                    if item.output is None or item.output.is_absolute()
                    else project_root / item.output
                ),
                include_modules=item.include_modules,
                include_files=item.include_files,
                trim_boto_data=item.trim_boto_data,
                include_boto_services=item.include_boto_services,
            )
            for item in config.handlers
        ]
        output_paths = [
            item.output.resolve()
            for item in resolved_handlers
            if args.output and item.output is not None
        ]
        if len(set(output_paths)) != len(output_paths):
            raise ValueError("Each handler must have a unique output path.")
        if args.zip:
            archive_paths = {path.with_suffix(".zip") for path in output_paths}
            if len(archive_paths) != len(output_paths):
                raise ValueError("Each handler must have a unique zip output path.")
        cache_roots = {
            _source_root(item.handler, project_root)
            for item in resolved_handlers
        }
        caches = {
            root: build_first_party_analysis_cache(root)
            for root in cache_roots
        }
        tests_index = build_test_imports_index(project_root) if args.test else None

        def run(item: HandlerConfig) -> HandlerResult:
            return run_handler(
                item,
                project_root=project_root,
                analysis_cache=caches[_source_root(item.handler, project_root)],
                output_enabled=args.output,
                test_enabled=args.test,
                zip_enabled=args.zip,
                test_imports_index=tests_index,
                test_command=config.test_command,
            )

        with ThreadPoolExecutor(max_workers=jobs) as executor:
            results = list(executor.map(run, resolved_handlers))
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"lambda-trim: error: {exc}", file=sys.stderr)
        return 1

    for item, result in zip(resolved_handlers, results):
        if result.test_output:
            print(f"Tests for {item.handler}:")
            print(result.test_output, end="" if result.test_output.endswith("\n") else "\n")
        for artifact in result.artifacts:
            print(artifact)
    return 0


def _source_root(handler: Path, project_root: Path) -> Path:
    src = project_root / "src"
    return (
        src.resolve()
        if src.is_dir() and handler.resolve().is_relative_to(src.resolve())
        else project_root
    )


if __name__ == "__main__":
    raise SystemExit(main())
