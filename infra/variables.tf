variable "account_id" {
  description = "The personal AWS account; the provider refuses any other. Set in terraform.tfvars, which is git-ignored."
  type        = string
}

variable "aws_profile" {
  description = "AWS CLI profile of the personal account."
  type        = string
  default     = "personal"
}

variable "region" {
  description = "Region of the registry and the state bucket."
  type        = string
  default     = "eu-north-1"
}

variable "github_oidc_subject_prefix" {
  description = "sub_claim_prefix from `gh api repos/burnfire123/daily-brief/actions/oidc/customization/sub` (immutable owner and repo IDs); its main branch may push images."
  type        = string
  default     = "repo:burnfire123@23705132/daily-brief@1502126265"
}

variable "images_kept" {
  description = "How many images the registry keeps; older ones expire. Versions share most layers, so each extra one costs little."
  type        = number
  default     = 5
}
