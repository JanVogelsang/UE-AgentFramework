import asyncio
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

import httpx
from httpx_sse import EventSource

try:
    from bridge import video_capture
except ImportError:
    import video_capture

PROFILE_DIR = Path(__file__).resolve().parent.parent / "profiles"
UE_MCP_PROTOCOL_VERSION = "2025-11-25"

META_TOOL_NAMES = frozenset({
    "call_tool",
    "describe_tools",
    "describe_toolsets",
    "list_toolsets",
})

DROPPED_UPSTREAM_NOTIFICATIONS = frozenset({
    "notifications/tools/list_changed",
    "notifications/resources/list_changed",
})

STATIC_META_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "call_tool",
        "description": "Call a tool by name. Provide toolset_name to call a toolset tool, or omit it to call a top-level MCP tool. Use list_toolsets, describe_toolsets, and describe_tools to discover available tools and their input schemas.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "toolset_name": {
                    "type": "string",
                    "description": "Optional. Name of the toolset containing the tool. Omit to call a top-level MCP tool. Use list_toolsets to discover toolset names.",
                },
                "tool_name": {
                    "type": "string",
                    "description": "For a toolset tool named Toolset.Tool, pass toolset_name=Toolset and tool_name=Tool. For a top-level tool, use its complete name and omit toolset_name. Use describe_toolsets for tool names and describe_tools for input schemas.",
                },
                "arguments": {
                    "type": "object",
                    "description": "Arguments to pass to the tool. Must match the tool's input schema. Defaults to an empty object.",
                },
            },
            "required": ["tool_name"],
        },
    },
    {
        "name": "describe_tools",
        "description": 'Get complete schemas for the listed tools. Use ToolsetName.ToolName for toolset tools, or a bare name for a top-level MCP tool. Returns {"tools": {name: descriptor}, "errors": {name: message}}.',
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_names": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                }
            },
            "required": ["tool_names"],
        },
    },
    {
        "name": "describe_toolsets",
        "description": 'Get detailed information about one or more toolsets, including tool names and descriptions. Schemas are omitted by default. Set include_schemas to true to include input and output schemas, or use describe_tools for individual tools. Returns {"toolsets": {name: schema}, "errors": {name: message}}.',
        "inputSchema": {
            "type": "object",
            "properties": {
                "toolset_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Names of the toolsets to describe. Use list_toolsets to see available names.",
                },
                "include_schemas": {
                    "type": "boolean",
                    "description": "Include input and output schemas. Defaults to false.",
                },
            },
            "required": ["toolset_names"],
        },
    },
    {
        "name": "list_toolsets",
        "description": "List all available toolsets and any top-level MCP tools with names and descriptions.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


def load_profile(client_name: str = "") -> Dict[str, Any]:
    profile_name = os.environ.get("BRIDGE_PROFILE")
    if profile_name:
        path = PROFILE_DIR / f"{profile_name}.json"
        if path.exists():
            with open(path, encoding="utf-8") as f:
                return json.load(f)

    if client_name:
        path = PROFILE_DIR / f"{client_name.lower()}.json"
        if path.exists():
            with open(path, encoding="utf-8") as f:
                return json.load(f)

    path = PROFILE_DIR / "default.json"
    if path.exists():
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    return {}


def resolve_mcp_url(profile: Dict[str, Any]) -> str:
    explicit_url = os.environ.get("UE_MCP_URL")
    if explicit_url:
        return explicit_url
    port = os.environ.get("UE_MCP_PORT") or os.environ.get("BRIDGE_HTTP_PORT") or profile.get("ue_native_mcp_port", 8000)
    return f"http://127.0.0.1:{int(port)}/mcp"


class UE59StreamableHttpClient:
    """Client for Unreal Engine 5.9's built-in ModelContextProtocol Streamable HTTP server (/mcp)."""

    def __init__(
        self,
        url: str,
        protocol_version: str = UE_MCP_PROTOCOL_VERSION,
        on_notification: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> None:
        self.url = url
        self.session_id: Optional[str] = None
        self._initialized: bool = False
        self.requested_version: str = protocol_version or UE_MCP_PROTOCOL_VERSION
        self.negotiated_version: str = self.requested_version
        self.server_instructions: Optional[str] = None
        self.server_info: Optional[Dict[str, Any]] = None
        self.server_capabilities: Optional[Dict[str, Any]] = None
        self._on_notification = on_notification
        self._req_id: int = 0
        self._lock = asyncio.Lock()
        self._client: Optional[httpx.AsyncClient] = None

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient()
        return self._client

    def _reset_session(self) -> None:
        self.session_id = None
        self._initialized = False
        self.server_instructions = None
        self.server_info = None
        self.server_capabilities = None

    def _headers(self, include_session: bool = True) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if include_session:
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            if self._initialized or self.session_id:
                headers["MCP-Protocol-Version"] = self.negotiated_version
        return headers

    async def ensure_session(self) -> bool:
        if self._initialized:
            return True
        async with self._lock:
            if self._initialized:
                return True
            return await self._initialize_unlocked()

    async def _read_rpc_response(
        self,
        resp: httpx.Response,
        req_id: Any = None,
    ) -> Dict[str, Any]:
        if resp.status_code in (202, 204):
            await resp.aread()
            return {}

        content_type = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type and resp.status_code < 400:
            final_frame: Optional[Dict[str, Any]] = None
            async for sse in EventSource(resp).aiter_sse():
                raw_data = sse.data.strip() if sse.data else ""
                if not raw_data or raw_data == "[DONE]":
                    continue
                try:
                    frame = json.loads(raw_data)
                except json.JSONDecodeError as e:
                    print(f"Skipping malformed SSE JSON frame from UE 5.9 MCP: {e}", file=sys.stderr)
                    continue
                if not isinstance(frame, dict):
                    continue
                if "method" in frame and "id" not in frame:
                    if self._on_notification is not None:
                        await self._on_notification(frame)
                else:
                    final_frame = frame

            if final_frame is not None:
                return final_frame
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32603,
                    "message": "SSE stream closed without a final JSON-RPC response.",
                },
            }

        raw_body = await resp.aread()
        if not raw_body.strip():
            if resp.status_code >= 400:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": f"HTTP {resp.status_code} from UE 5.9 MCP Server.",
                    },
                }
            return {}

        try:
            data = json.loads(raw_body)
        except json.JSONDecodeError:
            snippet = raw_body.decode("utf-8", errors="replace")[:300]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32700,
                    "message": f"Invalid JSON response (HTTP {resp.status_code}): {snippet}",
                },
            }

        if isinstance(data, dict):
            if resp.status_code >= 400 and "error" not in data and "result" not in data:
                snippet = raw_body.decode("utf-8", errors="replace")[:300]
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": f"HTTP {resp.status_code}: {snippet}",
                    },
                }
            return data

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32603,
                "message": f"Unexpected JSON response type ({type(data).__name__}).",
            },
        }

    async def _initialize_unlocked(self) -> bool:
        init_req_id = self._next_id()
        init_payload = {
            "jsonrpc": "2.0",
            "id": init_req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": self.requested_version,
                "capabilities": {},
                "clientInfo": {
                    "name": "UnrealEngine-Bridge",
                    "version": "2.0.0",
                },
            },
        }
        try:
            client = self._get_client()
            async with client.stream(
                "POST",
                self.url,
                json=init_payload,
                headers=self._headers(include_session=False),
                timeout=2.0,
            ) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    self._reset_session()
                    return False

                session_id = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                data = await self._read_rpc_response(resp, req_id=init_req_id)

            if "error" in data or not isinstance(data.get("result"), dict):
                self._reset_session()
                return False

            result = data["result"]
            self.negotiated_version = result.get("protocolVersion") or self.requested_version
            instructions = result.get("instructions")
            self.server_instructions = instructions if isinstance(instructions, str) and instructions else None
            server_info = result.get("serverInfo")
            self.server_info = server_info if isinstance(server_info, dict) else None
            capabilities = result.get("capabilities")
            self.server_capabilities = capabilities if isinstance(capabilities, dict) else None
            self.session_id = session_id or None
            self._initialized = True

            notif_payload = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_resp = await client.post(
                self.url,
                json=notif_payload,
                headers=self._headers(include_session=True),
                timeout=2.0,
            )
            if notif_resp.status_code >= 400:
                print(
                    f"UE 5.9 MCP rejected notifications/initialized (HTTP {notif_resp.status_code}).",
                    file=sys.stderr,
                )
                self._reset_session()
                return False

            return True
        except Exception:
            self._reset_session()
            return False

    async def request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Union[float, httpx.Timeout] = 60.0,
        on_request_id: Optional[Callable[[int], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        if not await self.ensure_session():
            return None

        client = self._get_client()
        for attempt in range(2):
            req_id = self._next_id()
            if on_request_id is not None:
                on_request_id(req_id)
            payload: Dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
            }
            if params is not None:
                payload["params"] = params

            try:
                async with client.stream(
                    "POST",
                    self.url,
                    json=payload,
                    headers=self._headers(include_session=True),
                    timeout=timeout,
                ) as resp:
                    if resp.status_code == 404:
                        await resp.aread()
                        self._reset_session()
                        if attempt == 0 and await self.ensure_session():
                            continue
                        return None

                    return await self._read_rpc_response(resp, req_id=req_id)
            except (httpx.ConnectError, httpx.RemoteProtocolError):
                self._reset_session()
                return None
            except httpx.TimeoutException:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32001,
                        "message": f"Request '{method}' timed out after {timeout}s.",
                    },
                }
            except Exception as e:
                print(f"Error calling UE 5.9 MCP ({method}): {e}", file=sys.stderr)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": f"Bridge transport error calling '{method}': {e}",
                    },
                }
        return None

    async def notify(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 5.0,
    ) -> bool:
        if not await self.ensure_session():
            return False

        payload: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
        }
        if params is not None:
            payload["params"] = params

        client = self._get_client()
        try:
            resp = await client.post(
                self.url,
                json=payload,
                headers=self._headers(include_session=True),
                timeout=timeout,
            )
            if resp.status_code == 404:
                self._reset_session()
                return False
            return resp.status_code < 400
        except Exception as e:
            print(f"Error sending notification '{method}' to UE 5.9 MCP: {e}", file=sys.stderr)
            return False

    async def close(self) -> None:
        client = self._client
        session_id = self.session_id
        if client is not None and not client.is_closed:
            if session_id:
                try:
                    await client.delete(
                        self.url,
                        headers=self._headers(include_session=True),
                        timeout=2.0,
                    )
                except Exception:
                    pass
            try:
                await client.aclose()
            except Exception:
                pass
        self._client = None
        self._reset_session()


