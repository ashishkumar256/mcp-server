import logging
import time

import yaml
from kubernetes import client, config
from kubernetes.dynamic import DynamicClient
from kubernetes.config.config_exception import ConfigException
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("k8s-mcp")

transport_security = TransportSecuritySettings(
    allowed_hosts=[
        "k8s-mcp-server", "k8s-mcp-server:8000", "k8s-mcp-server:*",
        "k8s-mcp-server.ai", "k8s-mcp-server.ai:8000", "k8s-mcp-server.ai:*",
        "k8s-mcp-server.ai.svc", "k8s-mcp-server.ai.svc:8000", "k8s-mcp-server.ai.svc:*",
        "k8s-mcp-server.ai.svc.cluster.local",
        "k8s-mcp-server.ai.svc.cluster.local:8000",
        "k8s-mcp-server.ai.svc.cluster.local:*",
    ]
)

mcp = FastMCP(
    "Kubernetes MCP Server",
    host="0.0.0.0",
    port=8000,
    stateless_http=True,
    json_response=True,
    transport_security=transport_security,
)

try:
    config.load_incluster_config()
    logger.info("Loaded in-cluster Kubernetes configuration")
except ConfigException:
    config.load_kube_config()
    logger.info("Loaded local kubeconfig")

api_client = client.ApiClient()
core_v1 = client.CoreV1Api(api_client)
apps_v1 = client.AppsV1Api(api_client)
storage_v1 = client.StorageV1Api(api_client)
dynamic_client = DynamicClient(api_client)


@mcp.tool()
def list_namespaces() -> list[dict]:
    """List namespaces in the Kubernetes cluster."""
    result = core_v1.list_namespace()
    return [{"name": item.metadata.name, "status": item.status.phase} for item in result.items]


@mcp.tool()
def list_pods(namespace: str) -> list[dict]:
    """List pods with phase, readiness, container states, restart counts, and node."""
    result = core_v1.list_namespaced_pod(namespace=namespace)
    pods = []

    for pod in result.items:
        status = pod.status
        regular_statuses = status.container_statuses or [] if status else []
        init_statuses = status.init_container_statuses or [] if status else []

        def container_details(container_status):
            state = container_status.state
            if state.running:
                state_name = "Running"
                state_details = {"started_at": (
                    state.running.started_at.isoformat()
                    if state.running.started_at else None
                )}
            elif state.waiting:
                state_name = "Waiting"
                state_details = {
                    "reason": state.waiting.reason,
                    "message": state.waiting.message,
                }
            elif state.terminated:
                state_name = "Terminated"
                state_details = {
                    "reason": state.terminated.reason,
                    "message": state.terminated.message,
                    "exit_code": state.terminated.exit_code,
                    "finished_at": (
                        state.terminated.finished_at.isoformat()
                        if state.terminated.finished_at else None
                    ),
                }
            else:
                state_name = "Unknown"
                state_details = {}

            return {
                "name": container_status.name,
                "ready": container_status.ready,
                "restart_count": container_status.restart_count,
                "state": state_name,
                "details": state_details,
            }

        containers = [container_details(item) for item in regular_statuses]
        init_containers = [container_details(item) for item in init_statuses]
        all_containers_ready = (
            bool(containers)
            and all(item["ready"] for item in containers)
            and all(item["state"] == "Terminated" and item["details"].get("exit_code") == 0
                    for item in init_containers)
        )

        pods.append({
            "name": pod.metadata.name,
            "namespace": pod.metadata.namespace,
            "phase": status.phase if status else None,
            "ready": all_containers_ready,
            "node": pod.spec.node_name if pod.spec else None,
            "containers": containers,
            "init_containers": init_containers,
        })

    return pods


@mcp.tool()
def get_pod_logs(
    namespace: str,
    pod_name: str,
    tail_lines: int = 100,
    container: str | None = None,
) -> str:
    """Get recent logs from a pod; optionally select a container."""
    if not 1 <= tail_lines <= 1000:
        raise ValueError("tail_lines must be between 1 and 1000")
    return core_v1.read_namespaced_pod_log(
        name=pod_name, namespace=namespace, tail_lines=tail_lines, container=container
    )


