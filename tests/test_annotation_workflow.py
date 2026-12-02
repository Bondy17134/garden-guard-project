"""
Tests for Garden Guard Sprint 2 issues #13, #14, and #15.

Covers:
  - #13  Roboflow auto-annotation integration (auto_label handler)
  - #14  Annotation result storage (annotation_result handler)
  - #15  Workflow test cases:
           • successful detection
           • valid response with zero detections
           • Roboflow API failure
           • duplicate event (idempotency / no duplicate writes)
         Plus assertions distinguishing a Roboflow failure from a
         successful zero-detection run.

All AWS calls go through moto; all Roboflow SDK calls are mocked with
unittest.mock so no network traffic or credentials are required.
"""

import importlib
import json
import os
import sys
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from tests.conftest import FAKE_IMAGE_ID, TABLE_NAME


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _reload_handler(module_path: str):
    """
    Force-reload a handler module so that its module-level boto3 clients
    are created inside the active moto context.
    """
    if module_path in sys.modules:
        del sys.modules[module_path]
    return importlib.import_module(module_path)


def _auto_label_event(image_id=FAKE_IMAGE_ID, batch_id="batch-001"):
    return {"image_id": image_id, "batch_id": batch_id}


def _result_event(status="SUCCESS", num_detections=1, detections=None):
    if detections is None:
        detections = [
            {
                "class": "bush_turkey",
                "confidence": 0.91,
                "x": 120, "y": 340,
                "width": 80, "height": 60,
            }
        ] if num_detections else []
    return {
        "image_id":       FAKE_IMAGE_ID,
        "job_id":         "job-roboflow-001",
        "status":         status,
        "num_detections": num_detections,
        "detections":     detections,
    }


def _fake_roboflow_job(job_id="job-roboflow-001", annotation_job_id="ann-001"):
    return {"jobId": job_id, "annotationJobId": annotation_job_id}


# ---------------------------------------------------------------------------
# Issue #13 — Roboflow integration (auto_label handler)
# ---------------------------------------------------------------------------

class TestAutoLabelHandler:
    """#13: auto_label handler submits to Roboflow and updates DynamoDB."""

    def _run(self, monkeypatch, seed_pending_item, job_return=None, side_effect=None):
        """
        Helper: set up environment + mocks, reload the handler inside the
        active moto context, invoke it, and return (response, table).

        ``patch("lambda.auto_label.handler.Roboflow")`` fails because
        ``lambda`` is a Python keyword and cannot appear in a dotted patch
        path.  We work around this by importing the module via importlib and
        then using ``patch.object`` to replace the ``Roboflow`` name inside
        the already-imported module object.

        ``roboflow`` is not installed in the test venv (it's a Lambda
        dependency only), so we inject a fake module into sys.modules before
        the import and remove it afterwards to keep the module cache clean.
        """
        monkeypatch.setenv("DYNAMODB_TABLE", TABLE_NAME)
        monkeypatch.setenv("ROBOFLOW_API_KEY_SECRET", "arn:fake/secret")
        monkeypatch.setenv("ROBOFLOW_WORKSPACE", "test-workspace")
        monkeypatch.setenv("ROBOFLOW_PROJECT", "garden-guard")
        monkeypatch.setenv("ROBOFLOW_MODEL_ID", "florence-2")

        mock_project = MagicMock()
        if side_effect:
            mock_project.autolabel.side_effect = side_effect
        else:
            mock_project.autolabel.return_value = job_return or _fake_roboflow_job()

        mock_rf_instance = MagicMock()
        mock_rf_instance.workspace.return_value.project.return_value = mock_project
        mock_rf_class = MagicMock(return_value=mock_rf_instance)

        # Build a fake ``roboflow`` top-level module with a ``Roboflow`` class
        # so the handler's ``from roboflow import Roboflow`` succeeds.
        fake_roboflow_module = MagicMock()
        fake_roboflow_module.Roboflow = mock_rf_class

        with patch.dict(sys.modules, {"roboflow": fake_roboflow_module}):
            handler_mod = _reload_handler("lambda.auto_label.handler")
            with patch.object(handler_mod, "_get_secret", return_value="fake-api-key"):
                response = handler_mod.lambda_handler(
                    _auto_label_event(), context=None
                )

        return response, seed_pending_item
    @mock_aws()
    def test_submits_job_and_marks_submitted(self, monkeypatch, seed_pending_item):
        """Successful Roboflow call → 202, DynamoDB annotation_status = SUBMITTED."""
        response, table = self._run(monkeypatch, seed_pending_item)

        assert response["statusCode"] == 202
        body = json.loads(response["body"])
        assert body["status"] == "SUBMITTED"
        assert body["job_id"] == "job-roboflow-001"

        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "SUBMITTED"
        assert item["roboflow_job_id"] == "job-roboflow-001"

    @mock_aws()
    def test_roboflow_failure_marks_failed_and_raises(self, monkeypatch, seed_pending_item):
        """
        When Roboflow raises, the handler must set annotation_status = FAILED
        in DynamoDB and re-raise so Lambda can retry / DLQ the message.
        This distinguishes a Roboflow failure from a zero-detection success.
        """
        with pytest.raises(RuntimeError, match="Roboflow unavailable"):
            self._run(
                monkeypatch,
                seed_pending_item,
                side_effect=RuntimeError("Roboflow unavailable"),
            )

        item = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "FAILED"