def get_static_tools(profile: Dict[str, Any]) -> List[Dict[str, Any]]:
    disabled_tools = set(profile.get("disabled_tools", []))
    tool_overrides = profile.get("tool_overrides", {})

    final_tools: List[Dict[str, Any]] = []
    for t in (*STATIC_META_TOOLS, *video_capture.BRIDGE_TOOLS):
        name = t["name"]
        if name in disabled_tools:
            continue
        tool_copy = copy.deepcopy(t)
        if isinstance(tool_overrides, dict) and name in tool_overrides and isinstance(tool_overrides[name], dict):
            tool_copy.update(copy.deepcopy(tool_overrides[name]))
        final_tools.append(tool_copy)

    return sorted(final_tools, key=lambda x: x["name"])


def _is_unknown_tool_error(err: Any, expected_tool: Optional[str] = None) -> bool:
    if not isinstance(err, dict):
        return False
    msg = str(err.get("message", "")).strip().lower()
    if not msg.startswith("unknown tool"):
        return False
    if expected_tool is not None and ":" in msg:
        return expected_tool.lower() in msg
    return True


def _format_top_level_tools_lines(tools: List[Dict[str, Any]]) -> List[str]:
    lines: List[str] = []
    for t in sorted(tools, key=lambda x: x["name"]):
        desc = str(t.get("description", "")).strip().splitlines()
        first_line = desc[0].strip() if desc else ""
        if first_line:
            lines.append(f"- {t['name']}: {first_line}")
        else:
            lines.append(f"- {t['name']}")
    return lines


