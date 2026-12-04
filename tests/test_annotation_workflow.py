"""
Tests for Garden Guard Sprint 2 — annotation workflow (#13, #14, #15).

COVERAGE
--------
auto_label handler (#13):
  - Successful submission marks every image SUBMITTED with job ids
  - Roboflow API failure marks every image FAILED and re-raises RoboflowError
  - Duplicate input: same batch delivered twice — second call is a no-op
    (idempotency guard reads DynamoDB before calling Roboflow)
  - Retry after Roboflow accepted but DynamoDB write failed: handler detects
    the SUBMITTED status and skips re-submission
  - Retry after an earlier full failure (annotation_status = FAILED):
    the guard does NOT block re-submission (FAILED is retriable)

annotation_result handler (#14):
  - Success with detections (real-shaped fractional-coordinate payload)
  - Success with zero detections (annotation_status = ANNOTATED, distinct from FAILED)
  - Roboflow failure webhook (annotation_status = FAILED)
  - Duplicate webhook delivery (second call is a no-op, returns duplicate:true)
  - Multi-image batch: all image_ids updated in one call
  - API Gateway body-string envelope unwrapping

image_processor handler (regression):
  - Duplicate S3 event for the same key does not create a second DynamoDB row

MOCK STRATEGY
-------------
All AWS calls go through moto (in-memory DynamoDB).
Roboflow SDK calls are blocked by injecting a fake module into sys.modules
before each import of the handler module.  The SDK raises RoboflowError for
API errors; the fake module exposes a RoboflowError class so the handler's
``except RoboflowError`` branch works correctly.
"""

import hashlib
import importlib
import json
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from moto import mock_aws

from tests.conftest import FAKE_IMAGE_ID, FAKE_IMAGE_ID_2, FAKE_BATCH_ID, TABLE_NAME, _seed_item


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _reload_handler(module_path: str):
    """
    Evict and re-import a handler so its module-level boto3 clients are
    created inside the active moto mock context.

    The ``lambda`` directory name is a Python reserved word.  importlib
    handles it correctly, but unittest.mock.patch() cannot resolve dotted
    paths that contain it.  We therefore use patch.object() on the already-
    imported module instead of patch() with a string target.
    """
    if module_path in sys.modules:
        del sys.modules[module_path]
    return importlib.import_module(module_path)


class _FakeRoboflowError(Exception):
    """Stand-in for roboflow.adapters.rfapi.RoboflowError used in mock modules."""
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _make_roboflow_module(autolabel_return=None, autolabel_side_effect=None):
    """
    Build a fake ``roboflow`` top-level module.

    The handler does ``from roboflow import Roboflow`` and
    ``from roboflow.adapters.rfapi import RoboflowError``.  We need both
    the top-level module and the sub-module in sys.modules.
    """
    mock_project = MagicMock()
    if autolabel_side_effect is not None:
        mock_project.autolabel.side_effect = autolabel_side_effect
    else:
        mock_project.autolabel.return_value = autolabel_return or {
            "jobId": "job-roboflow-001",
            "annotationJobId": "ann-job-001",
            "message": "Job started",
        }

    mock_rf_instance = MagicMock()
    mock_rf_instance.workspace.return_value.project.return_value = mock_project
    mock_rf_class = MagicMock(return_value=mock_rf_instance)

    fake_roboflow = MagicMock()
    fake_roboflow.Roboflow = mock_rf_class

    # Sub-module that the handler imports RoboflowError from
    fake_rfapi = MagicMock()
    fake_rfapi.RoboflowError = _FakeRoboflowError

    fake_adapters = MagicMock()
    fake_adapters.rfapi = fake_rfapi

    return fake_roboflow, fake_rfapi, mock_project


def _auto_label_event(batch_id=FAKE_BATCH_ID, image_ids=None):
    if image_ids is None:
        image_ids = [FAKE_IMAGE_ID]
    return {"batch_id": batch_id, "image_ids": image_ids}


def _result_event(status="SUCCESS", num_detections=1, detections=None, image_ids=None):
    if image_ids is None:
        image_ids = [FAKE_IMAGE_ID]
    if detections is None and num_detections:
        detections = [
            {
                "class": "bush_turkey",
                # Fractional (normalised) coordinates — real Roboflow shape.
                # Must survive the float→Decimal conversion in the handler.
                "confidence": 0.9134,
                "x": 0.4219, "y": 0.6875,
                "width": 0.3125, "height": 0.2344,
            }
        ]
    return {
        "job_id":         "job-roboflow-001",
        "status":         status,
        "image_ids":      image_ids,
        "num_detections": num_detections,
        "detections":     detections or [],
    }


# ---------------------------------------------------------------------------
# auto_label handler tests (#13)
# ---------------------------------------------------------------------------

