"""
Lambda handler: store Roboflow annotation results in DynamoDB.

HOW RESULTS MAP BACK TO IMAGES
--------------------------------
``project.autolabel()`` operates on a *batch* — it labels every image in
the batch in a single job.  The job returns one ``jobId`` and one
``annotationJobId`` that together cover all images in the batch.  There is
no per-image ID in the ``autolabel()`` response.

This handler therefore works at two levels:

1. **Job level** — record that the batch job completed and store aggregate
   information (status, job id, timestamp).

2. **Per-image level** — update each individual image row in DynamoDB.
   The caller supplies the list of ``image_ids`` that were in the batch
   (the same list passed to ``auto_label``).  To fetch the list from
   Roboflow instead, use ``project.get_annotation_job_images(annotation_job_id)``
   (endpoint: GET /:workspace/:project/annotation-jobs/:jobId/images).

This handler accepts both a custom webhook body and direct invocation.

EXPECTED EVENT SHAPE
---------------------
Direct invocation or custom webhook::

    {
        "job_id":        "<roboflow jobId from autolabel()>",
        "status":        "SUCCESS" | "FAILED",
        "image_ids":     ["<sha256>", ...],   # DynamoDB keys to update
        "num_detections": 2,                   # optional aggregate count
        "detections":    [...]                 # optional per-image list
    }

API Gateway POST body envelope::

    {"body": "<JSON string of above>"}

IDEMPOTENCY
-----------
Uses a DynamoDB ConditionExpression that refuses to overwrite an item
already in a terminal annotation state (ANNOTATED or FAILED).  A second
delivery of the same webhook returns HTTP 200 with ``{"duplicate": true}``.

ENVIRONMENT VARIABLES
---------------------
DYNAMODB_TABLE    name of the metadata table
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
    Recursively convert float values to Decimal.

    DynamoDB's boto3 resource layer rejects Python ``float``; ``Decimal``
    is the correct type for fractional numbers (e.g. confidence scores,
    normalised bounding-box coordinates).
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


def _update_image(table, image_id: str, annotation_status: str, job_id: str,
                  num_detections: int, detections: list, completed_at: str) -> bool:
    """
    Write annotation result for one image.  Returns True on success, False
    if the item was already in a terminal state (duplicate delivery).

    Raises ClientError for any other DynamoDB error.
    """
    try:
        table.update_item(
            Key={"image_id": image_id},
            # Only write if the item exists and is not already terminal.
            ConditionExpression=(
                "attribute_exists(image_id) AND "
                "NOT annotation_status IN (:done, :failed)"
            ),
            UpdateExpression=(
                "SET annotation_status       = :status, "
                "    roboflow_job_id         = :job_id, "
                "    num_detections          = :num_det, "
                "    detections              = :dets, "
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
        return True
    except ClientError as err:
        code = err.response["Error"]["Code"]
        if code == "ConditionalCheckFailedException":
            return False
        raise


def lambda_handler(event, context):
    if "body" in event:
        payload = json.loads(event["body"])
    else:
        payload = event

    job_id = payload["job_id"]
    status = payload["status"].upper()
    image_ids: list = payload.get("image_ids", [])
    num_detections = int(payload.get("num_detections", 0))
    detections = _floats_to_decimal(payload.get("detections", []))

    if status not in TERMINAL_STATES:
        logger.warning(
            "Received non-terminal status %s for job_id=%s; ignoring", status, job_id
        )
        return {"statusCode": 200, "body": json.dumps({"skipped": True})}

    # Map Roboflow status to our annotation_status values.
    # SUCCESS with 0 detections → ANNOTATED (distinct from FAILED).
    annotation_status = "ANNOTATED" if status == "SUCCESS" else "FAILED"

    table = _get_table()
    completed_at = datetime.now(timezone.utc).isoformat()

    if not image_ids:
        logger.warning(
            "job_id=%s result received with no image_ids; nothing to update in DynamoDB",
            job_id,
        )
        return {"statusCode": 200, "body": json.dumps({"updated": 0})}

    updated = 0
    duplicates = 0
    for image_id in image_ids:
        try:
            written = _update_image(
                table, image_id, annotation_status, job_id,
                num_detections, detections, completed_at,
            )
            if written:
                updated += 1
            else:
                duplicates += 1
                logger.info(
                    "Duplicate result delivery ignored for image_id=%s "
                    "(already in terminal state)",
                    image_id,
                )
        except ClientError:
            logger.exception(
                "Failed to store annotation result for image_id=%s", image_id
            )
            raise

    logger.info(
        "Annotation results stored: job_id=%s status=%s updated=%d duplicates=%d",
        job_id,
        annotation_status,
        updated,
        duplicates,
    )

    if updated == 0 and duplicates > 0:
        return {"statusCode": 200, "body": json.dumps({"duplicate": True})}

    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "job_id":             job_id,
                "annotation_status":  annotation_status,
                "num_detections":     num_detections,
                "updated":            updated,
                "duplicates":         duplicates,
            }
        ),
    }
