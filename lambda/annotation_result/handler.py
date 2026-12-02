"""
Lambda handler: store Roboflow annotation results in DynamoDB.

Roboflow calls this via a webhook when an auto-label job completes (or
fails).  The handler is also designed to be invoked directly for testing.

Expected event shape (Roboflow webhook body, delivered as JSON)::

    {
        "job_id":            "<roboflow job id>",
        "image_id":          "<sha256 hex — our DynamoDB key>",
        "status":            "SUCCESS" | "FAILED",
        "num_detections":    2,
        "detections": [
            {
                "class":      "bush_turkey",
                "confidence": 0.91,
                "x":          120,
                "y":          340,
                "width":      80,
                "height":     60
            }
        ]
    }

For a successful job with zero detections, ``num_detections`` is 0 and
``detections`` is an empty list.  This is distinct from a FAILED status.

Idempotency: the handler uses a ConditionExpression so that a second
delivery of the same webhook (same image_id + same final status) is a
no-op rather than an overwrite.  Specifically it refuses to transition
out of a terminal state (SUCCESS or FAILED) a second time.
"""

import json
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

dynamodb = boto3.resource("dynamodb")

TERMINAL_STATES = {"SUCCESS", "FAILED"}


def _floats_to_decimal(obj):
    """
    Recursively convert float values to Decimal so boto3's DynamoDB
    serialiser accepts them (DynamoDB has no native float type).
    """
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, list):
        return [_floats_to_decimal(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _floats_to_decimal(v) for k, v in obj.items()}
    return obj


def _get_table():
    return dynamodb.Table(os.environ["DYNAMODB_TABLE"])


def lambda_handler(event, context):
    """
    ``event`` may arrive directly or wrapped in an API Gateway / SQS
    envelope.  Unwrap one level of JSON string if ``body`` is present.
    """
    if "body" in event:
        payload = json.loads(event["body"])
    else:
        payload = event

    image_id = payload["image_id"]
    job_id = payload["job_id"]
    status = payload["status"].upper()          # SUCCESS or FAILED
    num_detections = int(payload.get("num_detections", 0))
    detections = _floats_to_decimal(payload.get("detections", []))

    if status not in TERMINAL_STATES:
        logger.warning("Received non-terminal status %s for image_id=%s; ignoring", status, image_id)
        return {"statusCode": 200, "body": json.dumps({"skipped": True})}

    table = _get_table()
    completed_at = datetime.now(timezone.utc).isoformat()

    # Map Roboflow terminal status to our annotation_status values
    annotation_status = "ANNOTATED" if status == "SUCCESS" else "FAILED"

    try:
        table.update_item(
            Key={"image_id": image_id},
            # Only write if the item exists and is not already in a
            # terminal annotation state — guards against duplicate webhooks.
            ConditionExpression=(
                "attribute_exists(image_id) AND "
                "NOT annotation_status IN (:done, :failed)"
            ),
            UpdateExpression=(
                "SET annotation_status    = :status, "
                "    roboflow_job_id      = :job_id, "
                "    num_detections       = :num_det, "
                "    detections           = :dets, "
                "    annotation_completed_at = :ts"
            ),
            ExpressionAttributeValues={
                ":status":  annotation_status,
                ":job_id":  job_id,
                ":num_det": num_detections,
                ":dets":    detections,
                ":ts":      completed_at,
                ":done":    "ANNOTATED",
                ":failed":  "FAILED",
            },
        )
        logger.info(
            "Annotation result stored: image_id=%s status=%s num_detections=%d",
            image_id,
            annotation_status,
            num_detections,
        )
    except ClientError as err:
        code = err.response["Error"]["Code"]
        if code == "ConditionalCheckFailedException":
            logger.info(
                "Duplicate result delivery ignored for image_id=%s (already in terminal state)",
                image_id,
            )
            return {"statusCode": 200, "body": json.dumps({"duplicate": True})}
        logger.exception("Failed to store annotation result for image_id=%s", image_id)
        raise

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "image_id":        image_id,
                "annotation_status": annotation_status,
                "num_detections":  num_detections,
            }
        ),
    }