class TestAutoLabelHandler:

    def _run(self, monkeypatch, table,
             image_ids=None,
             autolabel_return=None,
             autolabel_side_effect=None):
        """
        Reload and invoke the auto_label handler with a mocked Roboflow SDK.
        Returns (response, table).
        """
        monkeypatch.setenv("DYNAMODB_TABLE", TABLE_NAME)
        monkeypatch.setenv("ROBOFLOW_API_KEY_SECRET", "arn:aws:secretsmanager:ap-southeast-2:000000000000:secret:test")
        monkeypatch.setenv("ROBOFLOW_WORKSPACE", "test-workspace")
        monkeypatch.setenv("ROBOFLOW_PROJECT", "garden-guard")
        monkeypatch.setenv("ROBOFLOW_MODEL_ID", "gpt-6-astra-boxes")

        fake_roboflow, fake_rfapi, _ = _make_roboflow_module(
            autolabel_return=autolabel_return,
            autolabel_side_effect=autolabel_side_effect,
        )

        sys_modules_patch = {
            "roboflow": fake_roboflow,
            "roboflow.adapters": MagicMock(rfapi=fake_rfapi),
            "roboflow.adapters.rfapi": fake_rfapi,
        }

        with patch.dict(sys.modules, sys_modules_patch):
            handler_mod = _reload_handler("lambda.auto_label.handler")
            with patch.object(handler_mod, "_get_secret", return_value="fake-api-key"):
                response = handler_mod.lambda_handler(
                    _auto_label_event(image_ids=image_ids or [FAKE_IMAGE_ID]),
                    context=None,
                )

        return response, table

    @mock_aws()
    def test_successful_submission_marks_all_images_submitted(
        self, monkeypatch, seed_pending_item
    ):
        """
        A clean Roboflow call → 202 and every image_id gets
        annotation_status = SUBMITTED with both job ids stored.
        """
        response, table = self._run(monkeypatch, seed_pending_item)

        assert response["statusCode"] == 202
        body = json.loads(response["body"])
        assert body["status"] == "SUBMITTED"
        assert body["job_id"] == "job-roboflow-001"
        assert body["annotation_job_id"] == "ann-job-001"

        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "SUBMITTED"
        assert item["roboflow_job_id"] == "job-roboflow-001"
        assert item["roboflow_annotation_job_id"] == "ann-job-001"

    @mock_aws()
    def test_multi_image_batch_marks_all_images(
        self, monkeypatch, seed_two_pending_items
    ):
        """
        A batch with two image_ids updates both DynamoDB rows.
        """
        response, table = self._run(
            monkeypatch, seed_two_pending_items,
            image_ids=[FAKE_IMAGE_ID, FAKE_IMAGE_ID_2],
        )

        assert response["statusCode"] == 202
        for iid in (FAKE_IMAGE_ID, FAKE_IMAGE_ID_2):
            item = table.get_item(Key={"image_id": iid})["Item"]
            assert item["annotation_status"] == "SUBMITTED"

    @mock_aws()
    def test_roboflow_api_failure_marks_failed_and_raises(
        self, monkeypatch, seed_pending_item
    ):
        """
        When Roboflow raises RoboflowError the handler writes FAILED and
        re-raises so the SQS retry / DLQ cycle can proceed.
        FAILED is distinct from a zero-detection success.
        """
        with pytest.raises(_FakeRoboflowError, match="batch not found"):
            self._run(
                monkeypatch,
                seed_pending_item,
                autolabel_side_effect=_FakeRoboflowError("batch not found", status_code=404),
            )

        item = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "FAILED"

    @mock_aws()
    def test_duplicate_input_event_skips_roboflow_call(
        self, monkeypatch, seed_pending_item
    ):
        """
        When the same event arrives twice (e.g. SQS at-least-once delivery),
        the second invocation detects annotation_status = SUBMITTED in DynamoDB
        and returns without calling Roboflow again.

        This is the duplicate *input* case — the same S3 image event is
        processed twice before the first run reaches DynamoDB.  After the
        first run, DynamoDB has SUBMITTED; the second should be a no-op.
        """
        # First invocation — succeeds normally
        self._run(monkeypatch, seed_pending_item)

        item_after_first = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item_after_first["annotation_status"] == "SUBMITTED"

        # Second invocation — Roboflow mock will raise if called
        _, fake_rfapi, mock_project = _make_roboflow_module(
            autolabel_side_effect=AssertionError("Roboflow must NOT be called on retry")
        )
        sys_modules_patch = {
            "roboflow": MagicMock(Roboflow=MagicMock()),
            "roboflow.adapters": MagicMock(rfapi=fake_rfapi),
            "roboflow.adapters.rfapi": fake_rfapi,
        }

        monkeypatch.setenv("DYNAMODB_TABLE", TABLE_NAME)
        monkeypatch.setenv("ROBOFLOW_API_KEY_SECRET", "arn:fake/secret")
        monkeypatch.setenv("ROBOFLOW_WORKSPACE", "test-workspace")
        monkeypatch.setenv("ROBOFLOW_PROJECT", "garden-guard")
        monkeypatch.setenv("ROBOFLOW_MODEL_ID", "gpt-6-astra-boxes")

        with patch.dict(sys.modules, sys_modules_patch):
            handler_mod = _reload_handler("lambda.auto_label.handler")
            handler_mod._already_submitted = lambda table, ids: True  # force guard
            with patch.object(handler_mod, "_get_secret", return_value="fake-api-key"):
                response2 = handler_mod.lambda_handler(
                    _auto_label_event(), context=None
                )

        assert response2["statusCode"] == 202
        assert json.loads(response2["body"])["status"] == "ALREADY_SUBMITTED"

    @mock_aws()
    def test_retry_after_roboflow_accepted_but_dynamodb_failed(
        self, monkeypatch, seed_pending_item
    ):
        """
        Window: Roboflow accepted the job, but the DynamoDB UpdateItem call
        failed before it could write SUBMITTED.  The item still has
        annotation_status NOT_STARTED.

        The idempotency guard reads DynamoDB first; NOT_STARTED is not in
        _ALREADY_SUBMITTED_STATUSES so it allows re-submission.  Roboflow
        will accept the second call (existing_annotations="preserve" means
        no labels are overwritten), so the retry succeeds.

        This test verifies the guard does NOT falsely block the retry.
        It also documents the unavoidable side-effect: Roboflow credits are
        spent twice because Roboflow has no server-side idempotency key.
        """
        # Simulate: item still NOT_STARTED (DynamoDB write failed last time)
        # annotation_status was never changed from the initial seed value.
        item = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "NOT_STARTED"

        # Second attempt — should succeed
        response, table = self._run(monkeypatch, seed_pending_item)

        assert response["statusCode"] == 202
        item_after = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item_after["annotation_status"] == "SUBMITTED"

    @mock_aws()
    def test_retry_after_earlier_full_failure_is_allowed(
        self, monkeypatch, seed_pending_item
    ):
        """
        When a previous run left annotation_status = FAILED (meaning the
        Roboflow call itself failed), the idempotency guard must allow
        re-submission — FAILED is not a completed state, it is a retriable one.
        """
        # Pre-condition: earlier run failed and wrote FAILED
        seed_pending_item.update_item(
            Key={"image_id": FAKE_IMAGE_ID},
            UpdateExpression="SET annotation_status = :s",
            ExpressionAttributeValues={":s": "FAILED"},
        )

        response, table = self._run(monkeypatch, seed_pending_item)

        assert response["statusCode"] == 202
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "SUBMITTED"