def _write_stdout(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload), flush=True)


async def _forward_notification(notif: Dict[str, Any]) -> None:
    if notif.get("method") in DROPPED_UPSTREAM_NOTIFICATIONS:
        return
    _write_stdout(notif)


def sanitize_tool_result(result_obj: Any, profile: Dict[str, Any]) -> Any:
    if not isinstance(result_obj, dict):
        return result_obj
    content = result_obj.get("content")
    if not isinstance(content, list):
        return result_obj

    strip_images = profile.get("image_support", True) is False
    strip_video_links = not bool(profile.get("video_support", False))
    if not strip_images and not strip_video_links:
        return result_obj

    filtered_content: List[Any] = []
    changed = False
    for item in content:
        if strip_images and isinstance(item, dict) and item.get("type") == "image":
            changed = True
            mime = item.get("mimeType", "image")
            filtered_content.append(
                {
                    "type": "text",
                    "text": f"[Image omitted: client profile has image_support=false ({mime})]",
                }
            )
        elif (
            strip_video_links
            and isinstance(item, dict)
            and item.get("type") == "resource_link"
            and str(item.get("mimeType", "")).lower().startswith("video/")
        ):
            changed = True
            uri = item.get("uri", "")
            mime = item.get("mimeType", "video")
            filtered_content.append(
                {
                    "type": "text",
                    "text": f"[Video resource_link omitted: client profile has video_support=false ({mime}): {uri}]",
                }
            )
        else:
            filtered_content.append(item)

    if not changed:
        return result_obj
    updated = dict(result_obj)
    updated["content"] = filtered_content
    return updated


