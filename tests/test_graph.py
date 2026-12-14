from concurrent.futures import ThreadPoolExecutor
import shutil
import tempfile
from pathlib import Path
import sys
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lambdatrim.graph import build_first_party_analysis_cache
from lambdatrim.graph import collect_reachable_first_party_files
from lambdatrim.graph import extract_import_references_from_file
from lambdatrim.graph import imported_modules_from_file
from lambdatrim.graph import resolve_relative_import_base_module


class GraphTests(unittest.TestCase):
    def test_resolve_relative_import_base_module_handles_current_package(self):
        base = resolve_relative_import_base_module(
            current_module="app.services.users",
            level=1,
            module=None,
        )

        self.assertEqual(base, "app.services")

    def test_resolve_relative_import_base_module_handles_parent_levels(self):
        base = resolve_relative_import_base_module(
            current_module="app.services.users",
            level=2,
            module="shared",
        )

        self.assertEqual(base, "app.shared")

    def test_resolve_relative_import_base_module_returns_none_when_level_too_high(self):
        base = resolve_relative_import_base_module(
            current_module="app.services.users",
            level=4,
            module="shared",
        )

        self.assertIsNone(base)

    def test_resolve_relative_import_base_module_for_package_init_uses_package(self):
        base = resolve_relative_import_base_module(
            current_module="app.services",
            level=1,
            module="users",
            is_package=True,
        )

        self.assertEqual(base, "app.services.users")

    def test_collect_reachable_first_party_files_recurses_and_includes_parent_inits(self):
        fixture_root = Path(__file__).resolve().parent / "fixtures" / "shared_code"

        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir) / "project"
            shutil.copytree(fixture_root, project_root)

            files_to_copy, third_party_roots = collect_reachable_first_party_files(
                entrypoint_module="packs.users_get",
                entrypoint_file=project_root / "packs" / "users_get.py",
                project_root=project_root,
            )

        relative_paths = {
            path.relative_to(project_root).as_posix()
            for path in files_to_copy
        }

        self.assertEqual(
            relative_paths,
            {
                "packs/__init__.py",
                "packs/users_get.py",
                "app/__init__.py",
                "app/users/__init__.py",
                "app/users/service.py",
                "app/shared/__init__.py",
                "app/shared/auth.py",
            },
        )
        self.assertEqual(third_party_roots, set())

    def test_collect_reachable_first_party_files_unions_third_party_roots(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            entrypoint = project_root / "packs" / "users_get.py"
            app_module = project_root / "app" / "users" / "service.py"
            shared_module = project_root / "app" / "shared" / "auth.py"

            entrypoint.parent.mkdir(parents=True)
            app_module.parent.mkdir(parents=True)
            shared_module.parent.mkdir(parents=True)

            entrypoint.write_text("import app.users.service\n", encoding="utf-8")
            app_module.write_text(
                "import requests\nimport app.shared.auth\n",
                encoding="utf-8",
            )
            shared_module.write_text("import boto3\n", encoding="utf-8")

            files_to_copy, third_party_roots = collect_reachable_first_party_files(
                entrypoint_module="packs.users_get",
                entrypoint_file=entrypoint,
                project_root=project_root,
            )

            relative_paths = {
                path.relative_to(project_root).as_posix()
                for path in files_to_copy
            }

        self.assertIn("packs/users_get.py", relative_paths)
        self.assertIn("app/users/service.py", relative_paths)
        self.assertIn("app/shared/auth.py", relative_paths)
        self.assertEqual(third_party_roots, {"requests", "boto3"})

    def test_collect_reachable_first_party_files_resolves_relative_imports(self):
        fixture_root = Path(__file__).resolve().parent / "fixtures" / "relative_imports"

        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir) / "project"
            shutil.copytree(fixture_root, project_root)

            files_to_copy, third_party_roots = collect_reachable_first_party_files(
                entrypoint_module="packs.users_get",
                entrypoint_file=project_root / "packs" / "users_get.py",
                project_root=project_root,
            )

        relative_paths = {
            path.relative_to(project_root).as_posix()
            for path in files_to_copy
        }

        self.assertEqual(
            relative_paths,
            {
                "packs/__init__.py",
                "packs/users_get.py",
                "app/__init__.py",
                "app/handlers/__init__.py",
                "app/handlers/user_handler.py",
                "app/services/__init__.py",
                "app/services/users.py",
                "app/services/profile.py",
                "app/shared/__init__.py",
                "app/shared/auth.py",
                "app/shared/tokens.py",
            },
        )
        self.assertEqual(third_party_roots, set())

    def test_collect_reachable_first_party_files_includes_existing_extra_modules(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            entrypoint = project_root / "packs" / "users_get.py"
            extra_module = project_root / "app" / "hidden" / "runtime_dep.py"

            entrypoint.parent.mkdir(parents=True)
            extra_module.parent.mkdir(parents=True)

            entrypoint.write_text(
                "def lambda_handler(event, context):\n    return {}\n",
                encoding="utf-8",
            )
            extra_module.write_text("VALUE = 'ok'\n", encoding="utf-8")

            files_to_copy, _ = collect_reachable_first_party_files(
                entrypoint_module="packs.users_get",
                entrypoint_file=entrypoint,
                project_root=project_root,
                extra_modules={"app.hidden.runtime_dep", "app.missing.nope", "requests"},
            )

            relative_paths = {
                path.relative_to(project_root).as_posix()
                for path in files_to_copy
            }

        self.assertIn("packs/users_get.py", relative_paths)
        self.assertIn("app/hidden/runtime_dep.py", relative_paths)

    def test_collect_reachable_first_party_files_reuses_lazy_cache(self):
        fixture_root = Path(__file__).resolve().parent / "fixtures" / "shared_code"

        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir) / "project"
            shutil.copytree(fixture_root, project_root)

            cache = build_first_party_analysis_cache(
                project_root=project_root,
            )
            collect_reachable_first_party_files(
                entrypoint_module="packs.users_get",
                entrypoint_file=project_root / "packs" / "users_get.py",
                project_root=project_root,
                analysis_cache=cache,
            )

            with mock.patch(
                "lambdatrim.graph.extract_import_references_from_file",
                side_effect=AssertionError("reachable imports should be cached"),
            ):
                files_to_copy, third_party_roots = collect_reachable_first_party_files(
                    entrypoint_module="packs.users_get",
                    entrypoint_file=project_root / "packs" / "users_get.py",
                    project_root=project_root,
                    analysis_cache=cache,
                )

            relative_paths = {
                path.relative_to(project_root).as_posix()
                for path in files_to_copy
            }

        self.assertIn("packs/users_get.py", relative_paths)
        self.assertIn("app/users/service.py", relative_paths)
        self.assertEqual(third_party_roots, set())

    def test_cache_parses_only_reachable_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            entrypoint = project_root / "handler.py"
            unrelated = project_root / "unrelated.py"
            entrypoint.write_text("VALUE = 1\n", encoding="utf-8")
            unrelated.write_text("this is not valid Python !!!\n", encoding="utf-8")

            cache = build_first_party_analysis_cache(project_root)
            files, _ = collect_reachable_first_party_files(
                "handler",
                entrypoint,
                project_root,
                analysis_cache=cache,
            )

        self.assertEqual(files, {entrypoint})

    def test_parallel_handlers_parse_a_shared_file_once(self):
        fixture_root = Path(__file__).resolve().parent / "fixtures" / "shared_code"
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir) / "project"
            shutil.copytree(fixture_root, project_root)
            cache = build_first_party_analysis_cache(project_root)
            source_file = project_root / "packs" / "users_get.py"
            with mock.patch(
                "lambdatrim.graph.extract_import_references_from_file",
                wraps=extract_import_references_from_file,
            ) as parse:
                with ThreadPoolExecutor(max_workers=8) as executor:
                    results = list(
                        executor.map(
                            lambda _: imported_modules_from_file(
                                source_file, project_root, cache
                            ),
                            range(16),
                        )
                    )

        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(parse.call_count, 1)

    def test_collect_reachable_first_party_files_includes_project_root_siblings(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project_root = Path(tmpdir)
            entrypoint = project_root / "packs" / "users_get.py"
            shared_utils = project_root / "shared" / "utils.py"

            entrypoint.parent.mkdir(parents=True)
            shared_utils.parent.mkdir(parents=True)

            entrypoint.write_text(
                "from shared.utils import get_payload\n",
                encoding="utf-8",
            )
            shared_utils.write_text(
                "def get_payload():\n    return {'ok': True}\n",
                encoding="utf-8",
            )

            files_to_copy, third_party_roots = collect_reachable_first_party_files(
                entrypoint_module="packs.users_get",
                entrypoint_file=entrypoint,
                project_root=project_root,
            )

            relative_paths = {
                path.relative_to(project_root).as_posix()
                for path in files_to_copy
            }

        self.assertIn("packs/users_get.py", relative_paths)
        self.assertIn("shared/utils.py", relative_paths)
        self.assertEqual(third_party_roots, set())


if __name__ == "__main__":
    unittest.main()
