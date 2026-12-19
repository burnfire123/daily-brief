"""Notion through its hosted MCP server (https://mcp.notion.com/mcp), signed in with OAuth as the
owner, since the workspace allows no integration token. The tokens live in data/notion-oauth.json."""
import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

BASE = "https://mcp.notion.com"
RESOURCE = f"{BASE}/mcp"
# Nothing listens there: after signing in, the browser shows an error page whose address holds the
# code, and the owner sends that address back with /notion.
REDIRECT_URI = "http://localhost:8976/notion-callback"


class NotionError(RuntimeError):
    pass


def _post(url: str, data: dict, headers: dict | None = None, form: bool = False) -> tuple[dict, dict]:
    body = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded" if form else "application/json",
        "Accept": "application/json, text/event-stream", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw, head = r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        raise NotionError(f"{url}: HTTP {e.code}: {e.read().decode()[:300]}") from None
    if not raw.strip():
        return {}, head
    if head.get("Content-Type", "").startswith("text/event-stream"):
        # One JSON-RPC answer per request: the last "data:" line holds it.
        raw = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")][-1]
    return json.loads(raw), head


class NotionAuth:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self, state: dict) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(state))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    @property
    def signed_in(self) -> bool:
        return "refresh_token" in self._load()

    def start(self) -> str:
        """Register a client if needed and return the address to sign in at."""
        state = self._load()
        if "client_id" not in state:
            client, _ = _post(f"{BASE}/register", {
                "client_name": "daily-brief", "redirect_uris": [REDIRECT_URI],
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none"})
            state["client_id"] = client["client_id"]
        state["verifier"] = secrets.token_urlsafe(48)
        state["state"] = secrets.token_urlsafe(16)
        self._save(state)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(state["verifier"].encode()).digest()).rstrip(b"=")
        return f"{BASE}/authorize?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": state["client_id"], "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge.decode(), "code_challenge_method": "S256",
            "state": state["state"], "resource": RESOURCE})

    def finish(self, redirected_url: str) -> None:
        """Take the address the browser ended on after signing in."""
        state = self._load()
        query = urllib.parse.parse_qs(urllib.parse.urlparse(redirected_url.strip()).query)
        if "error" in query:
            raise NotionError(f"Notion refused: {query['error'][0]}")
        if query.get("state", [""])[0] != state.get("state") or "code" not in query:
            raise NotionError("the address is not from the last sign-in link; start again")
        self._token(state, {"grant_type": "authorization_code", "code": query["code"][0],
                            "redirect_uri": REDIRECT_URI, "code_verifier": state.pop("verifier")})

    def access_token(self) -> str:
        state = self._load()
        if "refresh_token" not in state:
            raise NotionError("not signed in to Notion; send /notion in the chat")
        if state.get("expires_at", 0) < time.time() + 60:
            self._token(state, {"grant_type": "refresh_token", "refresh_token": state["refresh_token"]})
            state = self._load()
        return state["access_token"]

    def _token(self, state: dict, params: dict) -> None:
        token, _ = _post(f"{BASE}/token", {**params, "client_id": state["client_id"], "resource": RESOURCE},
                         form=True)
        state.pop("state", None)
        state["access_token"] = token["access_token"]
        state["refresh_token"] = token.get("refresh_token", state.get("refresh_token"))
        state["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        self._save(state)


class NotionMcp:
    """A minimal MCP client over streamable HTTP: initialize, then tools/list and tools/call."""

    def __init__(self, auth: NotionAuth):
        self.auth = auth
        self.session: str | None = None
        self.next_id = 1

    def _rpc(self, method: str, params: dict | None = None, notify: bool = False) -> dict:
        headers = {"Authorization": f"Bearer {self.auth.access_token()}"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            message["id"] = self.next_id
            self.next_id += 1
        answer, head = _post(RESOURCE, message, headers)
        self.session = head.get("Mcp-Session-Id") or head.get("mcp-session-id") or self.session
        if "error" in answer:
            raise NotionError(f"{method}: {answer['error'].get('message')}")
        return answer.get("result", {})

    def __enter__(self):
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "daily-brief", "version": "1"}})
        self._rpc("notifications/initialized", notify=True)
        return self

    def __exit__(self, *exc):
        pass

    def tools(self) -> list[dict]:
        return self._rpc("tools/list").get("tools", [])

    def call(self, name: str, arguments: dict) -> str:
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise NotionError(f"{name}: {text[:300]}")
        return text


@dataclass
class Todo:
    name: str
    status: str
    due: str | None  # ISO date or datetime
    url: str


def open_todos(mcp: NotionMcp, data_source: str) -> list[Todo]:
    """The rows of a to-do database (Notion's "To-do list" template: Task name, Status, Due date)
    whose Status is not in the complete group: those in progress first, then by due date."""
    text = mcp.call("notion-query-data-sources", {"data": {
        "mode": "rows", "data_source_url": data_source, "limit": 100,
        "filter_properties": ["Task name", "Status", "Due date"],
        "filter": {"type": "group", "operator": "and", "filters": [{
            "type": "property", "property": "Status", "propertyType": "status",
            "operator": "status_is_not", "value": {"type": "is_group", "value": "complete"}}]}}})
    todos = [Todo(r.get("Task name") or "(fără titlu)", r.get("Status") or "", r.get("date:Due date:start"), r["url"])
             for r in json.loads(text)["results"]]
    return sorted(todos, key=lambda t: (t.status != "In progress", t.due or "9999"))