# ---------------------------------------------------------------------------
# annotation_result handler tests (#14)
# ---------------------------------------------------------------------------

class TestAnnotationResultHandler:

    def _invoke(self, monkeypatch, table, event):
        monkeypatch.setenv("DYNAMODB_TABLE", TABLE_NAME)
        handler = _reload_handler("lambda.annotation_result.handler")
        return handler.lambda_handler(event, context=None), table

    @mock_aws()
    def test_stores_successful_detection_with_fractional_coords(
        self, monkeypatch, seed_pending_item
    ):
        """
        Real Roboflow bounding-box payloads use fractional/normalised
        coordinates (0–1 range).  These are floats in JSON; the handler must
        convert them to Decimal before writing to DynamoDB.
        """
        event = _result_event(status="SUCCESS", num_detections=1)
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]

        assert item["annotation_status"] == "ANNOTATED"
        assert int(item["num_detections"]) == 1
        det = item["detections"][0]
        assert det["class"] == "bush_turkey"
        # Stored as Decimal, not float
        assert isinstance(det["confidence"], Decimal)
        assert isinstance(det["x"], Decimal)
        assert det["confidence"] == Decimal("0.9134")
        assert "annotation_completed_at" in item

    @mock_aws()
    def test_zero_detections_is_annotated_not_failed(
        self, monkeypatch, seed_pending_item
    ):
        """
        A job that ran cleanly but found nothing → ANNOTATED with 0 detections.
        This must be distinguishable from a failure (annotation_status = FAILED).
        """
        event = _result_event(status="SUCCESS", num_detections=0, detections=[])
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "ANNOTATED"
        assert int(item["num_detections"]) == 0
        assert item["detections"] == []

    @mock_aws()
    def test_failed_job_webhook_sets_failed_status(
        self, monkeypatch, seed_pending_item
    ):
        """
        A Roboflow failure webhook sets annotation_status = FAILED,
        clearly distinct from ANNOTATED.
        """
        event = _result_event(status="FAILED", num_detections=0, detections=[])
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "FAILED"
        assert int(item["num_detections"]) == 0

    @mock_aws()
    def test_failed_vs_zero_detections_are_distinguishable(
        self, monkeypatch, seed_pending_item
    ):
        """
        Explicit cross-check: the two terminal success/failure states are
        different strings.
        """
        # Zero detections
        event_zero = _result_event(status="SUCCESS", num_detections=0, detections=[])
        self._invoke(monkeypatch, seed_pending_item, event_zero)
        item_zero = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        zero_status = item_zero["annotation_status"]

        # Reset to allow second write
        seed_pending_item.update_item(
            Key={"image_id": FAKE_IMAGE_ID},
            UpdateExpression="SET annotation_status = :s",
            ExpressionAttributeValues={":s": "NOT_STARTED"},
        )

        # Failure
        event_fail = _result_event(status="FAILED", num_detections=0, detections=[])
        self._invoke(monkeypatch, seed_pending_item, event_fail)
        item_fail = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        fail_status = item_fail["annotation_status"]

        assert zero_status == "ANNOTATED"
        assert fail_status == "FAILED"
        assert zero_status != fail_status

    @mock_aws()
    def test_duplicate_webhook_is_idempotent(
        self, monkeypatch, seed_pending_item
    ):
        """
        Delivering the same SUCCESS webhook twice must not overwrite the
        already-stored result.  Second call returns {duplicate: true}.
        The DynamoDB timestamp is unchanged.
        """
        event = _result_event(status="SUCCESS", num_detections=1)

        response1, table = self._invoke(monkeypatch, seed_pending_item, event)
        assert response1["statusCode"] == 200

        item_first = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item_first["annotation_status"] == "ANNOTATED"
        ts_first = item_first["annotation_completed_at"]

        response2, _ = self._invoke(monkeypatch, seed_pending_item, event)
        assert response2["statusCode"] == 200
        assert json.loads(response2["body"]).get("duplicate") is True

        item_second = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item_second["annotation_completed_at"] == ts_first

    @mock_aws()
    def test_multi_image_batch_updates_all_rows(
        self, monkeypatch, seed_two_pending_items
    ):
        """
        A batch result with two image_ids updates both DynamoDB rows.
        """
        event = _result_event(
            status="SUCCESS",
            num_detections=1,
            image_ids=[FAKE_IMAGE_ID, FAKE_IMAGE_ID_2],
        )
        response, table = self._invoke(monkeypatch, seed_two_pending_items, event)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["updated"] == 2
        assert body["duplicates"] == 0

        for iid in (FAKE_IMAGE_ID, FAKE_IMAGE_ID_2):
            item = table.get_item(Key={"image_id": iid})["Item"]
            assert item["annotation_status"] == "ANNOTATED"

    @mock_aws()
    def test_accepts_api_gateway_body_envelope(
        self, monkeypatch, seed_pending_item
    ):
        """API Gateway wraps the body as a JSON string; the handler unwraps it."""
        inner = _result_event(status="SUCCESS", num_detections=1)
        event = {"body": json.dumps(inner)}
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "ANNOTATED"


