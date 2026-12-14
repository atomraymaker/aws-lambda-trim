import sys
import tempfile
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lambdatrim.boto import find_boto_services
from lambdatrim.dependencies import _trim_boto_data


class BotoUsageTests(unittest.TestCase):
    def analyze(self, source: str) -> tuple[set[str], bool]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "handler.py"
            path.write_text(source, encoding="utf-8")
            return find_boto_services({path})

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
