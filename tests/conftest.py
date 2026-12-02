"""
Shared pytest fixtures for the Garden Guard Lambda test suite.

All AWS calls are intercepted by moto so no real credentials are required.
"""

import os
import pytest
import boto3
from moto import mock_aws


TABLE_NAME = "garden-guard-image-metadata"

# Two stable image IDs — same derivation as image_processor (SHA-256 of "bucket/key")
import hashlib
FAKE_IMAGE_ID   = hashlib.sha256(b"garden-guard-images-test/images/turkey1.jpg").hexdigest()
FAKE_IMAGE_ID_2 = hashlib.sha256(b"garden-guard-images-test/images/turkey2.jpg").hexdigest()

FAKE_BATCH_ID = "batch-sprint2-001"


@pytest.fixture(autouse=True)
def aws_credentials(monkeypatch):
    """Block all real AWS calls."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")


@pytest.fixture()
def dynamodb_table(aws_credentials):
    """
    Moto DynamoDB table that mirrors the Terraform schema.
    Yielded inside the mock_aws context so all boto3 calls within a test
    hit the in-memory table.
    """
    with mock_aws():
        client = boto3.client("dynamodb", region_name="ap-southeast-2")
        client.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "image_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "image_id", "AttributeType": "S"}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        resource = boto3.resource("dynamodb", region_name="ap-southeast-2")
        yield resource.Table(TABLE_NAME)


def _seed_item(table, image_id: str, annotation_status: str = "NOT_STARTED") -> None:
    """Insert a minimal item as image_processor would create it."""
    table.put_item(
        Item={
            "image_id":          image_id,
            "s3_bucket":         "garden-guard-images-test",
            "s3_key":            f"images/{image_id[:8]}.jpg",
            "processing_status": "PENDING",
            "annotation_status": annotation_status,
            "created_at":        "2026-01-01T00:00:00+00:00",
        }
    )


@pytest.fixture()
def seed_pending_item(dynamodb_table):
    """Single PENDING item, returns the table."""
    _seed_item(dynamodb_table, FAKE_IMAGE_ID)
    return dynamodb_table


@pytest.fixture()
def seed_two_pending_items(dynamodb_table):
    """Two PENDING items (simulates a two-image batch), returns the table."""
    _seed_item(dynamodb_table, FAKE_IMAGE_ID)
    _seed_item(dynamodb_table, FAKE_IMAGE_ID_2)
    return dynamodb_table
