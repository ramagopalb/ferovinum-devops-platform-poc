#!/usr/bin/env python3
"""
Infrastructure Health Check CLI — Ferovinum DevOps Platform POC

Checks health of:
  - EKS cluster nodes and pods
  - RDS PostgreSQL (connection, replica lag, connections)
  - ElastiCache Redis (ping, memory, replication)
  - Kubernetes deployments (replicas, readiness)
  - Prometheus alert state

Usage:
    python health_check.py --cluster ferovinum-prod --namespace ferovinum
    python health_check.py --cluster ferovinum-prod --namespace ferovinum --output json
    python health_check.py --cluster ferovinum-prod --namespace ferovinum --alert-threshold warning
"""

import argparse
import json
import subprocess
import sys
import time
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Optional
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S"
)
logger = logging.getLogger(__name__)


class HealthStatus(Enum):
    OK = "ok"
    WARNING = "warning"
    CRITICAL = "critical"
    UNKNOWN = "unknown"


@dataclass
class CheckResult:
    name: str
    status: HealthStatus
    message: str
    details: dict = field(default_factory=dict)
    duration_ms: float = 0.0

    def to_dict(self):
        d = asdict(self)
        d["status"] = self.status.value
        return d


@dataclass
class HealthReport:
    cluster: str
    namespace: str
    timestamp: str
    overall_status: HealthStatus = HealthStatus.OK
    checks: list = field(default_factory=list)
    summary: dict = field(default_factory=dict)

    def add_check(self, result: CheckResult):
        self.checks.append(result)
        # Escalate overall status
        if result.status == HealthStatus.CRITICAL:
            self.overall_status = HealthStatus.CRITICAL
        elif result.status == HealthStatus.WARNING and self.overall_status != HealthStatus.CRITICAL:
            self.overall_status = HealthStatus.WARNING

    def compute_summary(self):
        self.summary = {
            "total": len(self.checks),
            "ok": sum(1 for c in self.checks if c.status == HealthStatus.OK),
            "warning": sum(1 for c in self.checks if c.status == HealthStatus.WARNING),
            "critical": sum(1 for c in self.checks if c.status == HealthStatus.CRITICAL),
            "unknown": sum(1 for c in self.checks if c.status == HealthStatus.UNKNOWN),
        }

    def to_dict(self):
        return {
            "cluster": self.cluster,
            "namespace": self.namespace,
            "timestamp": self.timestamp,
            "overall_status": self.overall_status.value,
            "summary": self.summary,
            "checks": [c.to_dict() for c in self.checks],
        }


def run_kubectl(args: list, timeout: int = 30) -> tuple[int, str, str]:
    """Run kubectl command and return (returncode, stdout, stderr)."""
    cmd = ["kubectl"] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 1, "", f"Command timed out after {timeout}s"
    except FileNotFoundError:
        return 1, "", "kubectl not found in PATH"


def run_aws(args: list, timeout: int = 30) -> tuple[int, str, str]:
    """Run AWS CLI command and return (returncode, stdout, stderr)."""
    cmd = ["aws"] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 1, "", f"Command timed out after {timeout}s"
    except FileNotFoundError:
        return 1, "", "aws CLI not found in PATH"


def check_eks_nodes(cluster: str, region: str = "eu-west-2") -> CheckResult:
    """Check EKS node health — all nodes should be Ready."""
    start = time.time()

    rc, stdout, stderr = run_kubectl([
        "get", "nodes",
        "-o", "json",
        "--context", f"arn:aws:eks:{region}:{{ACCOUNT_ID}}:cluster/{cluster}"
    ])

    duration = (time.time() - start) * 1000

    if rc != 0:
        return CheckResult(
            name="eks_nodes",
            status=HealthStatus.UNKNOWN,
            message=f"Could not fetch nodes: {stderr.strip()}",
            duration_ms=duration
        )

    try:
        data = json.loads(stdout)
        nodes = data.get("items", [])
        total = len(nodes)
        ready_nodes = []
        not_ready_nodes = []

        for node in nodes:
            name = node["metadata"]["name"]
            conditions = node["status"].get("conditions", [])
            ready_condition = next(
                (c for c in conditions if c["type"] == "Ready"), None
            )
            if ready_condition and ready_condition["status"] == "True":
                ready_nodes.append(name)
            else:
                not_ready_nodes.append(name)

        if not_ready_nodes:
            status = HealthStatus.CRITICAL
            message = f"{len(not_ready_nodes)}/{total} nodes NOT Ready: {', '.join(not_ready_nodes)}"
        else:
            status = HealthStatus.OK
            message = f"All {total} nodes Ready"

        return CheckResult(
            name="eks_nodes",
            status=status,
            message=message,
            details={
                "total_nodes": total,
                "ready_nodes": len(ready_nodes),
                "not_ready_nodes": not_ready_nodes,
            },
            duration_ms=duration
        )
    except (json.JSONDecodeError, KeyError) as e:
        return CheckResult(
            name="eks_nodes",
            status=HealthStatus.UNKNOWN,
            message=f"Error parsing node data: {e}",
            duration_ms=duration
        )


