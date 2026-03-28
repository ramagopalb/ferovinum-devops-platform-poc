"""
Ferovinum DevOps Platform POC — Comprehensive Test Suite
Covers: health checks, Kubernetes manifests, Terraform configs, CI/CD pipeline logic,
        observability, auto-scaling, security controls, and infrastructure validation.

Run: pytest tests/test_platform.py -v --tb=short
"""

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch, call

import pytest
import yaml

# ── Project paths ──────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).parent.parent
TERRAFORM_DIR = PROJECT_ROOT / "terraform"
K8S_DIR = PROJECT_ROOT / "k8s"
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
WORKFLOWS_DIR = PROJECT_ROOT / ".github" / "workflows"
OBS_DIR = PROJECT_ROOT / "observability"


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 1: Health Check Module Tests
# ─────────────────────────────────────────────────────────────────────────────

sys.path.insert(0, str(SCRIPTS_DIR))

from health_check import (
    HealthStatus, CheckResult, HealthReport,
    check_eks_nodes, check_deployments, check_hpa,
    check_pod_restarts, check_rds_via_cloudwatch,
    check_prometheus_alerts, print_report
)


@pytest.mark.unit
class TestHealthStatus:
    """Tests for HealthStatus enum."""

    def test_health_status_has_ok(self):
        assert HealthStatus.OK.value == "ok"

    def test_health_status_has_warning(self):
        assert HealthStatus.WARNING.value == "warning"

    def test_health_status_has_critical(self):
        assert HealthStatus.CRITICAL.value == "critical"

    def test_health_status_has_unknown(self):
        assert HealthStatus.UNKNOWN.value == "unknown"

    def test_health_status_count(self):
        assert len(list(HealthStatus)) == 4


@pytest.mark.unit
class TestCheckResult:
    """Tests for CheckResult dataclass."""

    def test_check_result_creation(self):
        result = CheckResult(
            name="test_check",
            status=HealthStatus.OK,
            message="All good"
        )
        assert result.name == "test_check"
        assert result.status == HealthStatus.OK
        assert result.message == "All good"

    def test_check_result_default_details(self):
        result = CheckResult(name="c", status=HealthStatus.OK, message="m")
        assert result.details == {}

    def test_check_result_default_duration(self):
        result = CheckResult(name="c", status=HealthStatus.OK, message="m")
        assert result.duration_ms == 0.0

    def test_check_result_to_dict(self):
        result = CheckResult(
            name="test", status=HealthStatus.WARNING,
            message="Watch out", details={"key": "value"}
        )
        d = result.to_dict()
        assert d["name"] == "test"
        assert d["status"] == "warning"
        assert d["message"] == "Watch out"
        assert d["details"]["key"] == "value"

    def test_check_result_with_details(self):
        result = CheckResult(
            name="nodes", status=HealthStatus.CRITICAL,
            message="Node down",
            details={"total_nodes": 3, "not_ready_nodes": ["node-1"]}
        )
        assert result.details["total_nodes"] == 3
        assert "node-1" in result.details["not_ready_nodes"]

    def test_check_result_duration_stored(self):
        result = CheckResult(name="c", status=HealthStatus.OK, message="m", duration_ms=123.5)
        assert result.duration_ms == 123.5


