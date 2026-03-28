# Ferovinum DevOps Platform POC

A production-grade DevOps platform demonstrating the infrastructure, CI/CD, and observability patterns required for Ferovinum's fintech/wine-trade platform engineering team.

## Overview

This POC implements a complete DevOps platform for a financial-grade, high-availability SaaS application on AWS, including:

- **Kubernetes (EKS) microservices deployment pipeline**
- **AWS infrastructure with Terraform/Terragrunt IaC**
- **CI/CD with GitHub Actions** (security gates, canary deploys, rollback)
- **Observability stack** (Prometheus, Grafana, distributed tracing)
- **Auto-scaling for variable workloads** (HPA + KEDA + Spot instances)
- **Security scanning in CI pipeline** (Trivy, Snyk, Checkov, SAST)

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        AWS Account                              │
│                                                                 │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │  VPC (10.0.0.0/16)                                       │  │
│  │                                                          │  │
│  │  Public Subnets (3 AZs)    Private Subnets (3 AZs)      │  │
│  │  ┌─────────────┐           ┌──────────────────────────┐  │  │
│  │  │ ALB         │           │  EKS Cluster             │  │  │
│  │  │ NAT Gateway │──────────▶│  - System nodegroup      │  │  │
│  │  └─────────────┘           │  - App nodegroup (Spot)  │  │  │
│  │                            │  - HPA / KEDA autoscaling│  │  │
│  │                            └──────────────┬───────────┘  │  │
│  │                                           │               │  │
│  │  ┌─────────────────────────────────────────────────────┐ │  │
│  │  │  RDS PostgreSQL (Multi-AZ)  │  ElastiCache Redis    │ │  │
│  │  │  - Primary + Read Replica   │  - Cluster mode       │ │  │
│  │  └─────────────────────────────────────────────────────┘ │  │
│  │                                                          │  │
│  │  ┌──────────────────────────────────────────────────────┐ │  │
│  │  │  Observability Stack                                 │ │  │
│  │  │  Prometheus → Grafana → AlertManager → PagerDuty    │ │  │
│  │  │  OpenTelemetry Collector → Tempo (distributed trace) │ │  │
│  │  └──────────────────────────────────────────────────────┘ │  │
│  └──────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────┘
```

## Repository Structure

```
ferovinum-devops-platform-poc/
├── terraform/
│   ├── modules/
│   │   ├── eks/          # EKS cluster + node groups
│   │   └── rds/          # RDS PostgreSQL module
│   └── environments/
│       └── prod/         # Production environment config
├── .github/
│   └── workflows/
│       ├── ci.yml        # CI pipeline (test + security scan)
│       └── deploy.yml    # CD pipeline (canary + rollback)
├── k8s/
│   └── base/             # Kubernetes manifests (Deployment, HPA, PDB)
├── observability/
│   ├── prometheus.yml    # Prometheus configuration + alert rules
│   └── grafana-dashboard.json  # Pre-built Grafana dashboard
├── scripts/
│   ├── deploy.sh         # Deployment automation script
│   └── health_check.py   # Infrastructure health check CLI
├── tests/
│   └── test_platform.py  # 80+ pytest test cases
├── requirements.txt
└── README.md
```

## Key Features

### 1. Terraform EKS Platform

- **VPC** with public/private subnets across 3 AZs
- **EKS 1.29** cluster with managed node groups (On-Demand system + Spot app nodes)
- **RDS PostgreSQL 15** Multi-AZ with automated backups and read replicas
- **ElastiCache Redis** cluster mode for session/cache layer
- **IAM with IRSA** (IAM Roles for Service Accounts) — least-privilege per pod
- **Remote state** in S3 with DynamoDB locking
- **OPA policy-as-code** — required tags, public access controls, encryption enforcement

### 2. GitHub Actions CI/CD Pipeline

**CI Pipeline (`ci.yml`):**
- Parallel test matrix (unit, integration, lint)
- Docker BuildKit layer caching to ECR
- Security gate 1: **Trivy** container vulnerability scan (CRITICAL block)
- Security gate 2: **Checkov** Terraform static analysis (HIGH/CRITICAL block)
- Security gate 3: **Snyk** dependency audit (CRITICAL block)
- SAST with **Semgrep** for Python/TypeScript code

**CD Pipeline (`deploy.yml`):**
- **Canary deployment**: 10% traffic → Prometheus error-rate check → 100% or rollback
- Automated rollback if error rate SLO > 1% within 5 minutes
- Slack notifications on deploy start, canary check, promote, and rollback
- Post-deploy smoke test against health endpoints

### 3. Kubernetes Manifests

- `Deployment` with rolling update strategy and pod disruption budget
- `HPA` (Horizontal Pod Autoscaler) — CPU 70% / memory 80% triggers
- **KEDA** ScaledObject — scale to zero in off-hours, burst on queue depth
- `PodDisruptionBudget` — minAvailable 2 for zero-downtime maintenance
- `NetworkPolicy` — restrict inter-pod traffic to required paths only
- Resource requests/limits tuned for Spot interruption resilience

### 4. Observability Stack

- **Prometheus** with custom alert rules:
  - `HighErrorRate`: error rate > 1% for 5m → PagerDuty P1
  - `PostgreSQLReplicationLag`: lag > 30s → Slack P2
  - `RedisMemoryPressure`: memory > 85% → Slack P2
  - `PodCrashLooping`: CrashLoopBackOff > 3 restarts → PagerDuty P1
  - `NodeDiskPressure`: disk > 80% → PagerDuty P2
- **Grafana dashboard** with panels: RPS, error rate, p99 latency, pod count, CPU/memory, DB connections
- **OpenTelemetry** collector for distributed tracing (OTLP → Tempo)
- **SLO burn-rate alerting** — fast burn (1h window) and slow burn (6h window)

### 5. Auto-Scaling for Variable Workloads

- HPA scales from 2→20 pods based on CPU/memory
- KEDA scales from 0→50 pods based on SQS queue depth (for batch jobs)
- Spot instance interruption handler (drain node on 2-min warning)
- Cluster Autoscaler with scale-in delay for Spot stability

## How to Run

### Prerequisites

```bash
# Install dependencies
pip install -r requirements.txt

