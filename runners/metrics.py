"""
Prometheus metrics for workflow runner

Metrics are exposed via HTTP endpoint for Prometheus scraping.
Supports Pushgateway for ephemeral job-based workloads.
"""

import os
import logging
from prometheus_client import Counter, Histogram, Gauge, Info, push_to_gateway, REGISTRY
import time

logger = logging.getLogger(__name__)

# Pushgateway configuration
PUSHGATEWAY_URL = os.environ.get('PUSHGATEWAY_URL', '')


# Workflow execution metrics
workflow_executions_total = Counter(
    'workflow_executions_total',
    'Total number of workflow executions',
    ['workflow_id', 'status']
)

workflow_duration_seconds = Histogram(
    'workflow_duration_seconds',
    'Workflow execution duration in seconds',
    ['workflow_id', 'status'],
    buckets=[10, 30, 60, 120, 300, 600, 1800, 3600]
)

workflow_steps_total = Counter(
    'workflow_steps_total',
    'Total number of workflow steps executed',
    ['workflow_id', 'step_name', 'status']
)

workflow_step_duration_seconds = Histogram(
    'workflow_step_duration_seconds',
    'Step execution duration in seconds',
    ['workflow_id', 'step_name'],
    buckets=[1, 5, 10, 30, 60, 120, 300]
)

# Retry metrics
workflow_retries_total = Counter(
    'workflow_retries_total',
    'Total number of workflow retries',
    ['workflow_id', 'retry_reason']
)

workflow_dlq_total = Counter(
    'workflow_dlq_total',
    'Total number of messages sent to dead letter queue',
    ['workflow_id', 'reason']
)

# Tool version metrics
tool_version_changes_total = Counter(
    'tool_version_changes_total',
    'Total number of tool version changes',
    ['tool', 'version']
)

# Queue metrics
active_executions = Gauge(
    'active_executions',
    'Number of currently executing workflows'
)

# Git operations
git_clone_duration_seconds = Histogram(
    'git_clone_duration_seconds',
    'Git clone duration in seconds',
    buckets=[1, 5, 10, 30, 60, 120]
)

git_clone_failures_total = Counter(
    'git_clone_failures_total',
    'Total number of git clone failures',
    ['error_type']
)

# Dependency installation
dependency_install_duration_seconds = Histogram(
    'dependency_install_duration_seconds',
    'Dependency installation duration in seconds',
    ['dependency_type'],
    buckets=[5, 10, 30, 60, 120, 300]
)

dependency_install_failures_total = Counter(
    'dependency_install_failures_total',
    'Total number of dependency installation failures',
    ['dependency_type']
)

# Worker info
worker_info = Info('workflow_runner', 'Workflow runner information')


class MetricsCollector:
    """Helper class to record metrics"""

    def __init__(self):
        self.execution_start_times = {}
        self.step_start_times = {}

    def record_execution_start(self, execution_id, workflow_id):
        """Record workflow execution start"""
        self.execution_start_times[execution_id] = time.time()
        active_executions.inc()

    def record_execution_end(self, execution_id, workflow_id, status):
        """Record workflow execution completion"""
        if execution_id in self.execution_start_times:
            duration = time.time() - self.execution_start_times[execution_id]
            workflow_duration_seconds.labels(
                workflow_id=workflow_id,
                status=status
            ).observe(duration)
            del self.execution_start_times[execution_id]

        workflow_executions_total.labels(
            workflow_id=workflow_id,
            status=status
        ).inc()
        active_executions.dec()

    def record_step_start(self, execution_id, step_name):
        """Record step execution start"""
        key = f"{execution_id}:{step_name}"
        self.step_start_times[key] = time.time()

    def record_step_end(self, execution_id, workflow_id, step_name, status):
        """Record step execution completion"""
        key = f"{execution_id}:{step_name}"

        if key in self.step_start_times:
            duration = time.time() - self.step_start_times[key]
            workflow_step_duration_seconds.labels(
                workflow_id=workflow_id,
                step_name=step_name
            ).observe(duration)
            del self.step_start_times[key]

        workflow_steps_total.labels(
            workflow_id=workflow_id,
            step_name=step_name,
            status=status
        ).inc()

    def record_retry(self, workflow_id, reason):
        """Record workflow retry"""
        workflow_retries_total.labels(
            workflow_id=workflow_id,
            retry_reason=reason
        ).inc()

    def record_dlq(self, workflow_id, reason):
        """Record message sent to DLQ"""
        workflow_dlq_total.labels(
            workflow_id=workflow_id,
            reason=reason
        ).inc()

    def record_tool_change(self, tool, version):
        """Record tool version change"""
        tool_version_changes_total.labels(
            tool=tool,
            version=version
        ).inc()

    def record_git_clone(self, duration, success=True, error_type=None):
        """Record git clone operation"""
        git_clone_duration_seconds.observe(duration)
        if not success and error_type:
            git_clone_failures_total.labels(error_type=error_type).inc()

    def record_dependency_install(self, dependency_type, duration, success=True):
        """Record dependency installation"""
        dependency_install_duration_seconds.labels(
            dependency_type=dependency_type
        ).observe(duration)

        if not success:
            dependency_install_failures_total.labels(
                dependency_type=dependency_type
            ).inc()


# Global metrics collector
metrics_collector = MetricsCollector()


def push_metrics_to_gateway(pushgateway_url=None):
    """
    Push all registry metrics to Prometheus Pushgateway.

    This is used in ephemeral mode where jobs exit after processing
    and cannot be scraped by Prometheus directly.

    Args:
        pushgateway_url: Optional Pushgateway URL override.
                        Falls back to PUSHGATEWAY_URL env var.
    """
    url = pushgateway_url or PUSHGATEWAY_URL

    if not url:
        logger.debug("No Pushgateway URL configured, skipping metrics push")
        return

    try:
        # Get hostname for grouping key (identifies this job instance)
        hostname = os.environ.get('HOSTNAME', 'unknown')
        job_name = 'workflow-runner'

        # Push metrics with hostname as grouping key
        push_to_gateway(
            url,
            job=job_name,
            registry=REGISTRY,
            grouping_key={'instance': hostname}
        )

        logger.info(f"Successfully pushed metrics to Pushgateway at {url}")

    except Exception as e:
        # Log but don't fail - metrics push is best-effort
        logger.warning(f"Failed to push metrics to Pushgateway: {e}")
