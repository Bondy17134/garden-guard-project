# -----------------------------------------------------------------------
# Secrets Manager secret for the Roboflow API key
#
# Terraform creates the secret shell; the actual key value must be set
# out-of-band via the console or:
#
#   aws secretsmanager put-secret-value \
#     --secret-id <arn> \
#     --secret-string '{"api_key":"YOUR_KEY_HERE"}'
#
# or simply as a plain string:
#
#   aws secretsmanager put-secret-value \
#     --secret-id <arn> \
#     --secret-string 'YOUR_KEY_HERE'
#
# The Lambda reads it as a plain string (SecretString).
# -----------------------------------------------------------------------

resource "aws_secretsmanager_secret" "roboflow_api_key" {
  name        = "garden-guard/roboflow-api-key"
  description = "Roboflow API key used by the auto_label Lambda"

  tags = {
    Project   = "GardenGuard"
    ManagedBy = "Terraform"
  }
}