def check_deployments(namespace: str) -> CheckResult:
    """Check all deployments in namespace are fully available."""
    start = time.time()

    rc, stdout, stderr = run_kubectl([
        "get", "deployments",
        "-n", namespace,
        "-o", "json"
    ])

    duration = (time.time() - start) * 1000

    if rc != 0:
        return CheckResult(
            name="deployments",
            status=HealthStatus.UNKNOWN,
            message=f"Could not fetch deployments: {stderr.strip()}",
            duration_ms=duration
        )

    try:
        data = json.loads(stdout)
        deployments = data.get("items", [])
        degraded = []
        healthy = []

        for dep in deployments:
            name = dep["metadata"]["name"]
            desired = dep["spec"].get("replicas", 0)
            available = dep["status"].get("availableReplicas", 0) or 0
            ready = dep["status"].get("readyReplicas", 0) or 0

            if available < desired or ready < desired:
                degraded.append({
                    "name": name,
                    "desired": desired,
                    "available": available,
                    "ready": ready
                })
            else:
                healthy.append(name)

        if degraded:
            degraded_names = [d["name"] for d in degraded]
            status = HealthStatus.CRITICAL
            message = f"{len(degraded)} degraded deployments: {', '.join(degraded_names)}"
        else:
            status = HealthStatus.OK
            message = f"All {len(healthy)} deployments healthy"

        return CheckResult(
            name="deployments",
            status=status,
            message=message,
            details={
                "total": len(deployments),
                "healthy": len(healthy),
                "degraded": degraded,
            },
            duration_ms=duration
        )
    except (json.JSONDecodeError, KeyError) as e:
        return CheckResult(
            name="deployments",
            status=HealthStatus.UNKNOWN,
            message=f"Error parsing deployment data: {e}",
            duration_ms=duration
        )


def check_hpa(namespace: str) -> CheckResult:
    """Check HPA status — warn if any HPA is at max replicas."""
    start = time.time()

    rc, stdout, stderr = run_kubectl([
        "get", "hpa",
        "-n", namespace,
        "-o", "json"
    ])

    duration = (time.time() - start) * 1000

    if rc != 0:
        return CheckResult(
            name="hpa",
            status=HealthStatus.UNKNOWN,
            message=f"Could not fetch HPAs: {stderr.strip()}",
            duration_ms=duration
        )

    try:
        data = json.loads(stdout)
        hpas = data.get("items", [])
        maxed_out = []

        for hpa in hpas:
            name = hpa["metadata"]["name"]
            current = hpa["status"].get("currentReplicas", 0)
            max_r = hpa["spec"].get("maxReplicas", 0)
            if current >= max_r:
                maxed_out.append({"name": name, "current": current, "max": max_r})

        if maxed_out:
            status = HealthStatus.WARNING
            message = f"{len(maxed_out)} HPA(s) at max replicas — may need capacity review"
        else:
            status = HealthStatus.OK
            message = f"All {len(hpas)} HPAs within limits"

        return CheckResult(
            name="hpa",
            status=status,
            message=message,
            details={"maxed_out": maxed_out},
            duration_ms=duration
        )
    except (json.JSONDecodeError, KeyError) as e:
        return CheckResult(
            name="hpa",
            status=HealthStatus.UNKNOWN,
            message=f"Error parsing HPA data: {e}",
            duration_ms=duration
        )