# ---------------------------------------------------------------------------
# Issue #14 — Annotation result storage (annotation_result handler)
# ---------------------------------------------------------------------------

class TestAnnotationResultHandler:
    """#14: annotation_result handler writes Roboflow webhook payload to DynamoDB."""

    def _invoke(self, monkeypatch, seed_pending_item, event):
        monkeypatch.setenv("DYNAMODB_TABLE", TABLE_NAME)
        handler = _reload_handler("lambda.annotation_result.handler")
        return handler.lambda_handler(event, context=None), seed_pending_item

    # -- #15 test case 1: successful detection --

    @mock_aws()
    def test_stores_successful_detection(self, monkeypatch, seed_pending_item):
        """
        A webhook with status=SUCCESS and one detection stores the result
        and sets annotation_status = ANNOTATED.
        """
        event = _result_event(status="SUCCESS", num_detections=1)
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]

        assert item["annotation_status"] == "ANNOTATED"
        assert int(item["num_detections"]) == 1
        assert len(item["detections"]) == 1
        assert item["detections"][0]["class"] == "bush_turkey"
        assert "annotation_completed_at" in item

    # -- #15 test case 2: zero detections --

    @mock_aws()
    def test_stores_zero_detections(self, monkeypatch, seed_pending_item):
        """
        A successful Roboflow job that found nothing sets
        annotation_status = ANNOTATED and num_detections = 0.
        This is distinct from a FAILED status.
        """
        event = _result_event(status="SUCCESS", num_detections=0, detections=[])
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]

        assert item["annotation_status"] == "ANNOTATED"
        assert int(item["num_detections"]) == 0
        assert item["detections"] == []

    # -- #15 test case 3: Roboflow failure (webhook) --

    @mock_aws()
    def test_stores_failed_job(self, monkeypatch, seed_pending_item):
        """
        A webhook reporting status=FAILED sets annotation_status = FAILED,
        num_detections = 0, and stores an empty detections list.
        It is clearly distinguishable from a zero-detection success:
        annotation_status is FAILED, not ANNOTATED.
        """
        event = _result_event(status="FAILED", num_detections=0, detections=[])
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]

        assert item["annotation_status"] == "FAILED"
        assert int(item["num_detections"]) == 0

    # -- #15 test case 4: duplicate delivery (idempotency) --

    @mock_aws()
    def test_duplicate_webhook_is_idempotent(self, monkeypatch, seed_pending_item):
        """
        Delivering the same SUCCESS webhook twice must not overwrite the
        already-stored result.  The second call returns a 200 with
        ``duplicate: true`` and the DynamoDB item is unchanged.
        """
        event = _result_event(status="SUCCESS", num_detections=1)

        # First delivery
        response1, table = self._invoke(monkeypatch, seed_pending_item, event)
        assert response1["statusCode"] == 200

        item_after_first = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item_after_first["annotation_status"] == "ANNOTATED"
        ts_first = item_after_first["annotation_completed_at"]

        # Second delivery of the identical event
        response2, _ = self._invoke(monkeypatch, seed_pending_item, event)
        assert response2["statusCode"] == 200
        body2 = json.loads(response2["body"])
        assert body2.get("duplicate") is True

        # DynamoDB item must be unchanged
        item_after_second = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item_after_second["annotation_status"] == "ANNOTATED"
        assert item_after_second["annotation_completed_at"] == ts_first

    # -- distinction test: FAILED vs zero-detections --

    @mock_aws()
    def test_failed_vs_zero_detections_are_distinguishable(
        self, monkeypatch, seed_pending_item
    ):
        """
        A Roboflow failure and a successful run with zero detections must
        produce different annotation_status values so callers can tell them apart.
        """
        # Test zero-detections
        event_zero = _result_event(status="SUCCESS", num_detections=0, detections=[])
        self._invoke(monkeypatch, seed_pending_item, event_zero)
        item_zero = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        zero_det_status = item_zero["annotation_status"]

        # Reset item to NOT_STARTED for the failure test
        seed_pending_item.update_item(
            Key={"image_id": FAKE_IMAGE_ID},
            UpdateExpression="SET annotation_status = :s",
            ExpressionAttributeValues={":s": "NOT_STARTED"},
        )

        event_fail = _result_event(status="FAILED", num_detections=0, detections=[])
        self._invoke(monkeypatch, seed_pending_item, event_fail)
        item_fail = seed_pending_item.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        fail_status = item_fail["annotation_status"]

        assert zero_det_status != fail_status, (
            f"Zero-detection status ({zero_det_status!r}) must differ "
            f"from failure status ({fail_status!r})"
        )
        assert zero_det_status == "ANNOTATED"
        assert fail_status == "FAILED"

    # -- API Gateway envelope unwrapping --

    @mock_aws()
    def test_accepts_api_gateway_envelope(self, monkeypatch, seed_pending_item):
        """The handler unwraps a JSON string in the ``body`` key (API GW format)."""
        inner = _result_event(status="SUCCESS", num_detections=1)
        event = {"body": json.dumps(inner)}
        response, table = self._invoke(monkeypatch, seed_pending_item, event)

        assert response["statusCode"] == 200
        item = table.get_item(Key={"image_id": FAKE_IMAGE_ID})["Item"]
        assert item["annotation_status"] == "ANNOTATED"