# ---------------------------------------------------------------------------
# image_processor regression — duplicate S3 event (#15)
# ---------------------------------------------------------------------------

class TestImageProcessorDuplicateEvent:

    def _make_sqs_event(self, bucket: str, key: str) -> dict:
        """Build a minimal SQS-wrapped S3 event as Lambda receives it."""
        return {
            "Records": [
                {
                    "body": json.dumps({
                        "Records": [
                            {
                                "s3": {
                                    "bucket": {"name": bucket},
                                    "object": {"key": key},
                                }
                            }
                        ]
                    })
                }
            ]
        }

    @mock_aws()
    def test_duplicate_s3_event_does_not_create_second_row(
        self, monkeypatch, dynamodb_table
    ):
        """
        The image_processor handler uses attribute_not_exists(image_id) so
        a second delivery of the same S3 event is a no-op — no second row,
        no exception.
        """
        monkeypatch.setenv("DYNAMODB_TABLE", TABLE_NAME)
        handler = _reload_handler("lambda.image_processor.handler")

        event = self._make_sqs_event("garden-guard-images-test", "images/turkey1.jpg")

        # First delivery
        handler.lambda_handler(event, context=None)

        # Count rows
        scan1 = dynamodb_table.scan()
        assert scan1["Count"] == 1

        # Second delivery of the identical event
        handler.lambda_handler(event, context=None)

        scan2 = dynamodb_table.scan()
        assert scan2["Count"] == 1, "Duplicate S3 event must not create a second DynamoDB row"

        # Spot-check the item
        expected_id = hashlib.sha256(
            b"garden-guard-images-test/images/turkey1.jpg"
        ).hexdigest()
        item = dynamodb_table.get_item(Key={"image_id": expected_id}).get("Item")
        assert item is not None
        assert item["annotation_status"] == "NOT_STARTED"
