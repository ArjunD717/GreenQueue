"""POST /jobs/{job_id}/reschedule: re-run the planner for a queued job."""

import json
import logging
import os
import re
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from common import error_response, iso_z, json_response, utcnow
from planner import PlannerError, plan_job

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,64}$")

NUMERIC_FIELDS = (
    "avg_intensity",
    "immediate_intensity",
    "energy_kwh",
    "co2_now",
    "co2_scheduled",
    "co2_saved",
    "reduction_pct",
)


def _job_id(event: dict) -> str | None:
    raw = (event.get("pathParameters") or {}).get("job_id", "")
    if not isinstance(raw, str) or not JOB_ID_PATTERN.fullmatch(raw):
        return None
    return raw


def _plan_values(plan: dict) -> dict:
    """Convert planner floats to Decimal for DynamoDB."""
    values = {
        ":start": plan["scheduled_start"],
        ":end": plan["scheduled_end"],
        ":source": plan["forecast_source"],
    }
    for field in NUMERIC_FIELDS:
        values[f":{field}"] = Decimal(str(plan[field]))
    return values


def handler(event: dict, context) -> dict:
    job_id = _job_id(event)
    if job_id is None:
        return error_response(400, "INVALID_JOB_ID", "Give a valid job id.")

    now = utcnow()
    now_iso = iso_z(now)

    try:
        item = TABLE.get_item(Key={"job_id": job_id}, ConsistentRead=True).get("Item")
    except ClientError:
        logger.exception("get_item failed for %s", job_id)
        return error_response(500, "STORAGE_ERROR", "The job could not be loaded.")

    if not item:
        return error_response(404, "JOB_NOT_FOUND", "That job does not exist.")

    status = item.get("status")
    if status != "QUEUED":
        return error_response(
            409,
            "JOB_NOT_QUEUED",
            f"Only queued jobs can be rescheduled (currently {status}).",
        )
    if item.get("scheduled_start", "") <= now_iso:
        return error_response(
            409,
            "JOB_ALREADY_STARTED",
            "That job's window has already started.",
        )

    try:
        plan = plan_job(item["duration"], item["deadline"], now=now)
    except PlannerError as exc:
        return error_response(422, "UNSCHEDULABLE", str(exc))
    except Exception:
        logger.exception("planner failure for %s", job_id)
        return error_response(
            500, "INTERNAL_ERROR", "The forecast could not be read. Try again."
        )

    improved = (
        plan["scheduled_start"] != item.get("scheduled_start")
        or plan["co2_scheduled"] != item.get("co2_scheduled")
    )
    values = _plan_values(plan)
    values.update(
        {
            ":queued": "QUEUED",
            ":now": now_iso,
            ":rescheduled_at": now_iso,
            ":updated_at": now_iso,
        }
    )

    assignments = [
        "scheduled_start = :start",
        "scheduled_end = :end",
        "avg_intensity = :avg_intensity",
        "immediate_intensity = :immediate_intensity",
        "energy_kwh = :energy_kwh",
        "co2_now = :co2_now",
        "co2_scheduled = :co2_scheduled",
        "co2_saved = :co2_saved",
        "reduction_pct = :reduction_pct",
        "forecast_source = :source",
        "rescheduled_at = :rescheduled_at",
        "updated_at = :updated_at",
    ]

    try:
        response = TABLE.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET " + ", ".join(assignments),
            ConditionExpression="#s = :queued AND scheduled_start > :now",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return error_response(
                409,
                "JOB_ALREADY_STARTED",
                "That job's window has already started.",
            )
        logger.exception("update_item failed for %s", job_id)
        return error_response(500, "STORAGE_ERROR", "The job could not be rescheduled.")

    job = response.get("Attributes", {})
    logger.info(
        json.dumps(
            {
                "event": "job_rescheduled",
                "job_id": job_id,
                "improved": improved,
                "scheduled_start": job.get("scheduled_start"),
                "co2_scheduled": job.get("co2_scheduled"),
                "forecast_source": job.get("forecast_source"),
            },
            default=str,
        )
    )
    return json_response(200, {"job": job, "improved": improved})
