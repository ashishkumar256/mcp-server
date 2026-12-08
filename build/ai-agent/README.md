# Kubernetes AI Agent

An HTTP AI agent that connects to separate Kubernetes and GitHub MCP servers. It does not import or use the Kubernetes Python client.

## Architecture

```text
User / API client
      |
      v
AI Agent (FastAPI + Groq, port 8000)
      |                       |
      | MCP :8001             | MCP :8082
      v                       v
Kubernetes MCP          Custom GitHub MCP
      |                       |
Kubernetes API           GitHub REST API
```

The agent connects to both MCP servers, discovers their tools at runtime, exposes the combined schemas to the Groq model,
executes requested tool calls through an MCP client session, and returns the model's
final response together with a tool-call trace.

## Configuration

| Environment variable | Default | Description |
|---|---|---|
| `GROQ_API_KEY` | Required | Groq API key |
| `GROQ_MODEL` | `llama-3.3-70b-versatile` | Groq chat model |
| `MCP_K8S_URL` | `http://k8s-mcp-server:8001/mcp` | Kubernetes MCP endpoint |
| `MCP_GITHUB_URL` | `http://github-mcp-server:8082/mcp` | Custom GitHub MCP endpoint |
| `MAX_TOOL_ROUNDS` | `8` | Maximum agent tool-call rounds |

## Run locally

Install dependencies and configure environment variables:

```bash
cd build/ai-agent
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export GROQ_API_KEY="your-groq-api-key"
export MCP_K8S_URL="http://localhost:8001/mcp"
export MCP_GITHUB_URL="http://localhost:8082/mcp"
uvicorn main:app --host 0.0.0.0 --port 8000
```

Both MCP servers must be reachable at their configured URLs. For local development,
port-forward each service from another terminal:

```bash
kubectl -n ai port-forward svc/k8s-mcp-server 8001:8001
kubectl -n ai port-forward svc/github-mcp-server 8082:8082
```

## Send a request

```bash
curl -X POST http://localhost:8000/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"List pods in the ai namespace and summarize their status."}'
```

Example deployment request:

```bash
curl -X POST http://localhost:8000/chat \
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
websocat ws://localhost:8000/ws/chat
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

During `/ws/chat`, the agent streams progress messages as MCP tools execute.
Started events remain structured JSON. Completed and failed results are sent as
readable plain-text messages:

```text
[Action: 1, Status: completed, Result: "The cluster contains eight active namespaces."]
```

The result is a concise LLM-generated summary of the MCP tool result. The agent
still uses the full tool result internally for its next reasoning step.

Progress is streamed for regular tool calls and internal calls such as namespace checks,
pod-health checks, event/log diagnostics, and automatic Deployment readiness checks.
No separate final-response event is sent; the streamed step results provide the progress
output. Manifest contents and credential-like values are not included in progress arguments.

## Interactive tool approval

The WebSocket endpoint asks for approval before executing every MCP tool except
`wait_for_deployment_ready`, `get_pod_events`, and `get_pod_logs`.

When approval is needed, the server sends a **plain-text** prompt:

```text
[Approval Required]
[Tool] apply_manifest
Approve tool action 'apply_manifest'? [y/n]:
```

Reply with `y` to approve or `n` to reject directly on the WebSocket
connection. Tool progress, tool results, and final responses continue to use
JSON messages. Approval previews hide manifest contents and redact
credential-like values.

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
python client.py --url ws://localhost:8000/ws/chat
```

Enter the deployment request once. The client will display each tool, ask for
approval when required, print the raw MCP result, and continue receiving events
until the agent sends its final response. Type `/exit` to end the session.
