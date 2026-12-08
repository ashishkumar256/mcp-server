# GitHub MCP Server

This chart deploys the official GitHub MCP server using its Streamable HTTP transport.

## Install

```bash
helm upgrade --install github-mcp-server ./charts/mcp-server/github \
  --namespace mcp-servers --create-namespace \
  --set credentials.githubToken='<GITHUB_PERSONAL_ACCESS_TOKEN>'
```

The token is stored in a Kubernetes Secret and exposed to the container as
`GITHUB_PERSONAL_ACCESS_TOKEN`.

For production, prefer creating a Secret outside Helm and passing its name:

```bash
kubectl create secret generic github-mcp-credentials \
  --namespace mcp-servers \
  --from-literal=githubToken='<GITHUB_PERSONAL_ACCESS_TOKEN>'

helm upgrade --install github-mcp-server ./charts/mcp-server/github \
  --namespace mcp-servers \
  --set credentials.existingSecret=github-mcp-credentials
```

## MCP endpoint

The service listens on port `8082`. The MCP endpoint URL is:

`http://github-mcp-server-github-mcp-server.mcp-servers.svc.cluster.local:8082`

Use the actual release name and namespace in the service DNS name.

Optional values:

- `server.toolsets`: comma-separated toolsets to enable.
- `server.readOnly=true`: expose read-only GitHub tools only.
- `image.tag`: pin an official image version instead of using `latest`.

The GitHub Personal Access Token should have only the permissions needed by the
enabled tools. Avoid committing tokens or sharing Helm command history containing
the token.
