variable "name" {
  description = "Name prefix for all resources."
  type        = string
  default     = "skumatch"
}

variable "region" {
  description = "AWS region (eu-central-1 = Frankfurt, EU data residency)."
  type        = string
  default     = "eu-central-1"
}

variable "availability_zones" {
  description = "Two AZs for the public (ALB, tasks) and private (RDS) subnets."
  type        = list(string)
  default     = ["eu-central-1a", "eu-central-1b"]
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "image_tag" {
  description = "Image tag in the ECR repository (git sha)."
  type        = string
  default     = "latest"
}

variable "task_cpu" {
  description = "Fargate CPU units (512 = 0.5 vCPU, same as the ACA deployment)."
  type        = number
  default     = 512
}

variable "task_memory" {
  description = "Fargate memory in MiB."
  type        = number
  default     = 1024
}

variable "desired_count" {
  description = "Tasks behind the ALB. ECS has no request-driven scale-to-zero (see ADR-004)."
  type        = number
  default     = 1
}

variable "max_count" {
  type    = number
  default = 2
}

variable "night_scale_to_zero" {
  description = "Scheduled scale to 0 tasks at night (the closest ECS gets to scale-to-zero)."
  type        = bool
  default     = true
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "db_deletion_protection" {
  type    = bool
  default = false
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS on the ALB. Empty = HTTP only (prototype)."
  type        = string
  default     = ""
}

variable "github_repository" {
  description = "owner/repo allowed to assume the deploy role via GitHub OIDC."
  type        = string
  default     = "Vlad-vt/azure_pet"
}

variable "create_github_oidc_provider" {
  description = "Set false if the account already has the token.actions.githubusercontent.com provider."
  type        = bool
  default     = true
}

variable "monthly_budget_usd" {
  type    = number
  default = 30
}

variable "budget_alert_email" {
  description = "E-mail for AWS Budgets alerts (empty = no budget)."
  type        = string
  default     = ""
}