async def _request_paginated(
    ue_client: UE59StreamableHttpClient,
    method: str,
    list_key: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
    max_pages: int = 50,
) -> Dict[str, Any]:
    """Fetch one page if cursor is explicitly requested, or collect all pages across nextCursor."""
    req_params = dict(params or {})
    if req_params.get("cursor"):
        resp = await ue_client.request(method, req_params, timeout=timeout)
        if resp is None:
            return {"_offline": True}
        if "error" in resp:
            return {"error": resp["error"]}
        return {"result": resp.get("result", {list_key: []})}

    items: List[Any] = []
    seen_cursors = set()
    cursor: Optional[str] = None

    for _ in range(max_pages):
        page_params = {"cursor": cursor} if cursor else {}
        resp = await ue_client.request(method, page_params, timeout=timeout)
        if resp is None:
            return {"_offline": True}
        if "error" in resp:
            err = resp["error"]
            if isinstance(err, dict) and err.get("code") == -32001:
                return {"_offline": True, "error": err}
            return {"error": err}

        result = resp.get("result")
        if not isinstance(result, dict):
            return {"error": {"code": -32603, "message": f"Malformed {method} result from UE 5.9 MCP."}}

        page_items = result.get(list_key, [])
        if isinstance(page_items, list):
            items.extend(page_items)

        next_cursor = result.get("nextCursor")
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return {"result": {list_key: items}}