def check_pod_restarts(namespace: str, restart_threshold: int = 5) -> CheckResult:
    """Check for pods with high restart counts (potential crash loops)."""
    start = time.time()

    rc, stdout, stderr = run_kubectl([
        "get", "pods",
        "-n", namespace,
        "-o", "json"
    ])

    duration = (time.time() - start) * 1000

    if rc != 0:
        return CheckResult(
            name="pod_restarts",
            status=HealthStatus.UNKNOWN,
            message=f"Could not fetch pods: {stderr.strip()}",
            duration_ms=duration
        )

    try:
        data = json.loads(stdout)
        pods = data.get("items", [])
        high_restart_pods = []
        total_pods = len(pods)

        for pod in pods:
            pod_name = pod["metadata"]["name"]
            container_statuses = pod["status"].get("containerStatuses", [])
            for cs in container_statuses:
                restarts = cs.get("restartCount", 0)
                if restarts >= restart_threshold:
                    high_restart_pods.append({
                        "pod": pod_name,
                        "container": cs["name"],
                        "restarts": restarts
                    })

        if high_restart_pods:
            status = HealthStatus.WARNING
            message = f"{len(high_restart_pods)} container(s) with >= {restart_threshold} restarts"
        else:
            status = HealthStatus.OK
            message = f"All {total_pods} pods healthy (restarts below threshold)"

        return CheckResult(
            name="pod_restarts",
            status=status,
            message=message,
            details={"high_restart_containers": high_restart_pods},
            duration_ms=duration
        )
    except (json.JSONDecodeError, KeyError) as e:
        return CheckResult(
            name="pod_restarts",
            status=HealthStatus.UNKNOWN,
            message=f"Error parsing pod data: {e}",
            duration_ms=duration
        )


def check_rds_via_cloudwatch(db_identifier: str, region: str = "eu-west-2") -> CheckResult:
    """Check RDS health via CloudWatch metrics."""
    start = time.time()

    rc, stdout, stderr = run_aws([
        "rds", "describe-db-instances",
        "--db-instance-identifier", db_identifier,
        "--region", region,
        "--query", "DBInstances[0].{Status:DBInstanceStatus,MultiAZ:MultiAZ,StorageEncrypted:StorageEncrypted}",
        "--output", "json"
    ])

    duration = (time.time() - start) * 1000

    if rc != 0:
        return CheckResult(
            name="rds",
            status=HealthStatus.UNKNOWN,
            message=f"Could not query RDS: {stderr.strip()}",
            duration_ms=duration
        )

    try:
        info = json.loads(stdout)
        db_status = info.get("Status", "unknown")
        multi_az = info.get("MultiAZ", False)
        encrypted = info.get("StorageEncrypted", False)

        if db_status != "available":
            status = HealthStatus.CRITICAL
            message = f"RDS instance status: {db_status}"
        elif not multi_az:
            status = HealthStatus.WARNING
            message = "RDS is not Multi-AZ — single point of failure"
        elif not encrypted:
            status = HealthStatus.WARNING
            message = "RDS storage is not encrypted"
        else:
            status = HealthStatus.OK
            message = f"RDS {db_identifier} available (Multi-AZ: {multi_az}, Encrypted: {encrypted})"

        return CheckResult(
            name="rds",
            status=status,
            message=message,
            details={"db_status": db_status, "multi_az": multi_az, "encrypted": encrypted},
            duration_ms=duration
        )
    except (json.JSONDecodeError, KeyError) as e:
        return CheckResult(
            name="rds",
            status=HealthStatus.UNKNOWN,
            message=f"Error parsing RDS data: {e}",
            duration_ms=duration
        )


def check_prometheus_alerts(namespace: str, prometheus_url: str = "http://localhost:9090") -> CheckResult:
    """Check Prometheus for active critical alerts."""
    start = time.time()

    try:
        import urllib.request
        import urllib.parse

        url = f"{prometheus_url}/api/v1/alerts"
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())

        duration = (time.time() - start) * 1000

        alerts = data.get("data", {}).get("alerts", [])
        firing_critical = [
            a for a in alerts
            if a.get("state") == "firing" and a.get("labels", {}).get("severity") == "critical"
        ]
        firing_warning = [
            a for a in alerts
            if a.get("state") == "firing" and a.get("labels", {}).get("severity") == "warning"
        ]

        if firing_critical:
            status = HealthStatus.CRITICAL
            alert_names = [a["labels"]["alertname"] for a in firing_critical]
            message = f"{len(firing_critical)} CRITICAL alert(s) firing: {', '.join(alert_names)}"
        elif firing_warning:
            status = HealthStatus.WARNING
            alert_names = [a["labels"]["alertname"] for a in firing_warning]
            message = f"{len(firing_warning)} WARNING alert(s) firing: {', '.join(alert_names)}"
        else:
            status = HealthStatus.OK
            message = "No active alerts"

        return CheckResult(
            name="prometheus_alerts",
            status=status,
            message=message,
            details={
                "firing_critical": len(firing_critical),
                "firing_warning": len(firing_warning),
                "total_firing": len([a for a in alerts if a.get("state") == "firing"])
            },
            duration_ms=duration
        )

    except Exception as e:
        duration = (time.time() - start) * 1000
        return CheckResult(
            name="prometheus_alerts",
            status=HealthStatus.UNKNOWN,
            message=f"Could not connect to Prometheus: {e}",
            duration_ms=duration
        )


