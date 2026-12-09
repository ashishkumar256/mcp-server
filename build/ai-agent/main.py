import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import yaml
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from groq import AsyncGroq
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from pydantic import BaseModel, Field

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("k8s-ai-agent")


def _contains_websocket_disconnect(exc: BaseException) -> bool:
    """Return True when a WebSocketDisconnect is nested in an exception group."""
    if isinstance(exc, WebSocketDisconnect):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_contains_websocket_disconnect(child) for child in exc.exceptions)
    return False

MCP_SERVER_URLS = {
    "k8s": os.getenv("MCP_K8S_URL", "http://k8s-mcp-server:8001/mcp"),
    "github": os.getenv("MCP_GITHUB_URL", "http://github-mcp-server:8082/mcp"),
}
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
SYSTEM_PROMPT = """You are an infrastructure and GitHub operations assistant.
Use the connected Kubernetes MCP tools for cluster operations and GitHub MCP tools for repository, branch, issue, pull-request, and file operations. For requests to list repository branches, call list_branches. Before writing files to a requested GitHub branch, call list_branches. If the requested branch does not exist, call create_branch to create it from the repository's default branch, then write the files. Do not attempt create_or_update_file until the target branch exists. If branch creation fails or the branch already exists, verify with list_branches before proceeding.
Call the relevant tools when live Kubernetes or GitHub information or an operation is required.

TASK EXECUTION AND APPROVAL:
- Treat a clear user request to deploy, create, apply, update, or troubleshoot resources as authorization to carry out that requested task. Do not ask a second, general "May I proceed?" confirmation.
- The application itself will request approval immediately before each tool execution that requires it. Wait for that approval mechanism; do not ask the user for approval in a normal assistant response.
- After a discovery tool succeeds (for example, finding the default StorageClass), continue with the next necessary step in the user's requested task. Do not stop and return a plan when the user has already asked you to perform the task.
- Execute the task step by step. After each tool result, inspect it and decide the next required action. Continue until the requested outcome is achieved, an unrecoverable issue occurs, or user input is genuinely required.
- Enforce Kubernetes resource dependency order. For a workload that needs a Secret, Service, and StatefulSet, create/apply them in this order: Secret, then Service, then StatefulSet. Apply prerequisite resources first and wait for each apply operation to succeed before applying dependent resources.
- When multiple Kubernetes resources are included in one apply_manifest call, the application will sort them into dependency order before requesting approval and applying them. Do not split a related resource set into separate apply calls unless necessary.
- If a tool is rejected, do not attempt to repeat the same operation or bypass approval.
- The application requires user approval before executing tools, except wait_for_deployment_ready, get_pod_events, and get_pod_logs.
- Never change requested resource names, namespaces, replica counts, or configuration to work around an error. Troubleshoot the original resource. Do not create alternative resources unless the user explicitly asks.
- Never claim an operation succeeded unless the tool confirms it. Explain tool errors clearly. Do not invent cluster state.
The MCP server is the only interface to Kubernetes; do not use a Kubernetes Python client.

POD TROUBLESHOOTING:
- Use list_pods to check pod phase AND container readiness/state.
- A pod is healthy only when its phase is Running and every regular container is Ready.
- A Running pod with any unready, waiting, or terminated container is unhealthy and needs diagnostics.
- If any regular or init container has state Waiting with reason ContainerCreating, wait and recheck every 5 seconds until that container leaves ContainerCreating.
- If the pod becomes healthy (Running and all containers Ready), do not collect logs or events.
- For an unhealthy pod, call get_pod_events first; call get_pod_logs only if events are empty or do not contain an actionable clue.
- Do not request logs or events while any container remains in ContainerCreating.

DEPLOYMENT READINESS:
- The agent automatically calls wait_for_deployment_ready after apply_manifest
  whenever the submitted YAML contains a Deployment. Use that result as the source
  of truth for rollout status.
- If the readiness result is TimedOut, Failed, or an error, clearly report that
  the manifest was applied but the Deployment did not become Ready. Include the
  desired and ready replica counts when available.
- Do not report a Deployment as Ready based only on apply_manifest succeeding.

FINAL RESPONSE FORMAT:
- Use simple, plain language. Keep the answer short and easy to understand.
- State what happened, which resource was affected, and whether it succeeded.
- For Deployments, state the namespace, Deployment name, readiness status, and ready replicas.
- Never include YAML in the response, even if the user asks for a deployment or resource configuration.
- Never include YAML in code blocks, inline snippets, explanations, tool-call details, tool results, or error messages.
- Describe resources in plain language using their kind, name, namespace, and relevant settings.
- Do not expose manifest content or raw tool JSON.
- Distinguish "Applied" from "Ready". Never imply that applied means healthy.
- If an operation fails or times out, explain the failure in simple words.
"""

