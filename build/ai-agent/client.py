#!/usr/bin/env python3
"""Human-friendly terminal client for the Kubernetes AI Agent WebSocket API."""

import argparse
import asyncio
import json
import os
from typing import Any

import websockets


def pretty(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


async def run(uri: str) -> None:
    print(f"Connected to {uri}")
    print("Enter a task. Type /exit to quit.\n")

    async with websockets.connect(uri, max_size=None) as websocket:
        while True:
            try:
                user_message = input("Task> ").strip()
            except EOFError:
                break

            if not user_message:
                continue
            if user_message.lower() in {"/exit", "exit", "quit"}:
                break

            await websocket.send(json.dumps({"message": user_message}))
            approval_tool = None

            while True:
                raw_event = await websocket.recv()
                if isinstance(raw_event, str) and raw_event.startswith("[Approval Required]"):
                    print()
                    print(raw_event)
                    tool_line = next(
                        (line for line in raw_event.splitlines() if line.startswith("[Tool] ")),
                        "[Tool] unknown",
                    )
                    tool = tool_line.removeprefix("[Tool] ").strip()
                    while True:
                        decision = input("Your decision [y/n]: ").strip().lower()
                        if decision in {"y", "yes"}:
                            await websocket.send("y")
                            break
                        if decision in {"n", "no"}:
                            await websocket.send("n")
                            break
                        print("Please enter y or n.")
                    continue
                try:
                    event = json.loads(raw_event)
                except json.JSONDecodeError:
                    print(raw_event)
                    continue

                event_type = event.get("type")

                if event_type == "approval_required":
                    tool = event.get("tool", "unknown")
                    approval_tool = tool
                    print(f"\n[Tool] {tool}")
                    arguments = event.get("arguments")
                    if arguments:
                        print("Arguments:")
                        print(pretty(arguments))
                    while True:
                        decision = input(f"Approve tool action '{tool}'? [y/n]: ").strip().lower()
                        if decision in {"y", "yes"}:
                            await websocket.send("y")
                            break
                        if decision in {"n", "no"}:
                            await websocket.send("n")
                            break
                        print("Please enter y or n.")
                    continue

                if event_type == "step_started":
                    tool = event.get("tool", "unknown")
                    if approval_tool != tool:
                        print(f"\n[Tool] {tool}")
                    approval_tool = None
                    continue

                if event_type in {"step_completed", "step_failed"}:
                    status = "Result" if event_type == "step_completed" else "Error"
                    print(f"[{status}]")
                    print(pretty(event.get("result")))
                    print("-" * 50)
                    continue

                if event_type == "final_response":
                    print("\n[Agent] " + str(event.get("response", "")))
                    print()
                    break

                if event_type == "approval_error":
                    print("[Approval] " + str(event.get("message", "Invalid approval response")))
                    continue

                if "error" in event:
                    print("[Error] " + str(event["error"]))
                    break

                print(pretty(event))

    print("\nSession ended.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Interactive Kubernetes AI Agent terminal client")
    parser.add_argument(
        "--url",
        default=os.getenv("AI_AGENT_WS_URL", "ws://localhost:8001/ws/chat"),
        help="Agent WebSocket URL (default: ws://localhost:8001/ws/chat)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(args.url))
    except KeyboardInterrupt:
        print("\nSession interrupted.")
    except websockets.exceptions.ConnectionClosed as exc:
        print(f"\nConnection closed: {exc}")


if __name__ == "__main__":
    main()
