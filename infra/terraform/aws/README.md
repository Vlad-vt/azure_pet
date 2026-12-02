# AWS prototype — ECS Fargate + RDS PostgreSQL (pgvector) + ECR

Terraform for the same container image on AWS (`eu-central-1`, Frankfurt). It is **designed and
statically validated, not deployed** — see [ADR-005](../../../docs/adr/005-aws-prototype-tco.md)
for the cost comparison that kept production on Azure Container Apps.

| Component | Resource |
|---|---|
| Registry | ECR (immutable tags, scan on push, KMS, keep last 10) |
| Compute | ECS Fargate 0.5 vCPU / 1 GiB, read-only root FS, `/healthz` container health check |
| Ingress | ALB → target group health check `/readyz`; HTTP→HTTPS redirect when `certificate_arn` is set |
| Rollouts | rolling update, min 100 % healthy / max 200 %, deployment circuit breaker with rollback |
| Scaling | target tracking on ALB requests per target (1→2), scheduled scale to 0 at night |
| Database | RDS PostgreSQL 16, `db.t4g.micro`, gp3 20 GiB, encrypted, private subnets, `rds.force_ssl` |
| Secrets | RDS-managed master password in Secrets Manager → ECS `secrets` (`SKUMATCH_DB_USER/PASSWORD`) |
| Migration gate | separate `<name>-migrate` task definition (`alembic upgrade head`) |
| CI/CD auth | GitHub OIDC provider + least-privilege deploy role (ECR push, ECS deploy, PassRole) |
| Observability | CloudWatch logs 30 days (KMS), Container Insights, VPC flow logs (REJECT) |
| Cost guard | optional AWS Budget with alerts at $5 / $15 / $30 |

## Validate (CI runs the same)

```bash
cd infra/terraform/aws
terraform fmt -check -recursive
terraform init -backend=false && terraform validate
tflint --init && tflint
checkov -d . --framework terraform --compact
```

## Deploy (requires an AWS account; not done for this project)

```bash
cat > backend.hcl <<'HCL'
bucket         = "<state-bucket>"
key            = "skumatch/aws.tfstate"
region         = "eu-central-1"
dynamodb_table = "<lock-table>"
encrypt        = true
HCL
terraform init -backend-config=backend.hcl
terraform apply -var image_tag=<git-sha> -var budget_alert_email=<you@example.com>
```

Release with the migration gate (what a `deploy-aws` workflow would run via the OIDC role):

```bash
aws ecs run-task --cluster skumatch --launch-type FARGATE \
  --task-definition skumatch-migrate \
  --network-configuration "awsvpcConfiguration={subnets=[<app_subnet_ids>],securityGroups=[<app_security_group_id>],assignPublicIp=ENABLED}"
aws ecs wait tasks-stopped --cluster skumatch --tasks <task-arn>   # then check exitCode == 0
aws ecs update-service --cluster skumatch --service skumatch-api --force-new-deployment
aws ecs wait services-stable --cluster skumatch --services skumatch-api
curl -fsS "$(terraform output -raw alb_url)/readyz"
```
