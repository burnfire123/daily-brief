terraform {
  required_version = ">= 1.10"

  # The bucket is created by state.tf. Account IDs stay out of this public repository:
  # terraform.tfvars (git-ignored) pins the account. Run with the personal profile exported:
  # eval "$(aws configure export-credentials --profile personal --format env)"
  backend "s3" {
    bucket       = "petrustefanescu-daily-brief-tfstate"
    key          = "daily-brief/terraform.tfstate"
    region       = "eu-north-1"
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region              = var.region
  profile             = var.aws_profile
  allowed_account_ids = [var.account_id]

  default_tags {
    tags = {
      Project = "daily-brief"
    }
  }
}