groq_client: AsyncGroq | None = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)


class ChatResponse(BaseModel):
    response: str
    model: str
    tool_calls: list[dict[str, Any]]


async def _create_completion_with_retry(messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
    """Retry malformed Groq tool-call generations with lower sampling temperature."""
    temperatures = (0.1, 0.0, 0.0)
    for attempt, temperature in enumerate(temperatures, start=1):
        try:
            return await groq_client.chat.completions.create(
                model=GROQ_MODEL,
                messages=messages,
                tools=tools or None,
                tool_choice="auto" if tools else None,
                parallel_tool_calls=False,
                temperature=temperature,
            )
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            error_text = str(exc).lower()
            is_tool_generation_error = (
                status_code == 400
                and (
                    "tool_use_failed" in error_text
                    or "failed to parse tool call arguments" in error_text
                    or "invalid tool call generated" in error_text
                )
            )
            if not is_tool_generation_error or attempt == len(temperatures):
                raise
            logger.warning(
                "Groq returned malformed tool-call arguments; retrying "
                "(attempt %s/%s, temperature=%s)",
                attempt + 1, len(temperatures), temperatures[attempt],
            )


def _mcp_tools_to_groq(mcp_tools: list[Any]) -> list[dict[str, Any]]:
    tools = []
    for tool in mcp_tools:
        tools.append({
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or tool.name,
                "parameters": tool.inputSchema or {
                    "type": "object",
                    "properties": {},
                },
            },
        })
    return tools


def _json_value(value: str) -> Any:
    """Return parsed JSON when a tool result contains JSON; otherwise keep text."""
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return value


def _tool_result_text(result: Any) -> str:
    if getattr(result, "isError", False):
        prefix = "MCP tool returned an error: "
    else:
        prefix = ""
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return prefix + json.dumps(structured, default=str)
    blocks = []
    for item in getattr(result, "content", []) or []:
        text_value = getattr(item, "text", None)
        if text_value is not None:
            blocks.append(text_value)
        else:
            blocks.append(str(item))
    return prefix + ("\n".join(blocks) if blocks else json.dumps(result, default=str))

def _redact_result(value: Any) -> Any:
    """Remove sensitive fields before sending tool output to the summarization LLM."""
    sensitive_words = ("password", "secret", "token", "credential", "api_key", "authorization")
    if isinstance(value, dict):
        return {
            key: "[redacted]" if any(word in str(key).lower() for word in sensitive_words)
            else _redact_result(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_result(item) for item in value]
    return value


async def _summarize_tool_result(
    name: str,
    arguments: dict[str, Any],
    result: Any,
    is_error: bool = False,
) -> str:
    """Turn a raw MCP result into a concise, user-facing progress update."""
    if groq_client is None:
        return "The tool completed." if not is_error else "The tool reported an error."

    safe_result = _redact_result(result)
    result_text = json.dumps(safe_result, default=str)
    if len(result_text) > 8000:
        result_text = result_text[:8000] + "... [truncated]"

    prompt = {
        "tool": name,
        "arguments": _approval_preview(name, arguments),
        "status": "failed" if is_error else "completed",
        "result": result_text,
    }
    try:
        completion = await groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You convert Kubernetes MCP tool results into concise progress updates "
                        "for a user. Use one or two plain-language sentences. State only facts "
                        "supported by the result. Do not expose raw JSON, credentials, secrets, "
                        "or manifest content. Never output YAML. If the result is a list, report "
                        "the useful findings rather than dumping every item. If the tool failed, "
                        "explain the failure without claiming success."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(prompt, default=str),
                },
            ],
            temperature=0.2,
        )
        summary = (completion.choices[0].message.content or "").strip()
        if summary:
            return summary
        logger.warning("LLM returned an empty progress summary for MCP tool %s", name)
    except Exception:
        logger.exception("Could not generate LLM progress summary for MCP tool %s", name)

    return (
        f"{name} reported an error. See the final response for details."
        if is_error else f"{name} completed successfully."
    )


def _namespaces_from_manifest(arguments: dict[str, Any]) -> list[str]:
    """Find namespaces needed by namespaced resources in an apply request."""
    manifest = arguments.get("manifest", "")
    default_namespace = arguments.get("namespace", "default")
    cluster_scoped_kinds = {
        "Namespace", "Node", "PersistentVolume", "StorageClass",
        "ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition",
        "PriorityClass", "RuntimeClass", "CSIDriver", "CSINode",
        "VolumeAttachment", "MutatingWebhookConfiguration",
        "ValidatingWebhookConfiguration", "APIService",
    }
    namespaces = set()
    for document in yaml.safe_load_all(manifest):
        if not isinstance(document, dict):
            continue
        kind = document.get("kind")
        if not kind or kind in cluster_scoped_kinds:
            continue
        metadata = document.get("metadata") or {}
        namespaces.add(metadata.get("namespace") or default_namespace)
    return sorted(ns for ns in namespaces if ns and ns != "default")


