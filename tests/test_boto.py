import sys
import tempfile
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lambdatrim.boto import find_boto_services
from lambdatrim.dependencies import _trim_boto_data
from lambdatrim.trim import HandlerPlan, analyze_handler, copy_plan


class BotoUsageTests(unittest.TestCase):
    def analyze(
        self, source: str, *, boto_available: bool = False
    ) -> tuple[set[str], bool]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "handler.py"
            path.write_text(source, encoding="utf-8")
            return find_boto_services({path}, boto_available=boto_available)

    def test_detects_client_resource_session_aliases_and_keyword_service(self):
        services, dynamic = self.analyze(
            """
import boto3 as aws
from boto3 import client as make_client
from boto3.session import Session as AwsSession

aws.client("s3")
aws.resource(service_name="dynamodb")
make_client("sqs")
session = AwsSession()
session.client("lambda")
aws.Session().resource("s3")
"""
        )
        self.assertEqual(services, {"s3", "dynamodb", "sqs", "lambda"})
        self.assertFalse(dynamic)

    def test_marks_dynamic_service_names_unsafe(self):
        services, dynamic = self.analyze(
            "import boto3\nboto3.client(service_name=get_service())\n"
        )
        self.assertEqual(services, set())
        self.assertTrue(dynamic)

    def test_conflicting_string_assignments_terminate_and_keep_other_services(self):
        services, uncertain = self.analyze(
            """
import boto3

status = "ok"
if boto3:
    status = "failed"
boto3.client("s3")
"""
        )
        self.assertEqual(services, {"s3"})
        self.assertFalse(uncertain)

    def test_conflicting_string_used_as_service_is_uncertain(self):
        services, uncertain = self.analyze(
            """
import boto3

service_name = "s3"
if condition:
    service_name = "sqs"
boto3.client(service_name=service_name)
"""
        )
        self.assertEqual(services, set())
        self.assertTrue(uncertain)

    def test_detects_imported_session_and_chained_session_calls(self):
        services, dynamic = self.analyze(
            """
from boto3 import Session
from boto3.session import Session as OtherSession

Session(profile_name="dev").client("cloudwatch")
OtherSession().resource("s3")
"""
        )
        self.assertEqual(services, {"cloudwatch", "s3"})
        self.assertFalse(dynamic)

    def test_detects_keyword_session_service_and_boto3_session_module(self):
        services, uncertain = self.analyze(
            """
import boto3

boto3.session.Session().client(service_name="secretsmanager")
session = boto3.session.Session()
session.resource(service="dynamodb")
"""
        )
        self.assertEqual(services, {"secretsmanager", "dynamodb"})
        self.assertFalse(uncertain)

    def test_detects_mixed_sqs_and_secrets_manager_usage(self):
        services, uncertain = self.analyze(
            """
import boto3

sqs = boto3.client("sqs")
secrets = boto3.session.Session().client(
    service_name="secretsmanager"
)
"""
        )
        self.assertEqual(services, {"sqs", "secretsmanager"})
        self.assertFalse(uncertain)

    def test_detects_import_module_alias_and_cast_wrapped_boto_module(self):
        services, uncertain = self.analyze(
            """
from importlib import import_module as load
from typing import Any, cast

aws = cast(Any, load("boto3"))
aws.client("s3")
"""
        )
        self.assertEqual(services, {"s3"})
        self.assertFalse(uncertain)

    def test_detects_importlib_module_alias_and_constant_service_variables(self):
        services, uncertain = self.analyze(
            """
import importlib as il
from typing import cast, Any

aws = cast(Any, il.import_module("boto3"))
SERVICE_PREFIX = "se"
SERVICE_NAME = SERVICE_PREFIX + "cretsmanager"
aws.client(service_name=SERVICE_NAME)
"""
        )
        self.assertEqual(services, {"secretsmanager"})
        self.assertFalse(uncertain)

    def test_detects_boto_module_alias_and_factory_variable(self):
        services, uncertain = self.analyze(
            """
import boto3 as aws

module = aws
client_factory = module.client
client_factory(service_name="firehose")
"""
        )
        self.assertEqual(services, {"firehose"})
        self.assertFalse(uncertain)

    def test_detects_literal_dunder_import(self):
        services, uncertain = self.analyze(
            """
from typing import cast, Any

aws = cast(Any, __import__("boto3"))
aws.resource("s3")
"""
        )
        self.assertEqual(services, {"s3"})
        self.assertFalse(uncertain)

    def test_detects_getattr_client_and_resource_calls(self):
        services, uncertain = self.analyze(
            """
import boto3 as aws

getattr(aws, "client")("sqs")
getattr(aws, "resource")("dynamodb")
"""
        )
        self.assertEqual(services, {"sqs", "dynamodb"})
        self.assertFalse(uncertain)

    def test_detects_botocore_low_level_session_client_factories(self):
        services, uncertain = self.analyze(
            """
import botocore.session
import botocore.session as botocore_session
from botocore.session import get_session as make_session

botocore.session.get_session().create_client("s3")
botocore_session.get_session().create_client("lambda")
session = make_session()
session.create_client(service_name="events")
"""
        )
        self.assertEqual(services, {"s3", "lambda", "events"})
        self.assertFalse(uncertain)

    def test_unknown_call_blocks_trim_even_when_other_service_was_found(self):
        services, uncertain = self.analyze(
            """
import boto3

boto3.client("sqs")
boto3.session.Session().client(service_name=service_from_config())
"""
        )
        self.assertEqual(services, {"sqs"})
        self.assertTrue(uncertain)

    def test_dispatch_in_reachable_non_boto_files_does_not_block_trim(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            handler = root / "app.py"
            handler.write_text(
                'import boto3, routes, schedule\nboto3.client("sqs")\n'
                'boto3.session.Session().client(service_name="secretsmanager")\n'
            )
            (root / "routes.py").write_text(
                "handler = API_ROUTES.get(endpoint, {}).get(method)\n"
                "if handler: handler(body=body, query_params=params)\n"
            )
            (root / "schedule.py").write_text(
                '"""Pure scheduling, no boto3."""\n'
                'resolver = {DAILY: daily, WEEKLY: weekly}.get(rule.get("freq"))\n'
                "if resolver: resolver(schedule, local_now, local_zone)\n"
            )
            plan = analyze_handler(handler, root)
            self.assertEqual(plan.files, set(root.glob("*.py")))
            self.assertEqual(plan.boto_services, {"sqs", "secretsmanager"})
            self.assertFalse(plan.boto_dynamic)

    def test_explicit_factory_on_injected_session_still_blocks_trim(self):
        for method in ("client", "resource", "create_client"):
            with self.subTest(method=method):
                self.assertEqual(
                    self.analyze(f"session.{method}(name)", boto_available=True),
                    (set(), True),
                )

    def test_local_boto_references_keep_generic_factory_guard(self):
        for source in (
            "import botocore.session as sessions",
            "from botocore.session import get_session",
            "import boto3.session as sessions",
            'from importlib import import_module as load\naws = load("boto3")',
        ):
            with self.subTest(source=source):
                self.assertEqual(
                    self.analyze(source + '\nmake = lookup()\nmake("s3")'),
                    (set(), True),
                )

    def test_unresolved_client_alias_blocks_trim_when_boto_is_a_dependency(self):
        services, uncertain = self.analyze(
            """
import boto3

boto3.client("sqs")
factory = load_factory()
factory("secretsmanager")
""",
            boto_available=True,
        )
        self.assertEqual(services, {"sqs"})
        self.assertTrue(uncertain)

    def test_unknown_client_method_blocks_trim_when_boto_is_available(self):
        services, uncertain = self.analyze(
            """
import boto3

boto3.client("sqs")
provider.client(get_service())
""",
            boto_available=True,
        )
        self.assertEqual(services, {"sqs"})
        self.assertTrue(uncertain)

    def test_dynamic_getattr_factory_is_uncertain(self):
        services, uncertain = self.analyze(
            """
import boto3

boto3.client("sqs")
getattr(boto3, factory_name)("secretsmanager")
"""
        )
        self.assertEqual(services, {"sqs"})
        self.assertTrue(uncertain)

    def test_trim_refuses_partial_service_results_if_any_call_is_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_root = root / "src"
            output = root / "output"
            plan = HandlerPlan(
                source_root=source_root,
                files=set(),
                dependency_roots={"boto3"},
                boto_services={"sqs"},
                boto_dynamic=True,
            )
            with self.assertRaisesRegex(ValueError, "could not be resolved"):
                copy_plan(plan, output, root, trim_boto_data=True)

    def test_trims_only_service_model_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for package in ("boto3", "botocore"):
                data = root / package / "data"
                (data / "s3" / "2020-01-01").mkdir(parents=True)
                (data / "ec2" / "2020-01-01").mkdir(parents=True)
                (data / "_retry").mkdir()
                (data / "endpoints.json").write_text("{}", encoding="utf-8")
            _trim_boto_data(root, {"s3"})
            for package in ("boto3", "botocore"):
                data = root / package / "data"
                self.assertTrue((data / "s3").is_dir())
                self.assertFalse((data / "ec2").exists())
                self.assertTrue((data / "_retry").is_dir())
                self.assertTrue((data / "endpoints.json").is_file())


if __name__ == "__main__":
    unittest.main()