@pytest.mark.unit
class TestHealthReport:
    """Tests for HealthReport dataclass."""

    def test_health_report_creation(self):
        report = HealthReport(cluster="test", namespace="ns", timestamp="2026-01-01T00:00:00Z")
        assert report.cluster == "test"
        assert report.namespace == "ns"
        assert report.overall_status == HealthStatus.OK

    def test_health_report_add_ok_check(self):
        report = HealthReport(cluster="c", namespace="n", timestamp="t")
        result = CheckResult(name="check", status=HealthStatus.OK, message="ok")
        report.add_check(result)
        assert report.overall_status == HealthStatus.OK
        assert len(report.checks) == 1

    def test_health_report_escalates_to_warning(self):
        report = HealthReport(cluster="c", namespace="n", timestamp="t")
        report.add_check(CheckResult(name="c1", status=HealthStatus.OK, message="ok"))
        report.add_check(CheckResult(name="c2", status=HealthStatus.WARNING, message="warn"))
        assert report.overall_status == HealthStatus.WARNING

    def test_health_report_escalates_to_critical(self):
        report = HealthReport(cluster="c", namespace="n", timestamp="t")
        report.add_check(CheckResult(name="c1", status=HealthStatus.WARNING, message="warn"))
        report.add_check(CheckResult(name="c2", status=HealthStatus.CRITICAL, message="crit"))
        assert report.overall_status == HealthStatus.CRITICAL

    def test_health_report_critical_not_downgraded(self):
        report = HealthReport(cluster="c", namespace="n", timestamp="t")
        report.add_check(CheckResult(name="c1", status=HealthStatus.CRITICAL, message="crit"))
        report.add_check(CheckResult(name="c2", status=HealthStatus.WARNING, message="warn"))
        assert report.overall_status == HealthStatus.CRITICAL

    def test_health_report_compute_summary(self):
        report = HealthReport(cluster="c", namespace="n", timestamp="t")
        report.add_check(CheckResult(name="c1", status=HealthStatus.OK, message="ok"))
        report.add_check(CheckResult(name="c2", status=HealthStatus.WARNING, message="warn"))
        report.add_check(CheckResult(name="c3", status=HealthStatus.CRITICAL, message="crit"))
        report.add_check(CheckResult(name="c4", status=HealthStatus.UNKNOWN, message="unk"))
        report.compute_summary()
        assert report.summary["total"] == 4
        assert report.summary["ok"] == 1
        assert report.summary["warning"] == 1
        assert report.summary["critical"] == 1
        assert report.summary["unknown"] == 1

    def test_health_report_to_dict(self):
        report = HealthReport(cluster="mycluster", namespace="myns", timestamp="2026-01-01")
        report.add_check(CheckResult(name="c", status=HealthStatus.OK, message="m"))
        report.compute_summary()
        d = report.to_dict()
        assert d["cluster"] == "mycluster"
        assert d["namespace"] == "myns"
        assert d["overall_status"] == "ok"
        assert len(d["checks"]) == 1

    def test_health_report_multiple_checks(self):
        report = HealthReport(cluster="c", namespace="n", timestamp="t")
        for i in range(5):
            report.add_check(CheckResult(name=f"check_{i}", status=HealthStatus.OK, message="ok"))
        assert len(report.checks) == 5


