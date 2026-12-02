# ADR-005: AWS prototype (ECS Fargate + RDS) vs Azure Container Apps

- **Status:** Accepted
- **Date:** 2026-12-02
- **Context tags:** cost, portability, cloud selection

## Context

The service should be portable beyond Azure. An AWS equivalent was designed as Terraform
(`infra/terraform/aws`): ECR, ECS Fargate behind an ALB, RDS PostgreSQL 16 with pgvector, Secrets
Manager, GitHub OIDC deploy role. It is validated in CI (`terraform validate`, `tflint` with the
AWS ruleset, `checkov`: 169 passed / 0 failed / 17 documented skips) but **not applied** — this
project has no AWS budget.

## Monthly cost at idle / demo traffic (list prices, eu-central-1 vs Azure, USD)

| Item | AWS (Terraform design) | Azure (deployed) |
|---|---|---|
| Compute | Fargate 0.5 vCPU / 1 GiB, 1 task, ~12 h/day with the night schedule ≈ $10 (24/7 ≈ $21) — no request-driven scale-to-zero | Container Apps Consumption, `minReplicas: 0` → ≈ $0 inside the free grant |
| Ingress | ALB ≈ $18 fixed + LCUs | built into Container Apps, $0 |
| Database | RDS `db.t4g.micro` 24/7 ≈ $13 + 20 GiB gp3 ≈ $2.6 (can be stopped ≤ 7 days, like Azure) | Flexible Server B1ms, stopped between demos; storage ≈ $3.7 |
| Registry | ECR ≈ $0.10/GB | ghcr.io $0 |
| Egress / NAT | no NAT gateway by design (tasks use public IPs) | $0 |
| **Total** | **≈ $45–55 / month** | **≈ $0–5 / month** |

## Decision

Keep production on **Azure Container Apps + PostgreSQL Flexible Server**; keep the AWS stack as a
validated, ready-to-apply design.

## Consequences

- ✅ The ≈ 10× cost difference at idle comes from two AWS fixed costs: the ALB and the absence of
  request-driven scale-to-zero on ECS.
- ✅ The application needed only one change to run on ECS: database settings can be supplied as
  discrete parts (`SKUMATCH_DB_HOST/USER/PASSWORD`), because ECS injects JSON-secret keys
  individually. The password is URL-encoded by the app (also used by the Helm chart).
- 🔁 Revisit when steady traffic keeps at least one replica busy all day: then the fixed ALB cost
  matters less, and RDS/ECS reservations or Savings Plans change the picture.