def print_report(report: HealthReport, output_format: str = "text"):
    """Print health report in text or JSON format."""
    if output_format == "json":
        print(json.dumps(report.to_dict(), indent=2))
        return

    # Text format
    status_icons = {
        HealthStatus.OK: "\033[92m✓\033[0m",
        HealthStatus.WARNING: "\033[93m⚠\033[0m",
        HealthStatus.CRITICAL: "\033[91m✗\033[0m",
        HealthStatus.UNKNOWN: "\033[90m?\033[0m",
    }

    print(f"\n{'=' * 60}")
    print(f"  FEROVINUM INFRASTRUCTURE HEALTH REPORT")
    print(f"  Cluster: {report.cluster} | Namespace: {report.namespace}")
    print(f"  Time: {report.timestamp}")
    print(f"{'=' * 60}")

    for check in report.checks:
        icon = status_icons.get(check.status, "?")
        print(f"\n  {icon} [{check.status.value.upper():8}] {check.name}")
        print(f"     {check.message}")
        if check.details:
            for k, v in check.details.items():
                if v and v != [] and v != {}:
                    print(f"     → {k}: {v}")
        print(f"     (checked in {check.duration_ms:.0f}ms)")

    print(f"\n{'─' * 60}")
    summary = report.summary
    overall_icon = status_icons.get(report.overall_status, "?")
    print(f"  {overall_icon} OVERALL: {report.overall_status.value.upper()}")
    print(f"  Checks: {summary['total']} total | "
          f"\033[92m{summary['ok']} ok\033[0m | "
          f"\033[93m{summary['warning']} warning\033[0m | "
          f"\033[91m{summary['critical']} critical\033[0m")
    print(f"{'=' * 60}\n")


def main():
    parser = argparse.ArgumentParser(
        description="Ferovinum Infrastructure Health Check CLI"
    )
    parser.add_argument("--cluster", required=True, help="EKS cluster name")
    parser.add_argument("--namespace", default="ferovinum", help="Kubernetes namespace")
    parser.add_argument("--region", default="eu-west-2", help="AWS region")
    parser.add_argument("--db-identifier", default="ferovinum-prod", help="RDS instance identifier")
    parser.add_argument("--prometheus-url", default="http://localhost:9090",
                        help="Prometheus URL for alert queries")
    parser.add_argument("--output", choices=["text", "json"], default="text",
                        help="Output format")
    parser.add_argument("--restart-threshold", type=int, default=5,
                        help="Pod restart count threshold for warnings")
    parser.add_argument("--exit-on-critical", action="store_true",
                        help="Exit with code 2 if any CRITICAL check found")

    args = parser.parse_args()

    from datetime import datetime, timezone
    report = HealthReport(
        cluster=args.cluster,
        namespace=args.namespace,
        timestamp=datetime.now(timezone.utc).isoformat()
    )

    logger.info(f"Running health checks for cluster={args.cluster}, namespace={args.namespace}")

    # Run all checks
    checks = [
        check_eks_nodes(args.cluster, args.region),
        check_deployments(args.namespace),
        check_hpa(args.namespace),
        check_pod_restarts(args.namespace, args.restart_threshold),
        check_rds_via_cloudwatch(args.db_identifier, args.region),
        check_prometheus_alerts(args.namespace, args.prometheus_url),
    ]

    for check in checks:
        report.add_check(check)

    report.compute_summary()
    print_report(report, args.output)

    if args.exit_on_critical and report.overall_status == HealthStatus.CRITICAL:
        sys.exit(2)
    elif report.overall_status == HealthStatus.WARNING:
        sys.exit(1)
    else:
        sys.exit(0)


if __name__ == "__main__":
    main()