@mcp.tool()
def get_pod_events(namespace: str, pod_name: str) -> list[dict]:
    """Get recent Kubernetes events for a pod that is not healthy or has unready containers, especially scheduling, image-pull, and volume-mount problems."""
    result = core_v1.list_namespaced_event(
        namespace=namespace,
        field_selector=f"involvedObject.kind=Pod,involvedObject.name={pod_name}",
    )
    events = []
    for event in result.items:
        timestamp = (
            event.event_time
            or event.last_timestamp
            or event.first_timestamp
            or event.metadata.creation_timestamp
        )
        events.append({
            "type": event.type,
            "reason": event.reason,
            "message": event.message,
            "count": event.count,
            "timestamp": timestamp.isoformat() if timestamp else None,
            "object": f"{event.involved_object.kind}/{event.involved_object.name}",
        })
    return sorted(events, key=lambda item: item["timestamp"] or "")


@mcp.tool()
def list_storage_classes() -> list[dict]:
    """List StorageClasses and identify the default StorageClass."""
    result = storage_v1.list_storage_class()
    return [
        {
            "name": item.metadata.name,
            "provisioner": item.provisioner,
            "is_default": (item.metadata.annotations or {}).get(
                "storageclass.kubernetes.io/is-default-class", "false"
            ) == "true",
        }
        for item in result.items
    ]


@mcp.tool()
def apply_manifest(manifest: str, namespace: str = "default") -> list[str]:
    """Apply YAML resources using Kubernetes server-side apply."""
    documents = [doc for doc in yaml.safe_load_all(manifest) if doc]
    if not documents:
        raise ValueError("No Kubernetes resources found in the supplied YAML")

    applied = []
    for body in documents:
        if not isinstance(body, dict):
            raise ValueError("Each YAML document must be a Kubernetes object")
        api_version = body.get("apiVersion")
        kind = body.get("kind")
        metadata = body.setdefault("metadata", {})
        name = metadata.get("name")
        if not api_version or not kind or not name:
            raise ValueError("Every resource must include apiVersion, kind and metadata.name")

        resource = dynamic_client.resources.get(api_version=api_version, kind=kind)
        if resource.namespaced:
            resource_namespace = metadata.get("namespace") or namespace
            metadata["namespace"] = resource_namespace
            response = resource.patch(
                name=name,
                namespace=resource_namespace,
                body=body,
                content_type="application/apply-patch+yaml",
                field_manager="kubernetes-mcp-server",
            )
        else:
            response = resource.patch(
                name=name,
                body=body,
                content_type="application/apply-patch+yaml",
                field_manager="kubernetes-mcp-server",
            )
        applied.append(f"{kind}/{response.metadata.name} applied")
    return applied


@mcp.tool()
def wait_for_deployment_ready(
    namespace: str,
    deployment_name: str,
    timeout_seconds: int = 180,
    poll_interval_seconds: int = 5,
) -> dict:
    """Wait for a Deployment rollout after apply_manifest. Call this after applying a Deployment. Returns Ready only when all desired replicas are updated and available; otherwise returns Failed or TimedOut with replica counts."""
    if not 1 <= timeout_seconds <= 600:
        raise ValueError("timeout_seconds must be between 1 and 600")
    if not 1 <= poll_interval_seconds <= 30:
        raise ValueError("poll_interval_seconds must be between 1 and 30")

    deadline = time.monotonic() + timeout_seconds

    while True:
        deployment = apps_v1.read_namespaced_deployment(
            name=deployment_name,
            namespace=namespace,
        )
        desired = (
            deployment.spec.replicas
            if deployment.spec and deployment.spec.replicas is not None
            else 1
        )
        status = deployment.status
        ready = (status.ready_replicas or 0) if status else 0
        available = (status.available_replicas or 0) if status else 0
        updated = (status.updated_replicas or 0) if status else 0
        conditions = (status.conditions or []) if status else []

        failed_condition = next(
            (
                condition for condition in conditions
                if condition.type == "Progressing"
                and condition.status == "False"
                and condition.reason == "ProgressDeadlineExceeded"
            ),
            None,
        )

        result = {
            "status": "Ready" if available >= desired and updated >= desired else "Progressing",
            "namespace": namespace,
            "deployment": deployment_name,
            "desired_replicas": desired,
            "ready_replicas": ready,
            "available_replicas": available,
            "updated_replicas": updated,
        }

        if result["status"] == "Ready":
            return result

        if failed_condition:
            result["status"] = "Failed"
            result["reason"] = failed_condition.message or failed_condition.reason
            return result

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            result["status"] = "TimedOut"
            result["message"] = (
                f"Deployment did not become ready within {timeout_seconds} seconds"
            )
            return result

        time.sleep(min(poll_interval_seconds, remaining))


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
