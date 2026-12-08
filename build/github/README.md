# Custom GitHub MCP Server

A learning-focused GitHub MCP server implemented in Python. It uses the GitHub REST API through `httpx`; it does not use or wrap GitHub's official MCP server.

## Tools

- `get_authenticated_user`
- `list_repositories`
- `get_repository`
- `list_issues`
- `create_issue`
- `list_pull_requests`
- `get_file_contents`
- `create_or_update_file`

## Run locally

Create a GitHub personal access token with only the repository permissions required by the tools you plan to use.

```bash
export GITHUB_TOKEN='github_pat_...'
pip install -r requirements.txt
python github_mcp_server.py
```

The server exposes Streamable HTTP at `http://localhost:8082/mcp`.

## Build

From the repository root:

```bash
docker build -t custom-github-mcp-server:dev ./build/github
```

## Security

- Keep the token in an environment variable or Kubernetes Secret.
- Use least-privilege token permissions. Read operations need repository metadata, contents, issues, and pull-request read access as appropriate. Creating issues and writing files require corresponding write permissions.
- The server does not implement its own user authentication. Keep the endpoint private and restrict network access.
- The file-write tool requires the existing file SHA when updating a file, which prevents accidental blind overwrites.
