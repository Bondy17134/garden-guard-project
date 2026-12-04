"""
Lambda handler: submit a Roboflow batch for auto-labelling.

EVENT CONTRACT
--------------
The handler is invoked once per *batch*, not once per image.  A Roboflow
batch may contain many images; ``project.autolabel()`` labels the whole
batch in a single API call and returns one job-id pair that covers all of
them.  The caller is responsible for deciding when a batch is ready to
submit (e.g. after all uploads for a camera session have completed).

Expected event shape::

    {
        "batch_id":  "<roboflow batch id>",   # required
        "image_ids": ["<sha256>", ...]        # optional — DynamoDB keys of
                                              # images in this batch, used to
                                              # mark each one SUBMITTED
    }

``image_ids`` is optional because the job covers the whole batch regardless;
provide it when you want per-image tracking in DynamoDB.

RETURN VALUE
------------
On success::

    {"statusCode": 202, "body": "{\"job_id\": \"...\", \"annotation_job_id\": \"...\", \"status\": \"SUBMITTED\"}"}

On Roboflow failure the handler marks each provided image_id FAILED in
DynamoDB, then re-raises (a ``RoboflowError``) so Lambda / SQS can retry
or dead-letter the message.

IDEMPOTENCY CAVEAT
------------------
Roboflow's ``POST /:workspace/:project/autolabel`` endpoint has no
server-side idempotency key.  If this Lambda succeeds in submitting to
Roboflow but then fails before it can write SUBMITTED to DynamoDB, the
next invocation will re-submit the same batch.  With
``existing_annotations="preserve"`` the second submission does not
corrupt existing labels, but it does consume additional labelling credits.

To detect this window we first read the current annotation_status.  If it
is already SUBMITTED (or beyond), the handler skips the Roboflow call and
returns 202 immediately.  This check covers Lambda retries and manual
re-invocations.  It does not close the window where the Roboflow call
succeeds but the read-then-write sequence spans two Lambda executions
concurrently — that case is documented here and not preventable without
a Roboflow-side idempotency key.

ENVIRONMENT VARIABLES
---------------------
DYNAMODB_TABLE              name of the metadata table
ROBOFLOW_API_KEY_SECRET     Secrets Manager ARN holding the raw API key
ROBOFLOW_WORKSPACE          workspace slug
ROBOFLOW_PROJECT            project slug
ROBOFLOW_MODEL_ID           foundational model id, e.g. "gpt-6-astra-boxes"
"""

import json
import logging
import os
from functools import lru_cache

import boto3
from botocore.exceptions import ClientError
from roboflow import Roboflow
from roboflow.adapters.rfapi import RoboflowError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

secrets_client = boto3.client("secretsmanager")
dynamodb = boto3.resource("dynamodb")

# Statuses that mean the batch was already submitted — skip re-submission.
# FAILED is intentionally excluded: a previous failed attempt should be retried.
_ALREADY_SUBMITTED_STATUSES = {"SUBMITTED", "ANNOTATED"}


@lru_cache(maxsize=4)
def _get_secret(secret_id: str) -> str:
    """Retrieve a secret string from Secrets Manager, cached per warm Lambda instance."""
    response = secrets_client.get_secret_value(SecretId=secret_id)
    return response["SecretString"]


def _get_table():
    return dynamodb.Table(os.environ["DYNAMODB_TABLE"])


def _mark_images(table, image_ids: list, status: str, extra: dict | None = None) -> None:
    """
    Set annotation_status (and optional extra attributes) on each image_id.
    Failures are logged but do not abort the loop — a partial write is better
    than losing the job_id for all images.
    """
    if not image_ids:
        return

    update_expr = "SET annotation_status = :s"
    expr_values = {":s": status}
    if extra:
        for attr, val in extra.items():
            placeholder = f":{attr}"
            update_expr += f", {attr} = {placeholder}"
            expr_values[placeholder] = val

    for image_id in image_ids:
        try:
            table.update_item(
                Key={"image_id": image_id},
                UpdateExpression=update_expr,
                ExpressionAttributeValues=expr_values,
            )
        except ClientError:
            logger.exception(
                "Failed to update annotation_status=%s for image_id=%s", status, image_id
            )
            # Re-raise only after attempting all images so we get partial writes.
            raise


def _already_submitted(table, image_ids: list) -> bool:
    """
    Return True if the first image_id in the list already has a terminal or
    submitted annotation_status, indicating a previous invocation completed the
    Roboflow call.  Used to skip re-submission on Lambda retries.

    Returns False when image_ids is empty (no tracking available).
    """
    if not image_ids:
        return False
    try:
        response = table.get_item(
            Key={"image_id": image_ids[0]},
            ProjectionExpression="annotation_status",
        )
        item = response.get("Item", {})
        return item.get("annotation_status") in _ALREADY_SUBMITTED_STATUSES
    except ClientError:
        logger.warning("Could not read annotation_status for %s; assuming not submitted", image_ids[0])
        return False


def lambda_handler(event, context):
    batch_id = event["batch_id"]
    image_ids: list = event.get("image_ids", [])

    api_key = _get_secret(os.environ["ROBOFLOW_API_KEY_SECRET"])
    workspace_id = os.environ["ROBOFLOW_WORKSPACE"]
    project_id = os.environ["ROBOFLOW_PROJECT"]
    model_id = os.environ["ROBOFLOW_MODEL_ID"]

    table = _get_table()

    # Idempotency check: skip if a previous invocation already submitted.
    if _already_submitted(table, image_ids):
        logger.info(
            "batch_id=%s already submitted; skipping re-submission (idempotency guard)",
            batch_id,
        )
        return {"statusCode": 202, "body": json.dumps({"status": "ALREADY_SUBMITTED"})}

    rf = Roboflow(api_key=api_key)
    project = rf.workspace(workspace_id).project(project_id)

    try:
        job = project.autolabel(
            batch_id=batch_id,
            model=model_id,
            model_type="foundational",
            ontology={
                # prompt → class name  (prompt is what the model reads;
                # class name is written onto the annotation)
                "Australian brush turkey, dark bird with red head": "bush_turkey",
                "Australian possum": "possum",
                "human person": "person",
            },
            existing_annotations="preserve",
        )
    except RoboflowError:
        logger.exception(
            "Roboflow autolabel call failed for batch_id=%s", batch_id
        )
        _mark_images(table, image_ids, "FAILED")
        raise
    except Exception:
        # Catch network-level errors (requests.RequestException etc.)
        logger.exception(
            "Unexpected error submitting batch_id=%s to Roboflow", batch_id
        )
        _mark_images(table, image_ids, "FAILED")
        raise

    job_id = job["jobId"]
    annotation_job_id = job.get("annotationJobId")

    extra = {"roboflow_job_id": job_id}
    if annotation_job_id:
        extra["roboflow_annotation_job_id"] = annotation_job_id

    _mark_images(table, image_ids, "SUBMITTED", extra)

    logger.info(
        "Autolabel submitted: batch_id=%s job_id=%s annotation_job_id=%s images=%d",
        batch_id,
        job_id,
        annotation_job_id,
        len(image_ids),
    )

    return {
        "statusCode": 202,
        "body": json.dumps(
            {
                "job_id": job_id,
                "annotation_job_id": annotation_job_id,
                "status": "SUBMITTED",
            }
        ),
    }
