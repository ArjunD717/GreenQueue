"""DELETE /jobs/{job_id}: cancel a queued job before its window opens."""

import json
import logging
import os
import re

import boto3
from botocore.exceptions import ClientError

from common import error_response, iso_z, json_response, utcnow

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _job_id(event: dict) -> str | None:
    raw = (event.get("pathParameters") or {}).get("job_id", "")
    if not isinstance(raw, str) or not JOB_ID_PATTERN.fullmatch(raw):
        return None
    return raw


def handler(event: dict, context) -> dict:
    job_id = _job_id(event)
    if job_id is None:
        return error_response(400, "INVALID_JOB_ID", "Give a valid job id.")

    now_iso = iso_z(utcnow())
    try:
        response = TABLE.update_item(
            Key={"job_id": job_id},
            UpdateExpression="SET #s = :canceled, canceled_at = :now, updated_at = :now",
            ConditionExpression="#s = :queued AND scheduled_start > :now",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":canceled": "CANCELED",
                ":queued": "QUEUED",
                ":now": now_iso,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            try:
                item = TABLE.get_item(
                    Key={"job_id": job_id}, ConsistentRead=True
                ).get("Item")
            except ClientError:
                item = None

            if not item:
                return error_response(404, "JOB_NOT_FOUND", "That job does not exist.")

            status = item.get("status")
            if status == "CANCELED":
                return error_response(409, "JOB_ALREADY_CANCELED", "That job is already canceled.")
            if status == "QUEUED":
                return error_response(409, "JOB_ALREADY_STARTED", "That job's window has already started.")
            return error_response(
                409,
                "JOB_NOT_QUEUED",
                f"Only queued jobs can be canceled (currently {status}).",
            )

        logger.exception("cancel failed for %s", job_id)
        return error_response(500, "STORAGE_ERROR", "The job could not be canceled.")

    job = response.get("Attributes", {})
    logger.info(
        json.dumps(
            {
                "event": "job_canceled",
                "job_id": job_id,
                "at": now_iso,
            }
        )
    )
    return json_response(200, {"job": job})