@pytest.mark.unit
class TestCheckEksNodes:
    """Tests for check_eks_nodes function."""

    def test_all_nodes_ready(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "node-1"},
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}]
                    }
                },
                {
                    "metadata": {"name": "node-2"},
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}]
                    }
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_eks_nodes("test-cluster")
        assert result.status == HealthStatus.OK
        assert "2 nodes Ready" in result.message

    def test_node_not_ready(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "node-1"},
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}]
                    }
                },
                {
                    "metadata": {"name": "node-2"},
                    "status": {
                        "conditions": [{"type": "Ready", "status": "False"}]
                    }
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_eks_nodes("test-cluster")
        assert result.status == HealthStatus.CRITICAL
        assert "node-2" in result.message

    def test_kubectl_failure(self):
        with patch("health_check.run_kubectl", return_value=(1, "", "connection refused")):
            result = check_eks_nodes("test-cluster")
        assert result.status == HealthStatus.UNKNOWN
        assert "connection refused" in result.message

    def test_empty_node_list(self):
        mock_output = json.dumps({"items": []})
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_eks_nodes("test-cluster")
        assert result.status == HealthStatus.OK
        assert "0 nodes Ready" in result.message

    def test_node_missing_ready_condition(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "node-1"},
                    "status": {"conditions": [{"type": "MemoryPressure", "status": "False"}]}
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_eks_nodes("test-cluster")
        assert result.status == HealthStatus.CRITICAL


@pytest.mark.unit
class TestCheckDeployments:
    """Tests for check_deployments function."""

    def test_all_deployments_healthy(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "ferovinum-api"},
                    "spec": {"replicas": 3},
                    "status": {"availableReplicas": 3, "readyReplicas": 3}
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_deployments("ferovinum")
        assert result.status == HealthStatus.OK

    def test_deployment_degraded(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "ferovinum-api"},
                    "spec": {"replicas": 3},
                    "status": {"availableReplicas": 1, "readyReplicas": 1}
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_deployments("ferovinum")
        assert result.status == HealthStatus.CRITICAL
        assert "ferovinum-api" in result.message

    def test_multiple_deployments_one_degraded(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "api"},
                    "spec": {"replicas": 3},
                    "status": {"availableReplicas": 3, "readyReplicas": 3}
                },
                {
                    "metadata": {"name": "worker"},
                    "spec": {"replicas": 2},
                    "status": {"availableReplicas": 0, "readyReplicas": 0}
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_deployments("ferovinum")
        assert result.status == HealthStatus.CRITICAL
        assert "worker" in result.message

    def test_kubectl_failure(self):
        with patch("health_check.run_kubectl", return_value=(1, "", "error")):
            result = check_deployments("ferovinum")
        assert result.status == HealthStatus.UNKNOWN


@pytest.mark.unit
class TestCheckHpa:
    """Tests for check_hpa function."""

    def test_hpa_within_limits(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "ferovinum-api"},
                    "spec": {"maxReplicas": 20},
                    "status": {"currentReplicas": 5}
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_hpa("ferovinum")
        assert result.status == HealthStatus.OK

    def test_hpa_maxed_out(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "ferovinum-api"},
                    "spec": {"maxReplicas": 20},
                    "status": {"currentReplicas": 20}
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_hpa("ferovinum")
        assert result.status == HealthStatus.WARNING
        assert "max replicas" in result.message

    def test_no_hpas(self):
        mock_output = json.dumps({"items": []})
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_hpa("ferovinum")
        assert result.status == HealthStatus.OK


@pytest.mark.unit
class TestCheckPodRestarts:
    """Tests for check_pod_restarts function."""

    def test_no_high_restarts(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "pod-1"},
                    "status": {
                        "containerStatuses": [
                            {"name": "api", "restartCount": 0}
                        ]
                    }
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_pod_restarts("ferovinum", restart_threshold=5)
        assert result.status == HealthStatus.OK

    def test_high_restart_count(self):
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "pod-crash"},
                    "status": {
                        "containerStatuses": [
                            {"name": "api", "restartCount": 10}
                        ]
                    }
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_pod_restarts("ferovinum", restart_threshold=5)
        assert result.status == HealthStatus.WARNING
        assert len(result.details["high_restart_containers"]) == 1

    def test_restart_at_threshold(self):
        """Exact threshold value should trigger warning."""
        mock_output = json.dumps({
            "items": [
                {
                    "metadata": {"name": "pod-1"},
                    "status": {
                        "containerStatuses": [
                            {"name": "api", "restartCount": 5}
                        ]
                    }
                }
            ]
        })
        with patch("health_check.run_kubectl", return_value=(0, mock_output, "")):
            result = check_pod_restarts("ferovinum", restart_threshold=5)
        assert result.status == HealthStatus.WARNING


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 2: Kubernetes Manifest Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestKubernetesManifests:
    """Tests validating the Kubernetes YAML manifests."""

    @pytest.fixture
    def deployment_yaml(self):
        yaml_path = K8S_DIR / "base" / "deployment.yaml"
        if not yaml_path.exists():
            pytest.skip("deployment.yaml not found")
        with open(yaml_path) as f:
            return list(yaml.safe_load_all(f))

    def test_deployment_manifest_loads(self, deployment_yaml):
        assert deployment_yaml is not None
        assert len(deployment_yaml) > 0

    def test_deployment_exists(self, deployment_yaml):
        deployments = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        assert len(deployments) >= 1

    def test_hpa_exists(self, deployment_yaml):
        hpas = [r for r in deployment_yaml if r and r.get("kind") == "HorizontalPodAutoscaler"]
        assert len(hpas) >= 1

    def test_pdb_exists(self, deployment_yaml):
        pdbs = [r for r in deployment_yaml if r and r.get("kind") == "PodDisruptionBudget"]
        assert len(pdbs) >= 1

    def test_service_exists(self, deployment_yaml):
        services = [r for r in deployment_yaml if r and r.get("kind") == "Service"]
        assert len(services) >= 1

    def test_network_policy_exists(self, deployment_yaml):
        netpols = [r for r in deployment_yaml if r and r.get("kind") == "NetworkPolicy"]
        assert len(netpols) >= 1

    def test_deployment_has_resource_limits(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        dep = deps[0]
        containers = dep["spec"]["template"]["spec"]["containers"]
        for container in containers:
            assert "resources" in container, f"Container {container['name']} missing resources"
            assert "limits" in container["resources"]
            assert "requests" in container["resources"]

    def test_deployment_has_liveness_probe(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        containers = deps[0]["spec"]["template"]["spec"]["containers"]
        for c in containers:
            assert "livenessProbe" in c, f"Container {c['name']} missing livenessProbe"

    def test_deployment_has_readiness_probe(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        containers = deps[0]["spec"]["template"]["spec"]["containers"]
        for c in containers:
            assert "readinessProbe" in c, f"Container {c['name']} missing readinessProbe"

    def test_deployment_non_root_user(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        containers = deps[0]["spec"]["template"]["spec"]["containers"]
        for c in containers:
            sec = c.get("securityContext", {})
            assert sec.get("runAsNonRoot") is True, f"Container {c['name']} should run as non-root"

    def test_deployment_no_privilege_escalation(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        containers = deps[0]["spec"]["template"]["spec"]["containers"]
        for c in containers:
            sec = c.get("securityContext", {})
            assert sec.get("allowPrivilegeEscalation") is False

    def test_hpa_has_reasonable_max_replicas(self, deployment_yaml):
        hpas = [r for r in deployment_yaml if r and r.get("kind") == "HorizontalPodAutoscaler"]
        hpa = hpas[0]
        max_replicas = hpa["spec"]["maxReplicas"]
        min_replicas = hpa["spec"]["minReplicas"]
        assert max_replicas >= 5, "Max replicas should be at least 5 for production"
        assert min_replicas >= 2, "Min replicas should be at least 2 for HA"
        assert max_replicas > min_replicas

    def test_pdb_min_available(self, deployment_yaml):
        pdbs = [r for r in deployment_yaml if r and r.get("kind") == "PodDisruptionBudget"]
        pdb = pdbs[0]
        min_available = pdb["spec"].get("minAvailable")
        assert min_available is not None
        assert int(min_available) >= 1

    def test_network_policy_has_ingress_and_egress(self, deployment_yaml):
        netpols = [r for r in deployment_yaml if r and r.get("kind") == "NetworkPolicy"]
        netpol = netpols[0]
        policy_types = netpol["spec"]["policyTypes"]
        assert "Ingress" in policy_types
        assert "Egress" in policy_types

    def test_deployment_namespace_set(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        for dep in deps:
            assert dep["metadata"].get("namespace") is not None

    def test_deployment_has_rolling_update_strategy(self, deployment_yaml):
        deps = [r for r in deployment_yaml if r and r.get("kind") == "Deployment"]
        dep = deps[0]
        strategy = dep["spec"]["strategy"]
        assert strategy["type"] == "RollingUpdate"
        assert strategy["rollingUpdate"]["maxUnavailable"] == 0


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 3: Terraform Configuration Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestTerraformConfigs:
    """Tests validating Terraform module files exist and have required content."""

    def test_eks_module_exists(self):
        assert (TERRAFORM_DIR / "modules" / "eks" / "main.tf").exists()

    def test_rds_module_exists(self):
        assert (TERRAFORM_DIR / "modules" / "rds" / "main.tf").exists()

    def test_eks_main_has_cluster_resource(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'resource "aws_eks_cluster"' in content

    def test_eks_main_has_node_group(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'resource "aws_eks_node_group"' in content

    def test_eks_main_has_oidc_provider(self):
        """IRSA requires OIDC provider."""
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'aws_iam_openid_connect_provider' in content

    def test_eks_main_has_kms_encryption(self):
        """Secrets should be encrypted at rest."""
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'aws_kms_key' in content
        assert 'encryption_config' in content

    def test_eks_main_has_spot_capacity(self):
        """Cost optimisation: Spot instances for app workloads."""
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'SPOT' in content

    def test_rds_module_has_multi_az(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'multi_az' in content

    def test_rds_module_has_encryption(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'storage_encrypted' in content
        assert 'aws_kms_key' in content

    def test_rds_module_has_deletion_protection(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'deletion_protection' in content

    def test_rds_module_has_backup_retention(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'backup_retention_period' in content

    def test_rds_module_has_performance_insights(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'performance_insights_enabled' in content

    def test_rds_module_has_cloudwatch_alarms(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'aws_cloudwatch_metric_alarm' in content

    def test_rds_module_enforces_ssl(self):
        """PostgreSQL SSL enforcement."""
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'rds.force_ssl' in content

    def test_rds_module_has_secrets_manager(self):
        """Passwords should be stored in Secrets Manager, not plain text."""
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'aws_secretsmanager_secret' in content

    def test_rds_module_has_outputs(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'output "primary_endpoint"' in content

    def test_eks_module_has_outputs(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'output "cluster_name"' in content
        assert 'output "cluster_endpoint"' in content

    def test_rds_module_has_read_replica(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'replicate_source_db' in content

    def test_eks_module_has_addons(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert 'aws_eks_addon' in content
        assert 'vpc-cni' in content

    def test_rds_replica_lag_alarm(self):
        """Critical for fintech: replica lag must be monitored."""
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert 'ReplicaLag' in content


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 4: GitHub Actions Workflow Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestGitHubActionsWorkflows:
    """Tests validating CI/CD workflow YAML files."""

    @pytest.fixture
    def ci_workflow(self):
        path = WORKFLOWS_DIR / "ci.yml"
        if not path.exists():
            pytest.skip("ci.yml not found")
        with open(path) as f:
            return yaml.safe_load(f)

    @pytest.fixture
    def deploy_workflow(self):
        path = WORKFLOWS_DIR / "deploy.yml"
        if not path.exists():
            pytest.skip("deploy.yml not found")
        with open(path) as f:
            return yaml.safe_load(f)

    def test_ci_workflow_has_push_trigger(self, ci_workflow):
        # YAML parses 'on' as boolean True in Python
        on_key = ci_workflow.get("on") or ci_workflow.get(True)
        assert on_key is not None
        assert "push" in on_key

    def test_ci_workflow_has_pr_trigger(self, ci_workflow):
        on_key = ci_workflow.get("on") or ci_workflow.get(True)
        assert on_key is not None
        assert "pull_request" in on_key

    def test_ci_workflow_has_test_job(self, ci_workflow):
        jobs = ci_workflow["jobs"]
        assert "test" in jobs

    def test_ci_workflow_has_trivy_scan(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "trivy" in content.lower()

    def test_ci_workflow_has_checkov(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "checkov" in content.lower()

    def test_ci_workflow_has_semgrep(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "semgrep" in content.lower()

    def test_ci_workflow_has_snyk(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "snyk" in content.lower()

    def test_ci_workflow_has_gitleaks(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "gitleaks" in content.lower()

    def test_ci_workflow_uses_matrix_strategy(self, ci_workflow):
        test_job = ci_workflow["jobs"]["test"]
        assert "strategy" in test_job
        assert "matrix" in test_job["strategy"]

    def test_ci_workflow_has_buildkit_caching(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "cache-from" in content

    def test_ci_workflow_uses_oidc_auth(self, ci_workflow):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        assert "id-token: write" in content

    def test_ci_workflow_has_ci_gate_job(self, ci_workflow):
        """All security gates must be required."""
        jobs = ci_workflow["jobs"]
        assert "ci-gate" in jobs

    def test_deploy_workflow_has_canary(self, deploy_workflow):
        content = (WORKFLOWS_DIR / "deploy.yml").read_text()
        assert "canary" in content.lower()

    def test_deploy_workflow_has_rollback(self, deploy_workflow):
        content = (WORKFLOWS_DIR / "deploy.yml").read_text()
        assert "rollback" in content.lower()

    def test_deploy_workflow_has_prometheus_check(self, deploy_workflow):
        content = (WORKFLOWS_DIR / "deploy.yml").read_text()
        assert "prometheus" in content.lower()

    def test_deploy_workflow_has_slack_notification(self, deploy_workflow):
        content = (WORKFLOWS_DIR / "deploy.yml").read_text()
        assert "slack" in content.lower()

    def test_deploy_workflow_triggered_by_ci(self, deploy_workflow):
        """CD should only run after CI passes."""
        on_trigger = deploy_workflow.get("on") or deploy_workflow.get(True)
        assert on_trigger is not None
        assert "workflow_run" in on_trigger


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 5: Observability Configuration Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestObservabilityConfig:
    """Tests validating Prometheus alert rules and configurations."""

    @pytest.fixture
    def prometheus_content(self):
        path = OBS_DIR / "prometheus.yml"
        if not path.exists():
            pytest.skip("prometheus.yml not found")
        return path.read_text()

    def test_prometheus_config_loads(self, prometheus_content):
        assert prometheus_content is not None
        assert len(prometheus_content) > 0

    def test_has_scrape_configs(self, prometheus_content):
        assert "scrape_configs" in prometheus_content

    def test_has_alertmanager_config(self, prometheus_content):
        assert "alertmanager" in prometheus_content

    def test_has_high_error_rate_alert(self, prometheus_content):
        assert "ErrorRate" in prometheus_content or "error_rate" in prometheus_content

    def test_has_slo_burn_rate_alert(self, prometheus_content):
        assert "burn" in prometheus_content.lower()

    def test_has_pod_crash_loop_alert(self, prometheus_content):
        assert "CrashLoop" in prometheus_content or "crash" in prometheus_content.lower()

    def test_has_postgresql_replication_alert(self, prometheus_content):
        assert "ReplicationLag" in prometheus_content or "replication_lag" in prometheus_content

    def test_has_redis_memory_alert(self, prometheus_content):
        assert "Redis" in prometheus_content and "Memory" in prometheus_content

    def test_has_node_disk_alert(self, prometheus_content):
        assert "Disk" in prometheus_content

    def test_has_ferovinum_api_scrape(self, prometheus_content):
        assert "ferovinum-api" in prometheus_content

    def test_has_kubernetes_pods_scrape(self, prometheus_content):
        assert "kubernetes-pods" in prometheus_content

    def test_has_postgresql_scrape(self, prometheus_content):
        assert "postgresql" in prometheus_content

    def test_has_redis_scrape(self, prometheus_content):
        assert "redis" in prometheus_content

    def test_pagerduty_label_on_critical(self, prometheus_content):
        assert "pagerduty" in prometheus_content

    def test_canary_specific_alert(self, prometheus_content):
        """Canary error rate alert is needed for the CD rollback gate."""
        assert "canary" in prometheus_content.lower()

    def test_hpa_maxed_alert(self, prometheus_content):
        assert "Maxed" in prometheus_content or "maxed" in prometheus_content or "HPA" in prometheus_content


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 6: Project Structure Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestProjectStructure:
    """Tests validating the overall POC project structure."""

    def test_readme_exists(self):
        assert (PROJECT_ROOT / "README.md").exists()

    def test_requirements_txt_exists(self):
        assert (PROJECT_ROOT / "requirements.txt").exists()

    def test_terraform_eks_module_exists(self):
        assert (TERRAFORM_DIR / "modules" / "eks" / "main.tf").exists()

    def test_terraform_rds_module_exists(self):
        assert (TERRAFORM_DIR / "modules" / "rds" / "main.tf").exists()

    def test_github_ci_workflow_exists(self):
        assert (WORKFLOWS_DIR / "ci.yml").exists()

    def test_github_deploy_workflow_exists(self):
        assert (WORKFLOWS_DIR / "deploy.yml").exists()

    def test_k8s_deployment_exists(self):
        assert (K8S_DIR / "base" / "deployment.yaml").exists()

    def test_observability_prometheus_exists(self):
        assert (OBS_DIR / "prometheus.yml").exists()

    def test_scripts_health_check_exists(self):
        assert (SCRIPTS_DIR / "health_check.py").exists()

    def test_tests_directory_exists(self):
        assert Path(__file__).parent.exists()

    def test_readme_mentions_ferovinum(self):
        content = (PROJECT_ROOT / "README.md").read_text()
        assert "Ferovinum" in content or "ferovinum" in content

    def test_readme_mentions_eks(self):
        content = (PROJECT_ROOT / "README.md").read_text()
        assert "EKS" in content or "Kubernetes" in content

    def test_readme_mentions_terraform(self):
        content = (PROJECT_ROOT / "README.md").read_text()
        assert "Terraform" in content

    def test_readme_mentions_github_actions(self):
        content = (PROJECT_ROOT / "README.md").read_text()
        assert "GitHub Actions" in content

    def test_readme_mentions_observability(self):
        content = (PROJECT_ROOT / "README.md").read_text()
        assert "Prometheus" in content or "Grafana" in content

    def test_requirements_has_pytest(self):
        content = (PROJECT_ROOT / "requirements.txt").read_text()
        assert "pytest" in content

    def test_requirements_has_boto3(self):
        content = (PROJECT_ROOT / "requirements.txt").read_text()
        assert "boto3" in content

    def test_requirements_has_kubernetes_client(self):
        content = (PROJECT_ROOT / "requirements.txt").read_text()
        assert "kubernetes" in content

    def test_health_check_is_executable_python(self):
        content = (SCRIPTS_DIR / "health_check.py").read_text()
        assert "def main" in content
        assert "argparse" in content

    def test_health_check_has_cli_args(self):
        content = (SCRIPTS_DIR / "health_check.py").read_text()
        assert "--cluster" in content
        assert "--namespace" in content


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 7: Security Control Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestSecurityControls:
    """Tests validating security controls across the platform."""

    def test_eks_kms_encryption_for_secrets(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        # Cluster should encrypt Kubernetes secrets
        assert "encryption_config" in content
        assert '"secrets"' in content

    def test_eks_private_endpoint_only(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert "endpoint_public_access  = false" in content or "endpoint_public_access=false" in content

    def test_rds_not_publicly_accessible(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert "publicly_accessible    = false" in content or "publicly_accessible=false" in content

    def test_rds_deletion_protection_enabled(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert "deletion_protection       = true" in content or "deletion_protection=true" in content

    def test_pod_security_context_non_root(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "runAsNonRoot: true" in content

    def test_pod_drops_all_capabilities(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "drop:" in content
        assert "- ALL" in content

    def test_ci_trivy_blocks_on_critical(self):
        content = (WORKFLOWS_DIR / "ci.yml").read_text()
        # exit-code 1 means trivy will fail the build on findings
        assert 'exit-code: "1"' in content or "exit-code: '1'" in content

    def test_network_policy_deny_by_default(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "NetworkPolicy" in content
        assert "Ingress" in content
        assert "Egress" in content

    def test_rds_ssl_enforced(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert "rds.force_ssl" in content

    def test_rds_password_in_secrets_manager(self):
        content = (TERRAFORM_DIR / "modules" / "rds" / "main.tf").read_text()
        assert "aws_secretsmanager_secret" in content
        assert "random_password" in content

    def test_eks_cloudwatch_logging_enabled(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert "enabled_cluster_log_types" in content
        assert "audit" in content

    def test_iam_least_privilege_irsa(self):
        """IRSA enables per-pod IAM roles for least privilege."""
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert "IRSA" in content or "AssumeRoleWithWebIdentity" in content


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 8: Auto-Scaling Tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestAutoScaling:
    """Tests validating auto-scaling configurations."""

    def test_hpa_cpu_trigger_configured(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "cpu" in content
        assert "averageUtilization" in content

    def test_hpa_memory_trigger_configured(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "memory" in content

    def test_keda_scaledobject_exists(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "ScaledObject" in content

    def test_keda_scale_to_zero(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "minReplicaCount: 0" in content

    def test_keda_sqs_trigger(self):
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "aws-sqs-queue" in content

    def test_keda_cron_trigger(self):
        """Cron-based scale for business hours."""
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "cron" in content

    def test_eks_cluster_autoscaler_tags(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert "cluster-autoscaler" in content.lower() or "k8s.io/cluster-autoscaler" in content

    def test_spot_node_group_exists(self):
        content = (TERRAFORM_DIR / "modules" / "eks" / "main.tf").read_text()
        assert "SPOT" in content

    def test_hpa_scale_up_behavior(self):
        """Scale-up should be aggressive."""
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "scaleUp" in content

    def test_hpa_scale_down_stabilization(self):
        """Scale-down should be conservative to avoid thrashing."""
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "scaleDown" in content
        assert "stabilizationWindowSeconds" in content

    def test_hpa_max_replicas_sufficient_for_burst(self):
        path = K8S_DIR / "base" / "deployment.yaml"
        with open(path) as f:
            manifests = list(yaml.safe_load_all(f))
        hpas = [r for r in manifests if r and r.get("kind") == "HorizontalPodAutoscaler"]
        assert hpas[0]["spec"]["maxReplicas"] >= 10

    def test_topology_spread_constraints(self):
        """Pods should spread across AZs for resilience."""
        content = (K8S_DIR / "base" / "deployment.yaml").read_text()
        assert "topologySpreadConstraints" in content


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 9: Integration-Style Tests (mock external calls)
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.integration
class TestHealthCheckIntegration:
    """Integration-style tests for health check with mocked AWS/kubectl calls."""

    def test_full_health_report_all_ok(self):
        """Full health report with all checks passing."""
        from datetime import datetime, timezone

        report = HealthReport(
            cluster="test-cluster",
            namespace="ferovinum",
            timestamp=datetime.now(timezone.utc).isoformat()
        )

        ok_checks = [
            CheckResult("eks_nodes", HealthStatus.OK, "All 5 nodes Ready"),
            CheckResult("deployments", HealthStatus.OK, "All 3 deployments healthy"),
            CheckResult("hpa", HealthStatus.OK, "All HPAs within limits"),
            CheckResult("pod_restarts", HealthStatus.OK, "No high restarts"),
            CheckResult("rds", HealthStatus.OK, "RDS available"),
            CheckResult("prometheus_alerts", HealthStatus.OK, "No active alerts"),
        ]

        for check in ok_checks:
            report.add_check(check)
        report.compute_summary()

        assert report.overall_status == HealthStatus.OK
        assert report.summary["ok"] == 6
        assert report.summary["critical"] == 0

    def test_full_health_report_with_failures(self):
        """Full health report with mixed status checks."""
        from datetime import datetime, timezone

        report = HealthReport(
            cluster="test-cluster",
            namespace="ferovinum",
            timestamp=datetime.now(timezone.utc).isoformat()
        )

        report.add_check(CheckResult("eks_nodes", HealthStatus.OK, "All nodes Ready"))
        report.add_check(CheckResult("deployments", HealthStatus.CRITICAL, "2 degraded"))
        report.add_check(CheckResult("hpa", HealthStatus.WARNING, "HPA maxed"))
        report.compute_summary()

        assert report.overall_status == HealthStatus.CRITICAL
        assert report.summary["ok"] == 1
        assert report.summary["critical"] == 1
        assert report.summary["warning"] == 1

    def test_report_json_serialisable(self):
        """Health report must be JSON serialisable for alerting integrations."""
        from datetime import datetime, timezone

        report = HealthReport(
            cluster="c", namespace="n",
            timestamp=datetime.now(timezone.utc).isoformat()
        )
        report.add_check(CheckResult("check", HealthStatus.OK, "ok", {"count": 5}))
        report.compute_summary()

        # Should not raise
        json_str = json.dumps(report.to_dict())
        assert json_str is not None
        data = json.loads(json_str)
        assert data["overall_status"] == "ok"

    def test_prometheus_check_connection_failure_returns_unknown(self):
        """When Prometheus is unreachable, status should be UNKNOWN not CRITICAL."""
        result = check_prometheus_alerts("ferovinum", "http://unreachable-host:9090")
        assert result.status == HealthStatus.UNKNOWN

    def test_rds_check_aws_cli_failure(self):
        with patch("health_check.run_aws", return_value=(1, "", "AccessDenied")):
            result = check_rds_via_cloudwatch("ferovinum-prod")
        assert result.status == HealthStatus.UNKNOWN
        assert "AccessDenied" in result.message