async def _handle_tools_call(
    msg_id: Any,
    params: Dict[str, Any],
    ue_client: UE59StreamableHttpClient,
    profile: Dict[str, Any],
    mcp_url: str,
    active_request_ids: Dict[Any, int],
    pending_requests: set[Any],
    pending_cancellations: Dict[Any, Dict[str, Any]],
    bridge_cancel_events: Optional[Dict[Any, asyncio.Event]] = None,
) -> None:
    name = params.get("name", "")
    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    disabled_tools = set(profile.get("disabled_tools", []))

    def _error_result(text: str) -> Dict[str, Any]:
        return {
            "content": [{"type": "text", "text": text}],
            "isError": True,
        }

    async def _dispatch_upstream_call(
        upstream_name: str,
        upstream_args: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        call_params: Dict[str, Any] = {"name": upstream_name, "arguments": upstream_args}
        if isinstance(params.get("_meta"), dict):
            call_params["_meta"] = params["_meta"]

        cancel_tasks: List[asyncio.Task[Any]] = []

        def _record_upstream_id(upstream_id: int) -> None:
            if msg_id is None:
                return
            active_request_ids[msg_id] = upstream_id
            queued_cancel = pending_cancellations.pop(msg_id, None)
            if queued_cancel is not None:
                cancel_payload = dict(queued_cancel)
                cancel_payload["requestId"] = upstream_id
                cancel_tasks.append(
                    asyncio.create_task(ue_client.notify("notifications/cancelled", cancel_payload))
                )

        mcp_resp = await ue_client.request(
            "tools/call",
            call_params,
            timeout=httpx.Timeout(30.0, read=None),
            on_request_id=_record_upstream_id,
        )
        if cancel_tasks:
            await asyncio.gather(*cancel_tasks, return_exceptions=True)
        return mcp_resp

    def _format_upstream_response(
        call_name: str,
        mcp_resp: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        if mcp_resp is None:
            return _error_result(f"Unreal Engine 5.9 MCP Server ({mcp_url}) is not connected.")
        if "error" in mcp_resp:
            err = mcp_resp["error"]
            err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            return _error_result(f"MCP Error calling '{call_name}': {err_msg}")
        return sanitize_tool_result(
            mcp_resp.get("result", {"content": [], "isError": False}),
            profile,
        )

    try:
        bridge_tool_name: Optional[str] = None
        bridge_args: Dict[str, Any] = {}
        if name in video_capture.BRIDGE_TOOL_NAMES:
            bridge_tool_name = name
            bridge_args = args
        elif (
            name == "call_tool"
            and not args.get("toolset_name")
            and isinstance(args.get("tool_name"), str)
            and args["tool_name"] in video_capture.BRIDGE_TOOL_NAMES
        ):
            bridge_tool_name = args["tool_name"]
            bridge_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}

        if name in disabled_tools:
            result_obj = _error_result(f"Tool '{name}' is disabled by client profile.")
        elif name == "call_tool" and (
            (isinstance(args.get("tool_name"), str) and args["tool_name"] in disabled_tools)
            or (
                isinstance(args.get("toolset_name"), str)
                and args["toolset_name"]
                and isinstance(args.get("tool_name"), str)
                and f"{args['toolset_name']}.{args['tool_name']}" in disabled_tools
            )
        ):
            target_tool = args["tool_name"]
            target_toolset = args.get("toolset_name") or ""
            full_target = f"{target_toolset}.{target_tool}" if target_toolset else target_tool
            result_obj = _error_result(f"Tool '{full_target}' is disabled by client profile.")
        elif bridge_tool_name is not None:
            cancel_event = asyncio.Event()
            if msg_id is not None and bridge_cancel_events is not None:
                bridge_cancel_events[msg_id] = cancel_event
                if msg_id in pending_cancellations:
                    pending_cancellations.pop(msg_id, None)
                    cancel_event.set()
            paged_native = await _request_paginated(ue_client, "tools/list", "tools", timeout=5.0)
            native_tools: List[str] = []
            if "result" in paged_native:
                native_tools = [
                    t["name"]
                    for t in paged_native.get("result", {}).get("tools", [])
                    if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]
                ]
            raw_bridge_res = await video_capture.handle_bridge_tool(
                bridge_tool_name,
                bridge_args,
                ue_client,
                profile,
                native_tools=native_tools,
                cancel_event=cancel_event,
            )
            result_obj = sanitize_tool_result(raw_bridge_res, profile)
        else:
            mcp_resp = await _dispatch_upstream_call(name, args)

            if mcp_resp is None:
                result_obj = _error_result(f"Unreal Engine 5.9 MCP Server ({mcp_url}) is not connected.")
            elif "error" in mcp_resp:
                err = mcp_resp["error"]
                if name == "list_toolsets" and _is_unknown_tool_error(err, "list_toolsets"):
                    paged = await _request_paginated(ue_client, "tools/list", "tools", timeout=5.0)
                    if paged.get("_offline"):
                        result_obj = _error_result(
                            f"Unreal Engine 5.9 MCP Server ({mcp_url}) is not connected."
                        )
                    elif "error" in paged:
                        p_err = paged["error"]
                        p_msg = p_err.get("message", str(p_err)) if isinstance(p_err, dict) else str(p_err)
                        result_obj = _error_result(f"MCP Error listing tools: {p_msg}")
                    else:
                        upstream_tools = [
                            t
                            for t in paged.get("result", {}).get("tools", [])
                            if isinstance(t, dict) and t.get("name") and t["name"] not in disabled_tools
                        ]
                        header = (
                            "Note: UE 5.9 tool-search mode (bEnableToolSearch) is disabled on the server. "
                            "All tools below are top-level MCP tools; inspect them with describe_tools "
                            "using bare names and invoke them via call_tool with toolset_name omitted."
                        )
                        lines = _format_top_level_tools_lines(upstream_tools)
                        text = header + ("\n\n" + "\n".join(lines) if lines else "\n\n(No tools reported.)")
                        result_obj = {"content": [{"type": "text", "text": text}], "isError": False}
                elif name == "describe_tools" and _is_unknown_tool_error(err, "describe_tools"):
                    paged = await _request_paginated(ue_client, "tools/list", "tools", timeout=5.0)
                    if paged.get("_offline"):
                        result_obj = _error_result(
                            f"Unreal Engine 5.9 MCP Server ({mcp_url}) is not connected."
                        )
                    elif "error" in paged:
                        p_err = paged["error"]
                        p_msg = p_err.get("message", str(p_err)) if isinstance(p_err, dict) else str(p_err)
                        result_obj = _error_result(f"MCP Error describing tools: {p_msg}")
                    else:
                        by_lower: Dict[str, Dict[str, Any]] = {}
                        disabled_lower = {d.lower() for d in disabled_tools}
                        for t in paged.get("result", {}).get("tools", []):
                            if isinstance(t, dict) and isinstance(t.get("name"), str):
                                t_name = t["name"]
                                if t_name not in disabled_tools:
                                    by_lower[t_name.lower()] = t
                        tools_out: Dict[str, Any] = {}
                        errors_out: Dict[str, str] = {}
                        requested_names = args.get("tool_names", [])
                        if not isinstance(requested_names, list):
                            requested_names = []
                        for req_name in requested_names:
                            if not isinstance(req_name, str) or not req_name:
                                continue
                            lower_name = req_name.lower()
                            if lower_name in disabled_lower:
                                errors_out[req_name] = f"Tool '{req_name}' is disabled by client profile."
                            elif lower_name in by_lower:
                                descriptor = by_lower[lower_name]
                                tools_out[descriptor["name"]] = descriptor
                            else:
                                errors_out[req_name] = f"Tool '{req_name}' not found."
                        result_obj = {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps({"tools": tools_out, "errors": errors_out}, indent=2),
                                }
                            ],
                            "isError": False,
                        }
                elif name == "call_tool" and _is_unknown_tool_error(err, "call_tool"):
                    target_tool = args.get("tool_name", "")
                    target_toolset = args.get("toolset_name") or ""
                    inner_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
                    if not isinstance(target_tool, str) or not target_tool:
                        result_obj = _error_result("Missing required argument 'tool_name'.")
                    else:
                        upstream_name = f"{target_toolset}.{target_tool}" if target_toolset else target_tool
                        fallback_resp = await _dispatch_upstream_call(upstream_name, inner_args)
                        result_obj = _format_upstream_response(upstream_name, fallback_resp)
                elif name == "describe_toolsets" and _is_unknown_tool_error(err, "describe_toolsets"):
                    result_obj = _error_result(
                        "UE 5.9 tool-search mode (bEnableToolSearch) is disabled on the server, "
                        "so describe_toolsets is unavailable. Use list_toolsets to enumerate tools "
                        "and describe_tools to inspect individual tool schemas."
                    )
                else:
                    err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    result_obj = _error_result(f"MCP Error calling '{name}': {err_msg}")
            else:
                result_obj = sanitize_tool_result(
                    mcp_resp.get("result", {"content": [], "isError": False}),
                    profile,
                )
                if name == "list_toolsets" and isinstance(result_obj, dict) and not result_obj.get("isError"):
                    paged = await _request_paginated(ue_client, "tools/list", "tools", timeout=5.0)
                    if "result" in paged:
                        top_level_tools = [
                            t
                            for t in paged.get("result", {}).get("tools", [])
                            if isinstance(t, dict)
                            and t.get("name")
                            and t["name"] not in META_TOOL_NAMES
                            and t["name"] not in video_capture.BRIDGE_TOOL_NAMES
                            and t["name"] not in disabled_tools
                        ]
                        if top_level_tools:
                            section = (
                                "Top-level MCP tools (inspect with describe_tools using bare name; "
                                "invoke via call_tool with tool_name=<name> and omit toolset_name):\n"
                                + "\n".join(_format_top_level_tools_lines(top_level_tools))
                            )
                            updated_result = dict(result_obj)
                            content = list(result_obj.get("content", []))
                            text_idx = None
                            for i in range(len(content) - 1, -1, -1):
                                if isinstance(content[i], dict) and content[i].get("type") == "text":
                                    text_idx = i
                                    break
                            if text_idx is not None:
                                text_item = dict(content[text_idx])
                                existing_text = str(text_item.get("text", ""))
                                text_item["text"] = f"{existing_text}\n\n{section}" if existing_text else section
                                content[text_idx] = text_item
                            else:
                                content.append({"type": "text", "text": section})
                            updated_result["content"] = content
                            result_obj = updated_result
    finally:
        if msg_id is not None:
            active_request_ids.pop(msg_id, None)
            pending_requests.discard(msg_id)
            pending_cancellations.pop(msg_id, None)
            if bridge_cancel_events is not None:
                bridge_cancel_events.pop(msg_id, None)

    _write_stdout(
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": result_obj,
        }
    )


