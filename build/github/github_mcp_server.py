import base64
import os
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_API = os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")
PORT = int(os.getenv("PORT", "8082"))

mcp = FastMCP(
    "Custom GitHub MCP Server",
    host="0.0.0.0",
    port=PORT,
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=[
            "github-mcp-server", "github-mcp-server:*",
            "github-mcp-server.ai", "github-mcp-server.ai:*",
            "github-mcp-server.ai.svc", "github-mcp-server.ai.svc:*",
            "github-mcp-server.ai.svc.cluster.local",
            "github-mcp-server.ai.svc.cluster.local:*",
            "localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*",
        ]
    ),
)

client = httpx.AsyncClient(
    base_url=GITHUB_API,
    headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
    },
    timeout=30.0,
)


async def github_request(method: str, path: str, **kwargs: Any) -> Any:
    response = await client.request(method, path, **kwargs)
    response.raise_for_status()
    if response.status_code == 204:
        return {"success": True}
    return response.json()


@mcp.tool()
async def get_authenticated_user() -> dict:
    """Get the GitHub account associated with the configured token."""
    data = await github_request("GET", "/user")
    return {key: data.get(key) for key in ("login", "name", "html_url", "type")}


@mcp.tool()
async def list_repositories(per_page: int = 30, page: int = 1, visibility: str = "all") -> list[dict]:
    """List repositories accessible to the authenticated GitHub user."""
    data = await github_request(
        "GET", "/user/repos",
        params={"per_page": min(max(per_page, 1), 100), "page": max(page, 1),
                "visibility": visibility, "sort": "updated"},
    )
    return [
        {"full_name": item["full_name"], "private": item["private"],
         "description": item.get("description"), "default_branch": item["default_branch"],
         "html_url": item["html_url"]}
        for item in data
    ]


@mcp.tool()
async def list_branches(
    owner: str, repo: str, per_page: int = 100, page: int = 1
) -> list[dict]:
    """List branches in a GitHub repository, including each branch's latest commit SHA."""
    data = await github_request(
        "GET", f"/repos/{owner}/{repo}/branches",
        params={"per_page": min(max(per_page, 1), 100), "page": max(page, 1)},
    )
    return [
        {
            "name": item["name"],
            "protected": item["protected"],
            "commit_sha": item["commit"]["sha"],
        }
        for item in data
    ]


@mcp.tool()
async def create_branch(
    owner: str, repo: str, branch: str, source_branch: str = ""
) -> dict:
    """Create a repository branch from a source branch, defaulting to the repository's default branch."""
    if not branch or branch == source_branch:
        return {"error": "A new branch name different from the source branch is required."}

    repository = await github_request("GET", f"/repos/{owner}/{repo}")
    default_branch = repository["default_branch"]
    source = source_branch or default_branch

    try:
        source_ref = await github_request(
            "GET",
            f"/repos/{owner}/{repo}/git/ref/heads/{quote(source, safe='')}",
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return {"error": f"Source branch '{source}' does not exist; no branch was created."}
        raise

    source_sha = source_ref["object"]["sha"]
    try:
        created = await github_request(
            "POST",
            f"/repos/{owner}/{repo}/git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": source_sha},
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 422:
            return {
                "created": False,
                "branch": branch,
                "source_branch": source,
                "message": "The branch may already exist or the branch name is invalid. Check list_branches before continuing.",
            }
        raise

    return {
        "created": True,
        "branch": created["ref"].removeprefix("refs/heads/"),
        "source_branch": source,
        "source_commit": source_sha,
    }


@mcp.tool()
async def get_repository(owner: str, repo: str) -> dict:
    """Get details for a repository by owner and repository name."""
    data = await github_request("GET", f"/repos/{owner}/{repo}")
    return {
        "full_name": data["full_name"], "description": data.get("description"),
        "private": data["private"], "default_branch": data["default_branch"],
        "html_url": data["html_url"], "archived": data["archived"],
        "open_issues_count": data["open_issues_count"],
    }


@mcp.tool()
async def list_issues(owner: str, repo: str, state: str = "open", per_page: int = 30) -> list[dict]:
    """List repository issues. Pull requests are excluded from the returned list."""
    data = await github_request(
        "GET", f"/repos/{owner}/{repo}/issues",
        params={"state": state, "per_page": min(max(per_page, 1), 100)},
    )
    return [
        {"number": item["number"], "title": item["title"], "state": item["state"],
         "user": item["user"]["login"], "html_url": item["html_url"]}
        for item in data if "pull_request" not in item
    ]


@mcp.tool()
async def create_issue(owner: str, repo: str, title: str, body: str = "") -> dict:
    """Create an issue in a repository. Requires a token with issue-write permission."""
    data = await github_request(
        "POST", f"/repos/{owner}/{repo}/issues",
        json={"title": title, "body": body},
    )
    return {"number": data["number"], "title": data["title"], "html_url": data["html_url"]}


@mcp.tool()
async def list_pull_requests(owner: str, repo: str, state: str = "open", per_page: int = 30) -> list[dict]:
    """List pull requests in a repository."""
    data = await github_request(
        "GET", f"/repos/{owner}/{repo}/pulls",
        params={"state": state, "per_page": min(max(per_page, 1), 100)},
    )
    return [
        {"number": item["number"], "title": item["title"], "state": item["state"],
         "user": item["user"]["login"], "head": item["head"]["ref"],
         "base": item["base"]["ref"], "html_url": item["html_url"]}
        for item in data
    ]


@mcp.tool()
async def get_file_contents(owner: str, repo: str, path: str, ref: str = "") -> dict:
    """Read a file from a repository. Returns decoded text and file metadata."""
    params = {"ref": ref} if ref else {}
    data = await github_request("GET", f"/repos/{owner}/{repo}/contents/{path}", params=params)
    if data.get("type") != "file":
        return {"error": "The requested path is not a file."}
    if data.get("encoding") != "base64":
        return {"error": "GitHub did not return base64 file content."}
    decoded = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    return {"path": data["path"], "sha": data["sha"], "size": data["size"],
            "html_url": data["html_url"], "content": decoded}


@mcp.tool()
async def create_or_update_file(
    owner: str, repo: str, path: str, content: str, message: str,
    branch: str = "", sha: str = "",
) -> dict:
    """Create or update a repository file. Supply the existing file SHA when updating."""
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    payload = {"message": message, "content": encoded}
    if branch:
        payload["branch"] = branch
    if sha:
        payload["sha"] = sha
    data = await github_request("PUT", f"/repos/{owner}/{repo}/contents/{path}", json=payload)
    return {
        "path": data["content"]["path"],
        "commit": data["commit"]["sha"],
        "html_url": data["content"]["html_url"],
    }


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
