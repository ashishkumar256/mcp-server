# Kubernetes MCP Server

A custom Kubernetes MCP server built with Python, the official MCP Python SDK, and the Kubernetes Python client. It exposes Kubernetes operations as MCP tools over Streamable HTTP.

## Project structure

- k8s_mcp_server.py — MCP server and Kubernetes tools
- requirements.txt — Python dependencies
- Dockerfile — container image
- rbac.yaml — ServiceAccount and least-privilege example RBAC
- deployment.yaml — Deployment and ClusterIP Service

## Exposed tools

| Tool | Description |
|---|---|
| list_namespaces | List cluster namespaces |
| list_pods | List pods in a namespace |
| get_pod_logs | Read recent pod logs |
| list_storage_classes | List StorageClasses |
| apply_manifest | Apply YAML using Kubernetes server-side apply |

## Run locally

Requires Python 3.10+ and a working Kubernetes kubeconfig.

    python -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt
    python k8s_mcp_server.py

MCP endpoint: http://localhost:8000/mcp

The server tries in-cluster configuration first and falls back to local kubeconfig.

## Build and run with Docker

    docker build -t kubernetes-mcp-server:1.0 .

    docker run --rm --name kubernetes-mcp \
      -p 8000:8000 \
      -v "$HOME/.kube:/home/appuser/.kube:ro" \
      -e KUBECONFIG=/home/appuser/.kube/config \
      kubernetes-mcp-server:1.0

Ensure the Kubernetes API endpoint in kubeconfig is reachable from inside the container. A localhost endpoint in kubeconfig usually needs container-network configuration.

## Deploy to Kubernetes

The manifests assume a namespace named middleware. Build and push the image to a registry accessible by your cluster, then update the image in deployment.yaml if needed.

    kubectl create namespace middleware
    kubectl apply -f rbac.yaml
    kubectl apply -f deployment.yaml
    kubectl get pods,svc -n middleware

Port-forward for local testing:

    kubectl port-forward -n middleware svc/kubernetes-mcp 8000:8000

Then connect an MCP client to http://localhost:8000/mcp.

## Permissions and security

- Workload permissions are scoped to the middleware namespace.
- StorageClass discovery uses a separate cluster-scoped read-only permission.
- apply_manifest can request any resource type, but Kubernetes RBAC limits what the server identity can change.
- Review and narrow RBAC permissions for your environment.
- The HTTP endpoint has no authentication configured. Keep it on a trusted network and add authentication/TLS before exposing it beyond a private development environment.
- Do not mount a developer kubeconfig in production. Use a dedicated ServiceAccount with least-privilege RBAC.

## Architecture

This server exposes tools; it does not include an LLM or agent loop. An MCP-compatible AI application connects as the client, discovers the tools, and decides when to invoke them.
