from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest

from lambdatrim.archive import write_deterministic_zip
from lambdatrim.cli import main
from lambdatrim.dependencies import copy_dependencies
from lambdatrim.trim import trim_handler


class TrimTests(unittest.TestCase):
    def test_trim_copies_reachable_source_to_output_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            project = base / "project"
            handler = project / "src" / "handlers" / "users.py"
            helper = project / "src" / "app" / "users.py"
            unrelated = project / "src" / "app" / "unused.py"
            handler.parent.mkdir(parents=True)
            helper.parent.mkdir(parents=True)
            handler.write_text("from app.users import get_user\n", encoding="utf-8")
            helper.write_text("def get_user(): return 'ok'\n", encoding="utf-8")
            unrelated.write_text("raise RuntimeError('should not copy')\n", encoding="utf-8")

            output = trim_handler(handler, base / "out", project)

            self.assertEqual(
                {path.relative_to(output).as_posix() for path in output.rglob("*.py")},
                {"handlers/users.py", "app/users.py"},
            )

    def test_trim_rejects_nonempty_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            project = base / "project"
            handler = project / "handler.py"
            handler.parent.mkdir()
            handler.write_text("def handler(event, context): return {}\n", encoding="utf-8")
            output = base / "out"
            output.mkdir()
            (output / "keep.txt").write_text("existing", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "not empty"):
                trim_handler(handler, output, project)

    def test_trim_honors_manual_module_and_file_includes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            project = base / "project"
            handler = project / "handlers" / "reports.py"
            helper = project / "app" / "plugins" / "csv_plugin.py"
            template = project / "assets" / "report.html"
            handler.parent.mkdir(parents=True)
            helper.parent.mkdir(parents=True)
            template.parent.mkdir(parents=True)
            handler.write_text("def lambda_handler(event, context): return {}\n", encoding="utf-8")
            helper.write_text("VALUE = 'csv'\n", encoding="utf-8")
            template.write_text("<h1>Report</h1>\n", encoding="utf-8")

            output = trim_handler(
                handler,
                base / "out",
                project,
                include_modules={"app.plugins.csv_plugin"},
                include_files=["assets/*.html"],
            )

            self.assertTrue((output / "app/plugins/csv_plugin.py").is_file())
            self.assertTrue((output / "assets/report.html").is_file())

    def test_copy_dependencies_copies_installed_distribution_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "out"
            output.mkdir()

            copy_dependencies({"packaging"}, output)

            self.assertTrue((output / "packaging" / "__init__.py").is_file())
            self.assertTrue(
                any(output.glob("packaging-*.dist-info/METADATA"))
            )

    def test_cli_outputs_clean_folder_and_tests_disposable_copy(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = Path(tmpdir) / "project"
            handler = project / "handlers" / "users.py"
            handler.parent.mkdir(parents=True)
            handler.write_text("VALUE = 7\n", encoding="utf-8")
            tests = project / "tests"
            tests.mkdir()
            (tests / "test_users.py").write_text(
                "from handlers.users import VALUE\n"
                "import unittest\n"
                "class UserTests(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(VALUE, 7)\n",
                encoding="utf-8",
            )
            output = project / "build" / "users"
            config = project / "lambda-trim.toml"
            config.write_text(
                '[[handlers]]\nhandler = "handlers/users.py"\noutput = "build/users"\n',
                encoding="utf-8",
            )

            result = main(
                [
                    str(config),
                    "--output",
                    "--test",
                    "--zip",
                    "--project-root",
                    str(project),
                ]
            )

            self.assertEqual(result, 0)
            self.assertTrue((output / "handlers" / "users.py").is_file())
            self.assertFalse((output / "tests").exists())
            archive = project / "build" / "users.zip"
            first_archive = archive.read_bytes()

            handler.touch()
            self.assertEqual(
                main(
                    [
                        str(config),
                        "--output",
                        "--zip",
                        "--project-root",
                        str(project),
                    ]
                ),
                0,
            )
            self.assertEqual(archive.read_bytes(), first_archive)

    def test_test_only_does_not_create_deploy_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = Path(tmpdir) / "project"
            handler = project / "handlers" / "users.py"
            handler.parent.mkdir(parents=True)
            handler.write_text("VALUE = 7\n", encoding="utf-8")
            tests = project / "tests"
            tests.mkdir()
            (tests / "test_users.py").write_text(
                "from handlers.users import VALUE\n"
                "import unittest\n"
                "class UserTests(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(VALUE, 7)\n",
                encoding="utf-8",
            )
            config = project / "lambda-trim.toml"
            config.write_text(
                '[[handlers]]\nhandler = "handlers/users.py"\n',
                encoding="utf-8",
            )

            self.assertEqual(
                main([str(config), "--test", "--project-root", str(project)]),
                0,
            )
            self.assertFalse((project / "build").exists())

    def test_failed_test_does_not_publish_output(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            project = Path(tmpdir) / "project"
            handler = project / "handlers" / "users.py"
            handler.parent.mkdir(parents=True)
            handler.write_text("VALUE = 7\n", encoding="utf-8")
            tests = project / "tests"
            tests.mkdir()
            (tests / "test_users.py").write_text(
                "from handlers.users import VALUE\n"
                "import unittest\n"
                "class UserTests(unittest.TestCase):\n"
                "    def test_value(self): self.assertEqual(VALUE, 8)\n",
                encoding="utf-8",
            )
            config = project / "lambda-trim.toml"
            config.write_text(
                '[[handlers]]\nhandler = "handlers/users.py"\noutput = "build/users"\n',
                encoding="utf-8",
            )

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                result = main(
                    [
                        str(config),
                        "--output",
                        "--test",
                        "--project-root",
                        str(project),
                    ]
                )

            self.assertEqual(result, 1)
            self.assertFalse((project / "build" / "users").exists())

    def test_deterministic_zip_ignores_file_modification_time(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            source = root / "package"
            source.mkdir()
            file = source / "handler.py"
            file.write_text("VALUE = 1\n", encoding="utf-8")
            first = write_deterministic_zip(source, root / "first.zip")
            file.touch()
            second = write_deterministic_zip(source, root / "second.zip")

            self.assertEqual(first.read_bytes(), second.read_bytes())


if __name__ == "__main__":
    unittest.main()
