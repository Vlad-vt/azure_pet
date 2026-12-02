output "alb_url" {
  value = "http://${aws_lb.this.dns_name}"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.api.repository_url
}

output "ecs_cluster" {
  value = aws_ecs_cluster.this.name
}

output "ecs_service" {
  value = aws_ecs_service.api.name
}

output "migrate_task_definition" {
  value = aws_ecs_task_definition.migrate.family
}

output "rds_endpoint" {
  value = aws_db_instance.this.address
}

output "db_secret_arn" {
  value     = local.db_secret
  sensitive = true
}

output "github_deploy_role_arn" {
  value = aws_iam_role.github_deploy.arn
}

output "app_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "app_security_group_id" {
  value = aws_security_group.app.id
}
