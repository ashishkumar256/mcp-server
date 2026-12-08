# Kubernetes AI Agent

An HTTP AI agent that uses the Kubernetes MCP server for all cluster interactions.
It does not import or use the Kubernetes Python client.

## Architecture

```text
User / API client
      |
      v
Kubernetes AI Agent (FastAPI + Groq)
      |  MCP Streamable HTTP
      v
Kubernetes MCP Server
      |
      v
Kubernetes API
```

The agent discovers MCP tools at runtime, exposes their schemas to the Groq model,
executes requested tool calls through an MCP client session, and returns the model's
final response together with a tool-call trace.

## Configuration

| Environment variable | Default | Description |
|---|---|---|
| `GROQ_API_KEY` | Required | Groq API key |
| `GROQ_MODEL` | `llama-3.3-70b-versatile` | Groq chat model |
| `MCP_SERVER_URL` | `http://k8s-mcp-server-kubernetes-mcp-server:8000/mcp` | MCP Streamable HTTP endpoint |
| `MAX_TOOL_ROUNDS` | `8` | Maximum agent tool-call rounds |

## Run locally

Install dependencies and configure environment variables:

```bash
cd build/ai-agent
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export GROQ_API_KEY="your-groq-api-key"
export MCP_SERVER_URL="http://localhost:8000/mcp"
uvicorn main:app --host 0.0.0.0 --port 8001
```

The MCP server must be reachable at `MCP_SERVER_URL`. For a cluster-local MCP server,
use kubectl port-forward from another terminal:

```bash
kubectl -n ai port-forward svc/k8s-mcp-server-kubernetes-mcp-server 8000:8000
```

## Send a request

```bash
curl -X POST http://localhost:8001/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"List pods in the ai namespace and summarize their status."}'
```

Example deployment request:

```bash
curl -X POST http://localhost:8001/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"Apply an Nginx Deployment with 2 replicas in the test namespace."}'
```

The response contains the model's answer and a `tool_calls` array showing the MCP tools
invoked and their results.

## Security notes

- Keep the agent API internal; the sample does not implement user authentication.
- Store the Groq API key in a Kubernetes Secret, not in source control or image layers.
- The agent can invoke every tool exposed by the configured MCP server. Its
  `apply_manifest` tool can modify cluster resources, subject to the MCP server's RBAC.
- Review and restrict MCP server tools and RBAC before exposing the agent to users.

## Stateful WebSocket chat

The WebSocket endpoint keeps conversation history for as long as the connection stays
open. Send one JSON message and wait for its response before sending the next message.
Later questions can refer to namespaces, pods, or other details discussed earlier.

Connect with `websocat`:

```bash
websocat ws://localhost:8001/ws/chat
```

Then send messages one at a time:

```json
{"message":"Show me the list of namespaces"}
{"message":"Show me the pods in the middleware namespace"}
{"message":"Show me their logs"}
```

Each message receives a JSON response containing the agent's answer, model, and tool-call
trace. The existing HTTP `/chat` endpoint remains stateless and unchanged.

Conversation history is held in application memory and is isolated to the WebSocket
connection. Disconnecting ends that conversation; reconnecting starts a new one.
The MCP connection is opened for each message, while the conversation history is retained.

## WebSocket step-by-step progress

During `/ws/chat`, the agent streams progress messages as MCP tools execute. Each tool
call produces a `step_started` event followed by either `step_completed` or `step_failed`.
The result field contains the raw MCP tool result, decoded as JSON when possible.

Example event:

```json
{
  "type": "step_completed",
  "tool": "list_namespaces",
  "arguments": {},
  "result": {
    "result": [
      {
        "name": "default",
        "status": "Active"
      }
    ]
  }
}
```

Progress is streamed for regular tool calls and internal calls such as namespace checks,
pod-health checks, event/log diagnostics, and automatic Deployment readiness checks.
The final model response is sent separately as a `final_response` event. Manifest contents
and credential-like values are not included in progress arguments.

## Interactive tool approval

The WebSocket endpoint asks for approval before executing every MCP tool except
`wait_for_deployment_ready`, `get_pod_events`, and `get_pod_logs`.

When approval is needed, the server sends a message similar to:

```json
{
  "type": "approval_required",
  "approval_id": "unique-request-id",
  "tool": "apply_manifest",
  "arguments": {
    "resources": [
      {
        "kind": "Deployment",
        "name": "nginx",
        "namespace": "default"
      }
    ]
  },
  "message": "Approve execution of tool 'apply_manifest'?"
}
```

For interactive terminal use, simply type `y` to approve or `n` to reject.
You can also send a structured response using the exact approval ID:

```json
{"type":"approval_response","approval_id":"unique-request-id","approved":true}
```

Set `approved` to `false` to reject the action. The agent receives the decision
and continues its response without executing a rejected tool. Approval previews
hide manifest contents and redact credential-like values.

The HTTP `/chat` endpoint cannot pause for interactive approval. Tool calls that
require approval are therefore rejected on that endpoint; use `/ws/chat` for
interactive operations.

## Human-friendly terminal client

The WebSocket API streams structured JSON events. For a terminal experience similar
to the interactive agent session in the reference project, use `client.py`. It
formats tool calls and raw MCP results as readable `[Tool]` and `[Result]` blocks,
and prompts for `y/n` approval automatically.

Start the agent API in one terminal, then run this client from `build/ai-agent`
in another terminal:

```bash
pip install -r requirements.txt
python client.py
```

To connect to a different agent endpoint:

```bash
python client.py --url ws://localhost:8001/ws/chat
```

Enter the deployment request once. The client will display each tool, ask for
approval when required, print the raw MCP result, and continue receiving events
until the agent sends its final response. Type `/exit` to end the session.