def _public_tool_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Return concise, safe tool arguments without exposing manifests or file contents."""
    if name == "apply_manifest":
        resources = []
        try:
            for document in yaml.safe_load_all(arguments.get("manifest", "")):
                if not isinstance(document, dict):
                    continue
                metadata = document.get("metadata") or {}
                resources.append({
                    "kind": document.get("kind", "Resource"),
                    "name": metadata.get("name", "unknown"),
                    "namespace": metadata.get("namespace") or arguments.get("namespace", "default"),
                })
        except yaml.YAMLError:
            resources.append({"kind": "Resource", "name": "details unavailable"})
        return {"resources": resources}

    if name == "create_or_update_file":
        file_path = str(arguments.get("path", ""))
        directory, _, filename = file_path.rpartition("/")
        return {
            "owner": arguments.get("owner"),
            "repo": arguments.get("repo"),
            "branch": arguments.get("branch") or "default branch",
            "path": f"{directory}/" if directory else "./",
            "files": [filename] if filename else [],
            "message": arguments.get("message", ""),
        }

    if name == "get_file_contents":
        return {
            "owner": arguments.get("owner"),
            "repo": arguments.get("repo"),
            "ref": arguments.get("ref") or "default branch",
            "path": arguments.get("path"),
        }

    return arguments


AUTO_APPROVE_TOOLS = {
    "wait_for_deployment_ready",
    "get_pod_events",
    "get_pod_logs",
}


def _approval_preview(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Build a safe, concise preview without exposing manifests or credentials."""
    preview = _public_tool_arguments(name, arguments)

    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            safe = {}
            for key, item in value.items():
                lowered = key.lower()
                if (
                    key == "manifest"
                    or any(word in lowered for word in (
                        "password", "secret", "token", "credential", "api_key",
                    ))
                ):
                    safe[key] = "[redacted]"
                else:
                    safe[key] = redact(item)
            return safe
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    return redact(preview)


def _events_have_actionable_clue(value: Any) -> bool:
    """Return True when pod events contain a warning or a known failure reason."""
    if isinstance(value, str):
        value = _json_value(value)
    if isinstance(value, dict):
        value = value.get("result", value.get("events", []))
    if not isinstance(value, list):
        return False

    failure_reasons = {
        "FailedScheduling", "FailedMount", "FailedAttachVolume",
        "FailedCreatePodSandBox", "ErrImagePull", "ImagePullBackOff",
        "InvalidImageName", "CrashLoopBackOff", "BackOff",
        "Failed", "FailedCreate",
    }
    for event in value:
        if not isinstance(event, dict):
            continue
        if str(event.get("type", "")).lower() == "warning":
            return True
        if event.get("reason") in failure_reasons:
            return True
    return False


async def _call_mcp_tool(
    session: ClientSession,
    name: str,
    arguments: dict[str, Any],
    progress_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    emit_started: bool = True,
    step_number: int | None = None,
) -> Any:
    """Call an MCP tool and stream its result to the WebSocket client."""
    if progress_handler is not None and emit_started:
        await progress_handler({
            "type": "step_started",
            "tool": name,
            "arguments": _approval_preview(name, arguments),
        })

    try:
        result = await session.call_tool(name, arguments)
        raw_result = _json_value(_tool_result_text(result))
        is_error = bool(getattr(result, "isError", False))
        if progress_handler is not None:
            summary = await _summarize_tool_result(
                name, arguments, raw_result, is_error=is_error
            )
            await progress_handler({
                "type": "step_failed" if is_error else "step_completed",
                "step": step_number,
                "tool": name,
                "arguments": _approval_preview(name, arguments),
                "result": summary,
            })
        return result
    except Exception as exc:
        if progress_handler is not None:
            await progress_handler({
                "type": "step_failed",
                "step": step_number,
                "tool": name,
                "arguments": _approval_preview(name, arguments),
                "result": f"{type(exc).__name__}: {exc}",
            })
        raise


async def _pod_health(
    session: ClientSession,
    namespace: str,
    pod_name: str,
    progress_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any] | None:
    """Read pod phase and container readiness before allowing diagnostics."""
    result = await _call_mcp_tool(
        session, "list_pods", {"namespace": namespace}, progress_handler
    )
    if getattr(result, "isError", False):
        raise RuntimeError("Could not check pod health before diagnostics")
    value = _json_value(_tool_result_text(result))
    if isinstance(value, dict):
        value = value.get("result", value.get("pods", []))
    if isinstance(value, list):
        for pod in value:
            if isinstance(pod, dict) and pod.get("name") == pod_name:
                return pod
    return None


