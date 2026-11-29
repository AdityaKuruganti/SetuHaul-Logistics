terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.60"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # State is LOCAL by default (terraform.tfstate in this folder, git-ignored; it holds generated secrets: keep it private).
  # Recommended for anything real: S3 state. Copy backend.tf.example to backend.tf and backend.hcl.example to
  # backend.hcl, create the bucket (docs/dev/deploy-runbook.md step 2), then: terraform init -backend-config=backend.hcl
}

provider "aws" {
  region = var.region
  default_tags {
    tags = local.tags
  }
}
