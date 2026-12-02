# -----------------------------------------------------------------------
# Input variables for Garden Guard Terraform configuration
# -----------------------------------------------------------------------

variable "roboflow_workspace" {
  description = "Roboflow workspace slug (e.g. 'my-org')."
  type        = string
}

variable "roboflow_project" {
  description = "Roboflow project slug within the workspace."
  type        = string
}

variable "roboflow_model_id" {
  description = "Foundational model id to use for auto-labelling (e.g. 'gpt-6-astra-boxes')."
  type        = string
  default     = "gpt-6-astra-boxes"
}