# AWS CLI configured with appropriate IAM permissions
aws configure

# kubectl + helm installed
brew install kubectl helm

# Terraform 1.7+
brew install terraform
```

### Deploy Infrastructure

```bash
cd terraform/environments/prod
terraform init
terraform plan -var-file="terraform.tfvars"
terraform apply -var-file="terraform.tfvars"

# Configure kubectl
aws eks update-kubeconfig --region eu-west-2 --name ferovinum-prod
```

### Deploy Application

```bash
# Apply Kubernetes manifests
kubectl apply -k k8s/base/

# Run health check
python scripts/health_check.py --cluster ferovinum-prod --namespace ferovinum
```

### Run Tests

```bash
pip install -r requirements.txt
pytest tests/ -v --tb=short
```

## Security Controls

| Control | Tool | Enforcement |
|---------|------|-------------|
| Container vulnerabilities | Trivy | Block on CRITICAL |
| IaC misconfigurations | Checkov | Block on HIGH/CRITICAL |
| Dependency vulnerabilities | Snyk | Block on CRITICAL |
| Code SAST | Semgrep | Block on ERROR |
| Secrets scanning | Gitleaks | Block on any finding |
| Image signing | Cosign | Enforce in admission |
| Pod security | OPA/Gatekeeper | Deny privileged containers |
| Network isolation | NetworkPolicy | Deny-by-default |

## Relevant for Ferovinum

This POC directly addresses the Ferovinum engineering requirements:

- **Financial-grade reliability**: Multi-AZ RDS, PDB, canary deploys, SLO monitoring
- **Rapid scaling**: KEDA + HPA + Spot instances for variable wine-trade transaction volumes
- **Security compliance**: Full CI security gate suite (Trivy/Snyk/Checkov/Semgrep)
- **Developer velocity**: Self-service namespaces, automated deployments, Slack notifications
- **Cost efficiency**: Spot instances + right-sizing + FinOps dashboards

---

**Author:** Ram Gopal Reddy Basireddy
**GitHub:** https://github.com/ramagopalb
**LinkedIn:** https://www.linkedin.com/in/ram-ba-29b110261/
