"""
Lambda handler: submit an image batch to Roboflow auto-labelling.

Triggered with an event that carries the image_id (DynamoDB key) and the
Roboflow batch_id.  On success it marks annotation_status = SUBMITTED in
DynamoDB and returns the Roboflow job identifiers.  On any Roboflow error
it marks annotation_status = FAILED and re-raises so Lambda / SQS can
retry or dead-letter the message.
"""

import json
import logging
import os
from functools import lru_cache

import boto3
from botocore.exceptions import ClientError
from roboflow import Roboflow

logger = logging.getLogger()
logger.setLevel(logging.INFO)

secrets_client = boto3.client("secretsmanager")
dynamodb = boto3.resource("dynamodb")


@lru_cache(maxsize=4)
def _get_secret(secret_id: str) -> str:
    """Retrieve a secret string from Secrets Manager (cached per Lambda instance)."""
    response = secrets_client.get_secret_value(SecretId=secret_id)
    return response["SecretString"]


def _get_table():
    """Return the DynamoDB table, resolved from the environment."""
    table_name = os.environ["DYNAMODB_TABLE"]
    return dynamodb.Table(table_name)


def _mark_status(table, image_id: str, status: str, extra: dict | None = None) -> None:
    """
    Update annotation_status for an image_id.

    ``extra`` is an optional dict of additional attribute name→value pairs to
    set in the same update expression (e.g. job_id, annotation_job_id).
    """
    update_expr = "SET annotation_status = :s"
    expr_values = {":s": status}

    if extra:
        for attr, val in extra.items():
            placeholder = f":{attr}"
            update_expr += f", {attr} = {placeholder}"
            expr_values[placeholder] = val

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
        raise


def lambda_handler(event, context):
    """
    Expected event shape::

        {
            "image_id": "<sha256 hex>",   # DynamoDB primary key
            "batch_id": "<roboflow batch>"
        }
    """
    image_id = event["image_id"]
    batch_id = event["batch_id"]

    api_key = _get_secret(os.environ["ROBOFLOW_API_KEY_SECRET"])
    workspace_id = os.environ["ROBOFLOW_WORKSPACE"]
    project_id = os.environ["ROBOFLOW_PROJECT"]
    model_id = os.environ["ROBOFLOW_MODEL_ID"]

    table = _get_table()

    rf = Roboflow(api_key=api_key)
    workspace = rf.workspace(workspace_id)
    project = workspace.project(project_id)

    try:
        job = project.autolabel(
            batch_id=batch_id,
            model=model_id,
            model_type="foundational",
            ontology={
                "Australian brush turkey, dark bird with red head": "bush_turkey",
                "Australian possum": "possum",
                "human person": "person",
            },
            existing_annotations="preserve",
        )
    except Exception:
        logger.exception(
            "Roboflow autolabel call failed for batch_id=%s image_id=%s",
            batch_id,
            image_id,
        )
        _mark_status(table, image_id, "FAILED")
        raise

    job_id = job["jobId"]
    annotation_job_id = job.get("annotationJobId")

    extra = {"roboflow_job_id": job_id}
    if annotation_job_id:
        extra["roboflow_annotation_job_id"] = annotation_job_id

    _mark_status(table, image_id, "SUBMITTED", extra)

    logger.info(
        "Autolabel submitted: image_id=%s job_id=%s annotation_job_id=%s",
        image_id,
        job_id,
        annotation_job_id,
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
