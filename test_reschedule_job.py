"""Unit tests for the reschedule-job handler. Run: python test_reschedule_job.py -v"""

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
# without the AWS SDK installed. TABLE and plan_job are patched in every test.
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

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src", "reschedule_job"))

import app  # noqa: E402  (path and SDK shims are configured above)
from common import iso_z, utcnow  # noqa: E402


class FakeTable:
    """Small DynamoDB stand-in for the two calls the handler makes."""

    def __init__(self, jobs):
        self.jobs = jobs

    def get_item(self, Key, ConsistentRead=True):
        job = self.jobs.get(Key["job_id"])
        return {"Item": job} if job else {}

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

        mapping = {
            ":start": "scheduled_start",
            ":end": "scheduled_end",
            ":avg_intensity": "avg_intensity",
            ":immediate_intensity": "immediate_intensity",
            ":energy_kwh": "energy_kwh",
            ":co2_now": "co2_now",
            ":co2_scheduled": "co2_scheduled",
            ":co2_saved": "co2_saved",
            ":reduction_pct": "reduction_pct",
            ":source": "forecast_source",
            ":rescheduled_at": "rescheduled_at",
            ":updated_at": "updated_at",
        }
        for key, field in mapping.items():
            if key in ExpressionAttributeValues:
                job[field] = ExpressionAttributeValues[key]
        return {"Attributes": job}


class RescheduleJobTests(unittest.TestCase):
    def _job(self, status="QUEUED", start=None, co2_scheduled=100.0):
        return {
            "job_id": "job-abc123",
            "name": "Nightly ETL",
            "duration": 2,
            "deadline": iso_z(utcnow() + timedelta(hours=12)),
            "scheduled_start": start
            or iso_z(utcnow() + timedelta(hours=2)),
            "scheduled_end": iso_z(utcnow() + timedelta(hours=4)),
            "status": status,
            "avg_intensity": 120.0,
            "immediate_intensity": 280.0,
            "energy_kwh": 0.2,
            "co2_now": 56.0,
            "co2_scheduled": co2_scheduled,
            "co2_saved": 36.0,
            "reduction_pct": 64.3,
            "forecast_source": "mock",
            "created_at": iso_z(utcnow()),
            "updated_at": iso_z(utcnow()),
        }

    def _plan(self, start=None, co2_scheduled=90.0):
        return {
            "scheduled_start": start
            or iso_z(utcnow() + timedelta(hours=3)),
            "scheduled_end": iso_z(utcnow() + timedelta(hours=5)),
            "duration": 2,
            "avg_intensity": 110.0,
            "immediate_intensity": 270.0,
            "energy_kwh": 0.2,
            "co2_now": 54.0,
            "co2_scheduled": co2_scheduled,
            "co2_saved": 36.0,
            "reduction_pct": 66.7,
            "forecast_source": "mock",
        }

    def _event(self, job_id="job-abc123"):
        return {"pathParameters": {"job_id": job_id}}

    def _run(self, table, event, plan):
        with patch.object(app, "TABLE", table):
            with patch.object(app, "plan_job", return_value=plan):
                return app.handler(event, {})

    def test_reschedule_queued_job_updates_window(self):
        job = self._job()
        plan = self._plan()
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event(), plan)

        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertTrue(body["improved"])
        self.assertEqual(body["job"]["scheduled_start"], plan["scheduled_start"])
        self.assertEqual(body["job"]["co2_scheduled"], plan["co2_scheduled"])
        self.assertIn("rescheduled_at", body["job"])

    def test_reschedule_with_same_plan_reports_not_improved(self):
        job = self._job()
        plan = self._plan(start=job["scheduled_start"], co2_scheduled=job["co2_scheduled"])
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event(), plan)

        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertFalse(body["improved"])

    def test_reschedule_running_job_conflicts(self):
        job = self._job(status="RUNNING")
        plan = self._plan()
        table = FakeTable({"job-abc123": job})
        response = self._run(table, self._event(), plan)

        self.assertEqual(response["statusCode"], 409)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "JOB_NOT_QUEUED")

    def test_reschedule_missing_job_is_not_found(self):
        table = FakeTable({})
        response = self._run(table, self._event("job-doesnotexist"), self._plan())

        self.assertEqual(response["statusCode"], 404)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "JOB_NOT_FOUND")

    def test_invalid_job_id_is_rejected(self):
        table = FakeTable({})
        response = self._run(table, self._event("../bad job"), self._plan())

        self.assertEqual(response["statusCode"], 400)
        body = json.loads(response["body"])
        self.assertEqual(body["error"]["code"], "INVALID_JOB_ID")


if __name__ == "__main__":
    unittest.main()
