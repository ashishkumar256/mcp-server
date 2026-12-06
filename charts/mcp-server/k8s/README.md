# Kubernetes MCP Server Helm Chart

This directory contains a Helm chart and the Python MCP server source used to build its container image.

## Chart contents

- `Chart.yaml` and `values.yaml` — chart metadata and configurable defaults
- `templates/deployment.yaml` — MCP server Deployment
- `templates/service.yaml` — ClusterIP Service
- `templates/serviceaccount.yaml` — dedicated ServiceAccount
- `templates/rbac.yaml` — namespace-scoped workload permissions and optional cluster-scoped readers
- `k8s_mcp_server.py`, `requirements.txt`, `Dockerfile` — server application and image build

## Build the image

Run from this directory:

```bash
docker build -t kubernetes-mcp-server:1.0.0 .
```

Push the image to a registry accessible by your Kubernetes cluster, then configure `image.repository` and `image.tag` in a values file.

## Install the chart

The release namespace is also the namespace in which the MCP server's workload Role is created.

```bash
helm lint .
helm template k8s-mcp-server . --namespace middleware
helm upgrade --install k8s-mcp-server . \
  --namespace middleware --create-namespace \
  --set image.repository=YOUR_REGISTRY/kubernetes-mcp-server \
  --set image.tag=1.0.0
```

The MCP endpoint is exposed internally at:

`http://k8s-mcp-server-kubernetes-mcp-server.middleware.svc:8000/mcp`

If you override the release name or chart fullname, the Service DNS name changes accordingly.

## Configuration

Common overrides:

```yaml
replicaCount: 1
image:
  repository: YOUR_REGISTRY/kubernetes-mcp-server
  tag: "1.0.0"
service:
  type: ClusterIP
  port: 8000
rbac:
  create: true
  storageClassReader: true
  namespaceReader: false
```

Set `rbac.namespaceReader=true` only if the `list_namespaces` MCP tool is required. It grants cluster-wide read access to Namespace objects. StorageClass discovery is enabled by default through a separate read-only ClusterRole. Workload permissions remain scoped to the Helm release namespace.

## Security notes

- The chart creates a dedicated ServiceAccount and applies non-root, seccomp, read-only-root-filesystem, and dropped-capability settings by default.
- The example RBAC allows reading pods and logs and patching selected workload/configuration resources in the release namespace. Review it carefully before enabling this server in a production cluster.
- The MCP HTTP endpoint has no authentication or TLS configured. Keep it on a trusted private network; add an authenticated TLS-terminating gateway before exposing it externally.
- `apply_manifest` is a general server-side apply tool. Kubernetes RBAC is the enforcement boundary for which resources the server can change.
- The chart does not create a namespace when rendered; use `--create-namespace` during installation if needed.

## MCP tools

| Tool | Purpose |
|---|---|
| `list_namespaces` | List cluster namespaces (requires optional namespace reader RBAC) |
| `list_pods` | List pods in a namespace |
| `get_pod_logs` | Read recent pod logs |
| `list_storage_classes` | List StorageClasses |
| `apply_manifest` | Apply YAML with Kubernetes server-side apply |
