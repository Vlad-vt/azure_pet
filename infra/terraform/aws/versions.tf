terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.80"
    }
  }
  # Remote state (S3 + DynamoDB lock) is configured per workspace at `terraform init`:
  #   terraform init -backend-config=backend.hcl
  backend "s3" {}
}

provider "aws" {
  region = var.region
  default_tags {
    tags = {
      project      = var.name
      "managed-by" = "terraform"
      purpose      = "aws-prototype"
    }
  }
}