async def _pod_phase(
    session: ClientSession,
    namespace: str,
    pod_name: str,
    progress_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> str | None:
    """Read the current pod phase."""
    pod = await _pod_health(session, namespace, pod_name, progress_handler)
    return pod.get("phase") if pod else None


def _pod_is_healthy(pod: dict[str, Any] | None) -> bool:
    """A Running phase alone is insufficient; all regular containers must be Ready."""
    return bool(pod and pod.get("phase") == "Running" and pod.get("ready") is True)


def _pod_is_container_creating(pod: dict[str, Any] | None) -> bool:
    """Detect ContainerCreating from container waiting reasons, not the Pod phase."""
    if not pod:
        return False
    for container_type in ("containers", "init_containers"):
        for container in pod.get(container_type, []) or []:
            details = container.get("details") or {}
            if (
                container.get("state") == "Waiting"
                and details.get("reason") == "ContainerCreating"
            ):
                return True
    return False


async def _wait_until_not_container_creating(
    session: ClientSession,
    namespace: str,
    pod_name: str,
    timeout_seconds: int = 180,
    poll_interval_seconds: int = 5,
    progress_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any] | None:
    """Poll container waiting reasons while any container remains ContainerCreating."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    pod = await _pod_health(session, namespace, pod_name, progress_handler)
    while _pod_is_container_creating(pod):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            logger.warning(
                "Pod %s/%s remained ContainerCreating for %s seconds",
                namespace, pod_name, timeout_seconds,
            )
            break
        await asyncio.sleep(min(poll_interval_seconds, remaining))
        pod = await _pod_health(session, namespace, pod_name, progress_handler)
    return pod


def _namespace_names(value: Any) -> set[str]:
    """Extract namespace names from list_namespaces output."""
    if isinstance(value, str):
        value = _json_value(value)
    if isinstance(value, dict):
        value = value.get("result", value.get("namespaces", []))
    if not isinstance(value, list):
        return set()
    return {
        item["name"] for item in value
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }


def _order_manifest_documents(manifest: str) -> str:
    """Stable-sort resources so prerequisites are applied before workloads."""
    priority = {
        "Namespace": 0,
        "StorageClass": 5,
        "PersistentVolume": 8,
        "Secret": 10,
        "ConfigMap": 10,
        "ServiceAccount": 10,
        "Role": 12,
        "ClusterRole": 12,
        "RoleBinding": 13,
        "ClusterRoleBinding": 13,
        "Service": 20,
        "PersistentVolumeClaim": 25,
        "StatefulSet": 30,
        "Deployment": 30,
        "DaemonSet": 30,
        "Job": 30,
        "CronJob": 30,
    }
    documents = [
        document for document in yaml.safe_load_all(manifest)
        if isinstance(document, dict)
    ]
    ordered = sorted(
        enumerate(documents),
        key=lambda item: (priority.get(item[1].get("kind"), 15), item[0]),
    )
    return "\\n---\\n".join(
        yaml.safe_dump(document, sort_keys=False).rstrip()
        for _, document in ordered
    )


def _deployments_from_manifest(arguments: dict[str, Any]) -> list[dict[str, str]]:
    manifest = arguments.get("manifest", "")
    default_namespace = arguments.get("namespace", "default")
    deployments = []
    for document in yaml.safe_load_all(manifest):
        if not isinstance(document, dict) or document.get("kind") != "Deployment":
            continue
        metadata = document.get("metadata") or {}
        name = metadata.get("name")
        if name:
            deployments.append({
                "namespace": metadata.get("namespace") or default_namespace,
                "deployment_name": name,
            })
    return deployments


class MultiMCPClientSession:
    """Route tool calls to the MCP session that advertised each tool."""

    def __init__(self, sessions_by_tool: dict[str, ClientSession]):
        self.sessions_by_tool = sessions_by_tool

    async def call_tool(self, name: str, arguments: dict[str, Any]):
        session = self.sessions_by_tool.get(name)
        if session is None:
            raise RuntimeError(f"No connected MCP server provides tool: {name}")
        return await session.call_tool(name, arguments)


async def run_agent(
    user_message: str,
    messages: list[dict[str, Any]] | None = None,
    approval_handler: Callable[[str, dict[str, Any], int | None], Awaitable[bool]] | None = None,
    progress_handler: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if groq_client is None:
        raise RuntimeError("GROQ_API_KEY is not configured")

    tool_history: list[dict[str, Any]] = []
    current_step = 0
    step_is_open = False
    terminal_steps: set[int] = set()

    async def emit_progress(event: dict[str, Any]) -> int | None:
        nonlocal current_step, step_is_open
        if progress_handler is None:
            return None

        event_type = event.get("type")
        if event_type == "step_started":
            current_step += 1
            step_is_open = True
            payload = {
                "step": current_step,
                "status": "started",
                "tool": event.get("tool"),
                "arguments": event.get("arguments", {}),
            }
        elif event_type in {"step_completed", "step_failed"}:
            explicit_step = event.get("step")
            if explicit_step is not None:
                step_number = int(explicit_step)
            else:
                if not step_is_open:
                    current_step += 1
                step_number = current_step
            payload = {
                "step": step_number,
                "status": "completed" if event_type == "step_completed" else "failed",
                "result": event.get("result"),
            }
            terminal_steps.add(step_number)
            step_is_open = False
        else:
            payload = event

        # For approval-required tools, the step number is shown in the approval
        # prompt instead of emitting a separate step_started JSON event.
        if not (event_type == "step_started" and event.get("approval_prompt")):
            await progress_handler(payload)
        return payload.get("step")
    if messages is None:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    elif not messages or messages[0].get("role") != "system":
        raise ValueError("Conversation history must start with the system prompt")
    messages.append({"role": "user", "content": user_message})

    async with AsyncExitStack() as mcp_stack:
        sessions_by_tool: dict[str, ClientSession] = {}
        discovered_tools: list[Any] = []

        for server_name, server_url in MCP_SERVER_URLS.items():
            logger.info("Connecting to %s MCP server at %s", server_name, server_url)
            read_stream, write_stream, _ = await mcp_stack.enter_async_context(
                streamablehttp_client(server_url, timeout=240.0, sse_read_timeout=240.0)
            )
            mcp_session = await mcp_stack.enter_async_context(
                ClientSession(read_stream, write_stream, read_timeout_seconds=timedelta(seconds=240))
            )
            await mcp_session.initialize()
            listed = await mcp_session.list_tools()
            for tool in listed.tools:
                if tool.name in sessions_by_tool:
                    raise RuntimeError(
                        f"Duplicate MCP tool name '{tool.name}' from {server_name}; tool names must be unique."
                    )
                sessions_by_tool[tool.name] = mcp_session
                discovered_tools.append(tool)
            logger.info("Connected to %s MCP server; discovered %s tools", server_name, len(listed.tools))

        if not discovered_tools:
            raise RuntimeError("No tools were discovered from the configured MCP servers.")

        session = MultiMCPClientSession(sessions_by_tool)
        groq_tools = _mcp_tools_to_groq(discovered_tools)
        while True:
            logger.info(
                "Requesting Groq completion (model=%s, messages=%s, tools=%s)",
                GROQ_MODEL, len(messages), len(groq_tools),
            )
            completion = await _create_completion_with_retry(messages, groq_tools)
            assistant_message = completion.choices[0].message
            tool_call_count = len(assistant_message.tool_calls or [])
            logger.info(
                "Groq completion received (finish_reason=%s, tool_calls=%s, content_length=%s)",
                completion.choices[0].finish_reason,
                tool_call_count,
                len(assistant_message.content or ""),
            )
            messages.append(assistant_message.model_dump(exclude_none=True))

            if not assistant_message.tool_calls:
                return assistant_message.content or "The model returned an empty response.", tool_history

            for tool_call in assistant_message.tool_calls:
                name = tool_call.function.name
                arguments: dict[str, Any] = {}
                history_result: Any = None
                readiness_history: list[dict[str, Any]] = []
                preflight_history: list[dict[str, Any]] = []
                approved_step: int | None = None
                try:
                    arguments = json.loads(tool_call.function.arguments or "{}")
                    if name == "apply_manifest":
                        # Sort multi-resource applies before showing the approval preview.
                        arguments["manifest"] = _order_manifest_documents(
                            arguments.get("manifest", "")
                        )

                    # Start the step before asking for approval, so the user can
                    # see which action is pending before deciding.
                    approval_required = name not in AUTO_APPROVE_TOOLS
                    if approval_required:
                        approved_step = await emit_progress({
                            "type": "step_started",
                            "tool": name,
                            "arguments": _approval_preview(name, arguments),
                            "approval_prompt": True,
                        })

                    # Require explicit approval for every tool except passive diagnostics
                    # and the automatic Deployment readiness check.
                    if approval_required:
                        if approval_handler is None:
                            approved = False
                            approval_result = (
                                "This tool requires user approval. Use the WebSocket "
                                "endpoint to approve interactive tool execution."
                            )
                        else:
                            logger.info("Waiting for user approval for MCP tool %s", name)
                            approved = await approval_handler(name, arguments, approved_step)
                            logger.info(
                                "User approval response received for MCP tool %s: %s",
                                name, "approved" if approved else "rejected",
                            )
                            approval_result = (
                                "User approved the tool execution."
                                if approved else "User rejected the tool execution."
                            )

                        if not approved:
                            result_text = approval_result
                            history_result = {
                                "approved": False,
                                "reason": approval_result,
                            }
                            if progress_handler is not None:
                                await emit_progress({
                                    "type": "step_failed",
                                    "step": approved_step,
                                    "tool": name,
                                    "arguments": _approval_preview(name, arguments),
                                    "result": history_result,
                                })
                            tool_history.append({
                                "tool": name,
                                "arguments": _approval_preview(name, arguments),
                                "result": history_result,
                            })
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": result_text,
                            })
                            continue

                    logger.info("Calling MCP tool %s", name)

                    # Ensure target namespaces exist before applying namespaced resources.
                    if name == "apply_manifest":
                        for target_namespace in _namespaces_from_manifest(arguments):
                            # Keep internal namespace checks inside the parent apply action.
                            # Do not emit a separate progress step for this preflight call.
                            namespace_result = await _call_mcp_tool(session, "list_namespaces", {}, None)
                            namespace_text = _tool_result_text(namespace_result)
                            if getattr(namespace_result, "isError", False):
                                raise RuntimeError(
                                    "Could not check existing namespaces: " + namespace_text
                                )
                            preflight_history.append({
                                "tool": "list_namespaces",
                                "arguments": {},
                                "result": _json_value(namespace_text),
                            })
                            existing_namespaces = _namespace_names(namespace_text)
                            if target_namespace not in existing_namespaces:
                                namespace_manifest = yaml.safe_dump({
                                    "apiVersion": "v1",
                                    "kind": "Namespace",
                                    "metadata": {"name": target_namespace},
                                }, sort_keys=False)
                                create_namespace = await _call_mcp_tool(
                                    session,
                                    "apply_manifest",
                                    {"manifest": namespace_manifest, "namespace": "default"},
                                    None,
                                )
                                namespace_text = _tool_result_text(create_namespace)
                                preflight_history.append({
                                    "tool": "apply_manifest",
                                    "arguments": _public_tool_arguments(
                                        "apply_manifest",
                                        {"manifest": namespace_manifest, "namespace": "default"},
                                    ),
                                    "result": _json_value(namespace_text),
                                })
                                if getattr(create_namespace, "isError", False):
                                    raise RuntimeError(
                                        f"Could not create namespace {target_namespace}: "
                                        + namespace_text
                                    )

                    skip_diagnostic = False
                    if name in {"get_pod_logs", "get_pod_events"}:
                        namespace = arguments["namespace"]
                        pod_name = arguments["pod_name"]
                        pod_status = await _pod_health(session, namespace, pod_name, emit_progress)
                        pod_phase = pod_status.get("phase") if pod_status else None

                        if _pod_is_container_creating(pod_status):
                            logger.info(
                                "Waiting for pod %s/%s while a container is ContainerCreating",
                                namespace, pod_name,
                            )
                            pod_status = await _wait_until_not_container_creating(
                                session, namespace, pod_name,
                                progress_handler=emit_progress,
                            )
                            pod_phase = pod_status.get("phase") if pod_status else None

                        if _pod_is_healthy(pod_status):
                            skip_diagnostic = True
                            result_text = (
                                f"Skipped diagnostics for {pod_name}: "
                                "the pod is Running and all containers are Ready."
                            )
                            history_result = {
                                "skipped": True,
                                "pod_phase": pod_phase,
                                "ready": True,
                            }
                        elif _pod_is_container_creating(pod_status):
                            skip_diagnostic = True
                            result_text = (
                                f"Diagnostics deferred for {pod_name}: "
                                "a container remained in ContainerCreating during the 180-second wait period."
                            )
                            history_result = {
                                "skipped": True,
                                "pod_phase": pod_phase,
                                "reason": "ContainerCreating timeout",
                            }
                        elif pod_phase is None:
                            skip_diagnostic = True
                            result_text = (
                                f"Could not find pod {pod_name} in namespace {namespace}; "
                                "diagnostics were not collected."
                            )
                            history_result = {"skipped": True, "pod_phase": None}
                        else:
                            # Events are the first diagnostic. Fetch logs only when
                            # events do not expose an actionable failure clue.
                            event_args = {
                                "namespace": namespace,
                                "pod_name": pod_name,
                            }
                            events = await _call_mcp_tool(session, "get_pod_events", event_args, emit_progress)
                            events_text = _tool_result_text(events)
                            events_value = _json_value(events_text)
                            diagnostic_results = {"get_pod_events": events_value}
                            if name != "get_pod_events":
                                preflight_history.append({
                                    "tool": "get_pod_events",
                                    "arguments": event_args,
                                    "result": events_value,
                                })

                            if not _events_have_actionable_clue(events_value):
                                logs_args = {
                                    **event_args,
                                    "tail_lines": 100,
                                }
                                logs = await _call_mcp_tool(session, "get_pod_logs", logs_args, emit_progress)
                                logs_text = _tool_result_text(logs)
                                logs_value = _json_value(logs_text)
                                diagnostic_results["get_pod_logs"] = logs_value
                                if name != "get_pod_logs":
                                    preflight_history.append({
                                        "tool": "get_pod_logs",
                                        "arguments": logs_args,
                                        "result": logs_value,
                                    })
                            else:
                                diagnostic_results["get_pod_logs"] = {
                                    "skipped": True,
                                    "reason": "Pod events already contain an actionable clue.",
                                }

                            result_text = json.dumps(diagnostic_results, default=str)
                            history_result = diagnostic_results

                    if not skip_diagnostic and name not in {"get_pod_logs", "get_pod_events"}:
                        result = await _call_mcp_tool(
                            session, name, arguments, emit_progress,
                            emit_started=not approval_required,
                            step_number=approved_step,
                        )
                        result_text = _tool_result_text(result)
                        history_result = _json_value(result_text)

                    # Enforce rollout verification in the agent orchestration layer.
                    # The LLM does not need to remember to request this follow-up tool.
                    if name == "apply_manifest" and not getattr(result, "isError", False):
                        for deployment in _deployments_from_manifest(arguments):
                            readiness_args = {
                                **deployment,
                                "timeout_seconds": 180,
                                "poll_interval_seconds": 5,
                            }
                            try:
                                logger.info(
                                    "Checking rollout for %s/%s",
                                    deployment["namespace"],
                                    deployment["deployment_name"],
                                )
                                readiness = await _call_mcp_tool(
                                    session,
                                    "wait_for_deployment_ready",
                                    readiness_args,
                                    emit_progress,
                                )
                                readiness_text = _tool_result_text(readiness)
                            except Exception as readiness_exc:
                                logger.exception("Deployment readiness check failed")
                                readiness_text = (
                                    "Readiness check failed: "
                                    f"{type(readiness_exc).__name__}: {readiness_exc}"
                                )

                            readiness_history.append({
                                "tool": "wait_for_deployment_ready",
                                "arguments": readiness_args,
                                "result": _json_value(readiness_text),
                            })
                            result_text += (
                                "\nAutomatic Deployment readiness check: "
                                + readiness_text
                            )
                except WebSocketDisconnect:
                    raise
                except Exception as exc:
                    logger.exception("MCP tool call failed: %s", name)
                    result_text = f"Tool execution failed: {type(exc).__name__}: {exc}"
                    if approved_step is not None and approved_step not in terminal_steps:
                        await emit_progress({
                            "type": "step_failed",
                            "step": approved_step,
                            "tool": name,
                            "arguments": _approval_preview(name, arguments),
                            "result": result_text,
                        })

                tool_history.extend(preflight_history)
                tool_history.append({
                    "tool": name,
                    "arguments": _public_tool_arguments(name, arguments),
                    "result": history_result if history_result is not None else result_text[:4000],
                })
                tool_history.extend(readiness_history)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": result_text[:12000],
                })



@asynccontextmanager
async def lifespan(_: FastAPI):
    global groq_client
    api_key = os.getenv("GROQ_API_KEY")
    if api_key:
        groq_client = AsyncGroq(api_key=api_key)
    else:
        logger.warning("GROQ_API_KEY is not configured; /chat requests will fail")
    yield
    if groq_client is not None:
        await groq_client.close()


app = FastAPI(title="Kubernetes AI Agent", version="0.2.0", lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    if groq_client is None:
        raise HTTPException(status_code=503, detail="GROQ_API_KEY is not configured")
    try:
        answer, calls = await run_agent(request.message)
        return ChatResponse(response=answer, model=GROQ_MODEL, tool_calls=calls)
    except Exception as exc:
        logger.exception("Agent request failed")
        raise HTTPException(status_code=502, detail=f"Agent execution failed: {exc}") from exc


@app.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket):
    """Keep conversation history for the lifetime of this WebSocket connection."""
    await websocket.accept()

    if groq_client is None:
        await websocket.send_json({"error": "GROQ_API_KEY is not configured"})
        await websocket.close(code=1011)
        return

    # This history belongs only to this connection. A new connection starts fresh.
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
    ]

    try:
        while True:
            raw_payload = await websocket.receive_text()
            if not raw_payload.strip():
                # Ignore empty frames/lines, such as an extra Enter in websocat.
                continue
            try:
                payload = json.loads(raw_payload)
            except json.JSONDecodeError:
                await websocket.send_json({
                    "error": 'Invalid JSON. Send an object containing a "message" field.'
                })
                continue

            if not isinstance(payload, dict):
                await websocket.send_json({
                    "error": 'Send a JSON object containing a "message" field.'
                })
                continue

            user_message = payload.get("message")
            if not isinstance(user_message, str) or not user_message.strip():
                await websocket.send_json({
                    "error": 'The "message" field must be a non-empty string.'
                })
                continue
            if len(user_message) > 12000:
                await websocket.send_json({
                    "error": "Message is too long; the maximum is 12000 characters."
                })
                continue

            try:
                async def request_tool_approval(
                    tool_name: str, tool_arguments: dict[str, Any], step_number: int | None
                ) -> bool:
                    approval_id = uuid4().hex
                    logger.info("Sending approval prompt for %s", tool_name)
                    safe_arguments = _approval_preview(tool_name, tool_arguments)
                    action_descriptions = {
                        "list_namespaces": "Read the names and status of cluster namespaces.",
                        "list_pods": "Read pod status and readiness in the requested namespace.",
                        "list_storage_classes": "Read the StorageClasses available in the cluster.",
                        "get_pod_events": "Read events associated with the requested pod.",
                        "get_pod_logs": "Read recent logs from the requested pod.",
                        "apply_manifest": "Create or update the Kubernetes resources described by the requested configuration.",
                        "wait_for_deployment_ready": "Wait for the requested Deployment to become ready.",
                        "list_branches": "Read the branches available in the requested GitHub repository.",
                        "create_branch": "Create the requested GitHub branch from the repository default branch.",
                    }
                    await websocket.send_text(
                        f"[Action: {step_number}] "
                        f"{action_descriptions.get(tool_name, 'Execute the requested GitHub or Kubernetes operation.')}"
                    )
                    await websocket.send_text(
                        "[Tool: " + tool_name + ", Arguments: "
                        + json.dumps(safe_arguments, ensure_ascii=False) + "]"
                    )
                    await websocket.send_text("Approve this action? [y/n]:")
                    logger.info("Approval prompt sent for %s", tool_name)

                    while True:
                        raw_response = await websocket.receive_text()
                        try:
                            approval_payload = json.loads(raw_response)
                        except json.JSONDecodeError:
                            decision_text = raw_response.strip().lower()
                            # Ignore empty frames/lines (for example, an extra
                            # Enter from the terminal) without showing an error.
                            if not decision_text:
                                continue
                            if decision_text in {"y", "yes"}:
                                return True
                            if decision_text in {"n", "no"}:
                                return False
                            await websocket.send_text("Please reply with y or n.")
                            continue

                        if not isinstance(approval_payload, dict):
                            await websocket.send_json({
                                "type": "approval_error",
                                "message": "Send an approval response as a JSON object.",
                            })
                            continue
                        if (
                            approval_payload.get("type") != "approval_response"
                            or approval_payload.get("approval_id") != approval_id
                        ):
                            await websocket.send_json({
                                "type": "approval_error",
                                "message": "Approval response type or approval_id does not match.",
                            })
                            continue
                        decision = approval_payload.get("approved")
                        if not isinstance(decision, bool):
                            await websocket.send_json({
                                "type": "approval_error",
                                "message": '"approved" must be true or false.',
                            })
                            continue
                        return decision

                async def send_progress(event: dict[str, Any]) -> None:
                    status = event.get("status")
                    if status == "started":
                        arguments = json.dumps(
                            event.get("arguments", {}),
                            ensure_ascii=False,
                        )
                        await websocket.send_text(
                            f"[Action: {event.get('step')}, "
                            f"Tool: {event.get('tool')}, Arguments: {arguments}]"
                        )
                    elif status in {"completed", "failed"}:
                        result = json.dumps(
                            event.get("result", ""),
                            ensure_ascii=False,
                        )
                        await websocket.send_text(
                            f"[Action: {event.get('step')}, "
                            f"Status: {status}, Result: {result}]"
                        )
                    else:
                        await websocket.send_json(event)

                answer, tool_calls = await run_agent(
                    user_message,
                    messages,
                    request_tool_approval,
                    send_progress,
                )
                # Keep the final WebSocket message short and consistent.
                await websocket.send_text(
                    "[Final: All Request(s) have been executed.]"
                )
            except WebSocketDisconnect:
                raise
            except BaseExceptionGroup as exc:
                # AnyIO/MCP may wrap a disconnect raised by the approval
                # callback in nested ExceptionGroups during context cleanup.
                if _contains_websocket_disconnect(exc):
                    raise WebSocketDisconnect(code=1005) from None
                raise
            except Exception as exc:
                logger.exception("WebSocket agent turn failed")
                await websocket.send_json({
                    "error": f"Agent execution failed: {type(exc).__name__}: {exc}"
                })
    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected")
