"""
Shared pytest fixtures for the Garden Guard Lambda test suite.

All AWS calls are intercepted by moto so no real credentials are needed.
"""

import os
import pytest
import boto3
from moto import mock_aws


TABLE_NAME = "garden-guard-image-metadata"
FAKE_IMAGE_ID = "abc123def456" * 4  # 48-char hex stand-in


@pytest.fixture(autouse=True)
def aws_credentials(monkeypatch):
    """Prevent any accidental real AWS calls."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")


@pytest.fixture()
def dynamodb_table(aws_credentials):
    """
    Spin up a moto DynamoDB table that mirrors the Terraform schema
    and yield the boto3 Table resource.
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


@pytest.fixture()
def seed_pending_item(dynamodb_table):
    """
    Insert a minimal PENDING item (as image_processor would create) so
    annotation handlers have something to update.
    """
    dynamodb_table.put_item(
        Item={
            "image_id":          FAKE_IMAGE_ID,
            "s3_bucket":         "garden-guard-images-test",
            "s3_key":            "images/test.jpg",
            "processing_status": "PENDING",
            "annotation_status": "NOT_STARTED",
            "created_at":        "2026-01-01T00:00:00+00:00",
        }
    )
    return dynamodb_table