async def main_loop() -> None:
    loop = asyncio.get_running_loop()

    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return
        if line.strip():
            break

    try:
        req = json.loads(line)
    except json.JSONDecodeError as e:
        _write_stdout(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Invalid initialize JSON: {e}"},
            }
        )
        return

    init_params = req.get("params", {}) if isinstance(req, dict) else {}
    client_name = init_params.get("clientInfo", {}).get("name", "") if isinstance(init_params, dict) else ""
    requested_version = (
        init_params.get("protocolVersion") or UE_MCP_PROTOCOL_VERSION
        if isinstance(init_params, dict)
        else UE_MCP_PROTOCOL_VERSION
    )

    profile = load_profile(client_name)
    static_tools = get_static_tools(profile)
    mcp_url = resolve_mcp_url(profile)

    ue_client = UE59StreamableHttpClient(
        mcp_url,
        protocol_version=requested_version,
        on_notification=_forward_notification,
    )

    connected = await ue_client.ensure_session()

    init_result: Dict[str, Any] = {
        "protocolVersion": ue_client.negotiated_version if connected else requested_version,
        "capabilities": {
            "tools": {"listChanged": False},
            "resources": {"listChanged": False},
        },
        "serverInfo": ue_client.server_info or {"name": "UnrealEngine-Bridge", "version": "2.0.0"},
    }
    if ue_client.server_instructions:
        init_result["instructions"] = ue_client.server_instructions

    _write_stdout(
        {
            "jsonrpc": "2.0",
            "id": req.get("id") if isinstance(req, dict) else None,
            "result": init_result,
        }
    )

    in_flight: set[asyncio.Task[Any]] = set()
    active_request_ids: Dict[Any, int] = {}
    pending_requests: set[Any] = set()
    pending_cancellations: Dict[Any, Dict[str, Any]] = {}
    bridge_cancel_events: Dict[Any, asyncio.Event] = {}

    def _track_task(coro: Any) -> None:
        task = asyncio.create_task(coro)
        in_flight.add(task)
        task.add_done_callback(in_flight.discard)

    try:
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            if not line.strip():
                continue

            try:
                msg = json.loads(line)
            except Exception as e:
                print(f"Skipping malformed JSON line from stdin: {e}", file=sys.stderr)
                continue

            if not isinstance(msg, dict):
                continue

            method = msg.get("method")
            msg_id = msg.get("id")
            params = msg.get("params", {}) if isinstance(msg.get("params"), dict) else {}

            if method == "tools/list":
                _write_stdout(
                    {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {"tools": static_tools},
                    }
                )

            elif method == "tools/call":
                if msg_id is not None:
                    pending_requests.add(msg_id)
                _track_task(
                    _handle_tools_call(
                        msg_id,
                        params,
                        ue_client,
                        profile,
                        mcp_url,
                        active_request_ids,
                        pending_requests,
                        pending_cancellations,
                        bridge_cancel_events,
                    )
                )

            elif method == "resources/list":
                paged = await _request_paginated(
                    ue_client,
                    "resources/list",
                    "resources",
                    params=params,
                    timeout=10.0,
                )
                if paged.get("_offline"):
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {
                                "code": -32002,
                                "message": f"Unreal Engine 5.9 MCP Server ({mcp_url}) is not connected.",
                            },
                        }
                    )
                elif "error" in paged:
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": paged["error"],
                        }
                    )
                else:
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": paged["result"],
                        }
                    )

            elif method == "resources/read":
                mcp_resp = await ue_client.request("resources/read", params, timeout=30.0)
                if mcp_resp is None:
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {
                                "code": -32002,
                                "message": f"Unreal Engine 5.9 MCP Server ({mcp_url}) is not connected.",
                            },
                        }
                    )
                elif "error" in mcp_resp:
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": mcp_resp["error"],
                        }
                    )
                else:
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "result": mcp_resp.get("result", {"contents": []}),
                        }
                    )

            elif method == "notifications/initialized":
                pass

            elif method == "notifications/cancelled":
                raw_req_id = params.get("requestId")
                if raw_req_id in bridge_cancel_events:
                    bridge_cancel_events[raw_req_id].set()
                elif raw_req_id in active_request_ids:
                    cancel_params = dict(params)
                    cancel_params["requestId"] = active_request_ids[raw_req_id]
                    _track_task(ue_client.notify("notifications/cancelled", cancel_params))
                elif raw_req_id in pending_requests:
                    pending_cancellations[raw_req_id] = dict(params)
                else:
                    _track_task(ue_client.notify("notifications/cancelled", dict(params)))

            elif method == "ping":
                _write_stdout({"jsonrpc": "2.0", "id": msg_id, "result": {}})

            else:
                if msg_id is not None:
                    _write_stdout(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {"code": -32601, "message": f"Method '{method}' not found"},
                        }
                    )
    finally:
        if in_flight:
            await asyncio.gather(*list(in_flight), return_exceptions=True)
        await ue_client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        pass
