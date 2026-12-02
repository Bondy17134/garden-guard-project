# -----------------------------------------------------------------------
# auto_label Lambda
#
# Invoked manually (or via EventBridge / Step Functions) to submit a
# Roboflow batch for auto-labelling.  NOT triggered from SQS — it
# receives a custom event with {batch_id, image_ids}.
# -----------------------------------------------------------------------

data "archive_file" "auto_label" {
  type        = "zip"
  source_file = "${path.module}/../lambda/auto_label/handler.py"
  output_path = "${path.module}/auto_label.zip"
}

resource "aws_iam_role" "auto_label" {
  name               = "garden-guard-auto-label-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

resource "aws_iam_role_policy_attachment" "auto_label_logging" {
  role       = aws_iam_role.auto_label.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# DynamoDB: UpdateItem on the metadata table (mark SUBMITTED / FAILED)
data "aws_iam_policy_document" "auto_label_dynamodb" {
  statement {
    sid    = "UpdateImageMetadata"
    effect = "Allow"

    actions   = ["dynamodb:UpdateItem", "dynamodb:GetItem"]
    resources = [aws_dynamodb_table.image_metadata.arn]
  }
}

resource "aws_iam_role_policy" "auto_label_dynamodb" {
  name   = "garden-guard-auto-label-dynamodb"
  role   = aws_iam_role.auto_label.id
  policy = data.aws_iam_policy_document.auto_label_dynamodb.json
}

# Secrets Manager: read the Roboflow API key
data "aws_iam_policy_document" "auto_label_secrets" {
  statement {
    sid    = "ReadRoboflowApiKey"
    effect = "Allow"

    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.roboflow_api_key.arn]
  }
}

resource "aws_iam_role_policy" "auto_label_secrets" {
  name   = "garden-guard-auto-label-secrets"
  role   = aws_iam_role.auto_label.id
  policy = data.aws_iam_policy_document.auto_label_secrets.json
}

resource "aws_lambda_function" "auto_label" {
  function_name = "garden-guard-auto-label"

  filename         = data.archive_file.auto_label.output_path
  source_code_hash = data.archive_file.auto_label.output_base64sha256

  role    = aws_iam_role.auto_label.arn
  handler = "handler.lambda_handler"
  runtime = "python3.13"

  # Roboflow API calls can be slow on large batches
  timeout     = 60
  memory_size = 256

  depends_on = [aws_iam_role_policy_attachment.auto_label_logging]

  tags = {
    Project = "GardenGuard"
    Sprint  = "Sprint2"
  }

  environment {
    variables = {
      DYNAMODB_TABLE          = aws_dynamodb_table.image_metadata.name
      ROBOFLOW_API_KEY_SECRET = aws_secretsmanager_secret.roboflow_api_key.arn
      ROBOFLOW_WORKSPACE      = var.roboflow_workspace
      ROBOFLOW_PROJECT        = var.roboflow_project
      ROBOFLOW_MODEL_ID       = var.roboflow_model_id
    }
  }
}

resource "aws_cloudwatch_log_group" "auto_label" {
  name              = "/aws/lambda/garden-guard-auto-label"
  retention_in_days = 7

  tags = {
    Project = "GardenGuard"
  }
}
