# -----------------------------------------------------------------------
# annotation_result Lambda
#
# Receives Roboflow webhook POSTs (or direct invocations) and writes
# the annotation outcome back to DynamoDB.
#
# Exposed via a Lambda Function URL (no API Gateway needed — Roboflow
# only needs an HTTPS endpoint to POST to, and Function URL is free
# and simpler than API Gateway for a single-endpoint webhook).
# -----------------------------------------------------------------------

data "archive_file" "annotation_result" {
  type        = "zip"
  source_file = "${path.module}/../lambda/annotation_result/handler.py"
  output_path = "${path.module}/annotation_result.zip"
}

resource "aws_iam_role" "annotation_result" {
  name               = "garden-guard-annotation-result-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

resource "aws_iam_role_policy_attachment" "annotation_result_logging" {
  role       = aws_iam_role.annotation_result.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# DynamoDB: UpdateItem only — this handler never creates rows
data "aws_iam_policy_document" "annotation_result_dynamodb" {
  statement {
    sid    = "UpdateAnnotationResults"
    effect = "Allow"

    actions   = ["dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.image_metadata.arn]
  }
}

resource "aws_iam_role_policy" "annotation_result_dynamodb" {
  name   = "garden-guard-annotation-result-dynamodb"
  role   = aws_iam_role.annotation_result.id
  policy = data.aws_iam_policy_document.annotation_result_dynamodb.json
}

resource "aws_lambda_function" "annotation_result" {
  function_name = "garden-guard-annotation-result"

  filename         = data.archive_file.annotation_result.output_path
  source_code_hash = data.archive_file.annotation_result.output_base64sha256

  role    = aws_iam_role.annotation_result.arn
  handler = "handler.lambda_handler"
  runtime = "python3.13"

  timeout     = 30
  memory_size = 128

  depends_on = [aws_iam_role_policy_attachment.annotation_result_logging]

  tags = {
    Project = "GardenGuard"
    Sprint  = "Sprint2"
  }

  environment {
    variables = {
      DYNAMODB_TABLE = aws_dynamodb_table.image_metadata.name
    }
  }
}

# Lambda Function URL — HTTPS endpoint Roboflow will POST to.
# CORS is not needed (Roboflow POSTs from a server, not a browser).
resource "aws_lambda_function_url" "annotation_result" {
  function_name      = aws_lambda_function.annotation_result.function_name
  authorization_type = "NONE" # Public webhook endpoint; Roboflow does not support IAM signing.
                               # Add a shared-secret header check in the handler if you need auth.
}

resource "aws_cloudwatch_log_group" "annotation_result" {
  name              = "/aws/lambda/garden-guard-annotation-result"
  retention_in_days = 7

  tags = {
    Project = "GardenGuard"
  }
}

output "annotation_result_webhook_url" {
  description = "Configure this URL as the webhook endpoint in the Roboflow dashboard."
  value       = aws_lambda_function_url.annotation_result.function_url
}
