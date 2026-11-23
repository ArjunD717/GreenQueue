"""Unit tests for the cancel-job handler. Run: python test_cancel_job.py -v"""

import json
import os
import sys
import types
import unittest
from datetime import timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src", "planner_layer"))


class FakeClientError(Exception):
    """Minimal stand-in for botocore.exceptions.ClientError."""

    def __init__(self, response, operation_name):
        self.response = response
        self.operation_name = operation_name
        super().__init__(response.get("Error", {}).get("Message", ""))


# Provide lightweight boto3/botocore stand-ins so the handler can be imported
# without the AWS SDK installed. TABLE is patched in every test.
_fake_botocore = types.ModuleType("botocore")
_fake_exceptions = types.ModuleType("botocore.exceptions")
_fake_exceptions.ClientError = FakeClientError
_fake_botocore.exceptions = _fake_exceptions

_fake_boto3 = types.ModuleType("boto3")


class _FakeResource:
    def Table(self, name):
        return None


_fake_boto3.resource = lambda *args, **kwargs: _FakeResource()

sys.modules.setdefault("botocore", _fake_botocore)
sys.modules.setdefault("botocore.exceptions", _fake_exceptions)
sys.modules.setdefault("boto3", _fake_boto3)

os.environ.setdefault("TABLE_NAME", "GreenQueueJobs")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src", "cancel_job"))

import app  # noqa: E402  (path and SDK shims are configured above)
from common import iso_z, utcnow  # noqa: E402


class FakeTable:
    """Small DynamoDB stand-in for the two calls the handler makes."""

    def __init__(self, jobs):
        self.jobs = jobs

    def update_item(self, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues,
                    ReturnValues):
        job = self.jobs.get(Key["job_id"])
        if not job:
            raise FakeClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}},
                "UpdateItem",
            )
        if (
            job.get("status") != ExpressionAttributeValues[":queued"]
            or job.get("scheduled_start", "") <= ExpressionAttributeValues[":now"]
        ):
            raise FakeClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}},
                "UpdateItem",
            )
        job["status"] = ExpressionAttributeValues[":canceled"]
        job["canceled_at"] = ExpressionAttributeValues[":now"]
        job["updated_at"] = ExpressionAttributeValues[":now"]
        return {"Attributes": job}

    def get_item(self, Key, ConsistentRead=True):
        job = self.jobs.get(Key["job_id"])
        return {"Item": job} if job else {}


class CancelJobTests(unittest.TestCase):
    def _job(self, status="QUEUED", start=None):
        return {
            "job_id": "job-abc123",
            "name": "Nightly ETL",
            "status": status,
            "scheduled_start": start
            or iso_z(utcnow() + timedelta(hours=2)),
        }

    def _event(self, job_id="job-abc123"):
        return {"pathParameters": {"job_id": job_id}}

    def _run(self, table, event):
        with patch.object(app, "TABLE", table):
            return app.handler(event, {})

    def test_cancel_queued_job_returns_canceled(self):
        job = self._job()
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event())

        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertEqual(body["job"]["status"], "CANCELED")
        self.assertIn("canceled_at", body["job"])

    def test_cancel_running_job_conflicts(self):
        job = self._job(status="RUNNING")
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event())

        self.assertEqual(response["statusCode"], 409)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "JOB_NOT_QUEUED")

    def test_cancel_canceled_job_conflicts(self):
        job = self._job(status="CANCELED")
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event())

        self.assertEqual(response["statusCode"], 409)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "JOB_ALREADY_CANCELED")

    def test_cancel_past_window_conflicts(self):
        job = self._job(start=iso_z(utcnow() - timedelta(minutes=1)))
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event())

        self.assertEqual(response["statusCode"], 409)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "JOB_ALREADY_STARTED")

    def test_cancel_missing_job_is_not_found(self):
        table = FakeTable({})
        response = self._run(table, self._event("job-doesnotexist"))

        self.assertEqual(response["statusCode"], 404)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "JOB_NOT_FOUND")

    def test_invalid_job_id_is_rejected(self):
        table = FakeTable({})
        response = self._run(table, self._event("../bad job"))

        self.assertEqual(response["statusCode"], 400)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "INVALID_JOB_ID")


if __name__ == "__main__":
    unittest.main()
