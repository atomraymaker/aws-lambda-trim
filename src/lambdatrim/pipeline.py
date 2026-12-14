"""Build clean runtime outputs and run tests against disposable copies."""

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from lambdatrim.archive import write_deterministic_zip
from lambdatrim.graph import FirstPartyAnalysisCache
from lambdatrim.test_mode import (
    build_test_imports_index,
    copy_relevant_tests,
    module_names_from_files,
)
from lambdatrim.trim import analyze_handler, copy_plan


@dataclass(frozen=True)
class HandlerConfig:
    handler: Path
    output: Path | None
    include_modules: set[str]
    include_files: list[str]
    trim_boto_data: bool = False
    include_boto_services: set[str] | None = None


@dataclass(frozen=True)
class HandlerResult:
    artifacts: list[Path]
    test_output: str | None


def run_handler(
    config: HandlerConfig,
    *,
    project_root: Path,
    analysis_cache: FirstPartyAnalysisCache,
    output_enabled: bool,
    test_enabled: bool,
    zip_enabled: bool,
    test_imports_index: dict[Path, set[str]] | None = None,
    test_command: list[str] | None = None,
) -> HandlerResult:
    """Build one handler, optionally test it and/or publish its clean output."""
    handler = config.handler
    if output_enabled and config.output is None:
        raise ValueError(f"No output path is configured for handler {handler}.")
    plan = analyze_handler(
        handler,
        project_root,
        analysis_cache=analysis_cache,
        include_modules=config.include_modules,
    )
    artifacts: list[Path] = []
    test_output: str | None = None

    with tempfile.TemporaryDirectory(prefix="lambda-trim-") as temporary:
        workspace = Path(temporary)
        runtime = workspace / "runtime"
        copy_plan(
            plan,
            runtime,
            project_root,
            config.include_files,
            trim_boto_data=config.trim_boto_data,
            include_boto_services=config.include_boto_services,
        )

        if test_enabled:
            test_tree = workspace / "test"
            shutil.copytree(runtime, test_tree)
            selected_modules = module_names_from_files(plan.files, plan.source_root)
            tests_dir = copy_relevant_tests(
                project_root,
                test_tree,
                selected_modules,
                test_imports_index=test_imports_index,
            )
            if tests_dir is None:
                raise ValueError(
                    f"No project tests import code selected for handler {handler}."
                )
            test_output = _run_tests(test_tree, test_command)

        if output_enabled:
            assert config.output is not None
            output = _publish_directory(runtime, config.output, project_root, handler)
            artifacts.append(output)
            if zip_enabled:
                archive = config.output.with_suffix(".zip")
                write_deterministic_zip(output, archive)
                artifacts.append(archive.resolve())
    return HandlerResult(artifacts, test_output)


def _run_tests(
    test_tree: Path,
    test_command: list[str] | None,
) -> str:
    if test_command is None:
        runner = test_tree / ".lambda_trim_test_runner.py"
        runner.write_text(
            "import sys\n"
            "import unittest\n"
            "from pathlib import Path\n"
            "root = Path(__file__).resolve().parent\n"
            "sys.path.insert(0, str(root))\n"
            "suite = unittest.defaultTestLoader.discover("
            "str(root / 'tests'), top_level_dir=str(root / 'tests'))\n"
            "result = unittest.TextTestRunner(verbosity=2).run(suite)\n"
            "raise SystemExit(not result.wasSuccessful())\n",
            encoding="utf-8",
        )
        command = [sys.executable, "-I", str(runner)]
    else:
        command = [
            sys.executable if token == "{python}" else token
            for token in test_command
        ]
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    completed = subprocess.run(
        command,
        cwd=test_tree,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"Tests failed in the temporary trimmed copy (exit {completed.returncode}).\n"
            f"{completed.stdout or ''}"
        )
    return completed.stdout or ""


def _publish_directory(
    source: Path,
    output: Path,
    project_root: Path,
    handler: Path,
) -> Path:
    """Atomically replace the configured generated output directory."""
    if output.is_symlink():
        raise ValueError(f"Refusing to replace symlink output: {output}")
    output = output.resolve()
    project_root = project_root.resolve()
    handler = handler.resolve()
    if output == project_root or handler.is_relative_to(output):
        raise ValueError("Output cannot be the project root or a parent of the handler.")
    source_root = project_root / "src"
    if source_root.is_dir() and handler.is_relative_to(source_root):
        source_root = source_root.resolve()
    else:
        source_root = project_root
    if output.is_relative_to(source_root) and output != source_root:
        first_part = output.relative_to(source_root).parts[0]
        if first_part not in {"build", "dist", ".build"}:
            raise ValueError("Output inside the source tree must be under build/ or dist/.")

    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and not output.is_dir():
        raise ValueError(f"Output exists and is not a directory: {output}")
    stage = Path(tempfile.mkdtemp(prefix=f".{output.name}.stage-", dir=output.parent))
    backup: Path | None = None
    try:
        shutil.copytree(source, stage, dirs_exist_ok=True)
        if output.exists():
            backup = Path(tempfile.mkdtemp(prefix=f".{output.name}.old-", dir=output.parent))
            backup.rmdir()
            os.replace(output, backup)
        try:
            os.replace(stage, output)
        except OSError:
            if backup is not None:
                os.replace(backup, output)
                backup = None
            raise
        if backup is not None:
            shutil.rmtree(backup)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return output
