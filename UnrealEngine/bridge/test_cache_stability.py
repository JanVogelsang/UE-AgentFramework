import asyncio
import json
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import bridge.main as bridge_main

EXPECTED_META_TOOL_NAMES = [
    "call_tool",
    "describe_tools",
    "describe_toolsets",
    "list_toolsets",
]
EXPECTED_STATIC_TOOL_NAMES = [
    "call_tool",
    "describe_tools",
    "describe_toolsets",
    "extract_video_contact_sheet",
    "list_toolsets",
    "record_viewport_video",
    "start_viewport_video",
    "stop_viewport_video",
]


class FakeUEClient:
    """In-memory fake for UE59StreamableHttpClient used in cache-stability unit tests."""

    def __init__(
        self,
        *,
        online: bool = True,
        tools: Optional[List[Dict[str, Any]]] = None,
        call_handler=None,
    ) -> None:
        self.online = online
        self.tools = tools or []
        self.call_handler = call_handler
        self.negotiated_version = "2025-11-25"
        self.server_info: Optional[Dict[str, Any]] = {"name": "FakeUE59", "version": "5.9.0"}
        self.server_instructions: Optional[str] = "Fake instructions"
        self.requests: List[Dict[str, Any]] = []
        self.notifications: List[Dict[str, Any]] = []
        self.closed = False
        self._next_id = 0

    async def ensure_session(self) -> bool:
        return self.online

    async def request(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Any = 60.0,
        on_request_id=None,
    ) -> Optional[Dict[str, Any]]:
        self.requests.append({"method": method, "params": params, "timeout": timeout})
        if not self.online:
            return None
        self._next_id += 1
        req_id = self._next_id
        if on_request_id is not None:
            on_request_id(req_id)

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(self.tools)}}

        if method == "tools/call":
            if self.call_handler is not None:
                return self.call_handler(req_id, params or {})
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
            }

        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    async def notify(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 5.0,
    ) -> bool:
        self.notifications.append({"method": method, "params": params, "timeout": timeout})
        return self.online

    async def close(self) -> None:
        self.closed = True


class _ScriptedStdin:
    def __init__(self, steps: List[Any]) -> None:
        self._steps = list(steps)

    def readline(self) -> str:
        import time

        if not self._steps:
            return ""
        step = self._steps.pop(0)
        if isinstance(step, (int, float)):
            time.sleep(step)
            return self.readline()
        return json.dumps(step) + "\n"


class TestBridgeCacheStability(unittest.IsolatedAsyncioTestCase):
    async def test_static_tools_list_invariant_offline_online_reconnect(self) -> None:
        # Verify pure helper does not mutate module constant and applies profile deterministically
        profile = {
            "disabled_tools": ["describe_toolsets"],
            "tool_overrides": {"list_toolsets": {"description": "Overridden description"}},
        }
        filtered = bridge_main.get_static_tools(profile)
        self.assertEqual(
            [t["name"] for t in filtered],
            [n for n in EXPECTED_STATIC_TOOL_NAMES if n != "describe_toolsets"],
        )
        self.assertEqual(
            next(t for t in filtered if t["name"] == "list_toolsets")["description"],
            "Overridden description",
        )
        self.assertEqual(
            [t["name"] for t in bridge_main.STATIC_META_TOOLS],
            EXPECTED_META_TOOL_NAMES,
        )
        self.assertNotEqual(
            bridge_main.STATIC_META_TOOLS[-1]["description"],
            "Overridden description",
        )

        # Now run main_loop while switching FakeUEClient between offline, online (70 tools), offline, online
        seventy_tools = [
            {
                "name": f"DirectTool_{i:02d}",
                "description": f"Direct tool {i}",
                "inputSchema": {"type": "object", "properties": {}},
            }
            for i in range(70)
        ]
        fake_client = FakeUEClient(online=False, tools=seventy_tools)
        outputs: List[Dict[str, Any]] = []

        class _HookStdin:
            def __init__(self) -> None:
                self.idx = 0

            def readline(self) -> str:
                self.idx += 1
                if self.idx == 1:
                    return json.dumps({
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Test"}},
                    }) + "\n"
                if self.idx == 2:
                    fake_client.online = False
                    return json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
                if self.idx == 3:
                    fake_client.online = True
                    return json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}) + "\n"
                if self.idx == 4:
                    fake_client.online = False
                    return json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}) + "\n"
                if self.idx == 5:
                    fake_client.online = True
                    return json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/list"}) + "\n"
                return ""

        with (
            patch.object(bridge_main, "load_profile", return_value={}),
            patch.object(bridge_main, "UE59StreamableHttpClient", return_value=fake_client),
            patch.object(bridge_main, "_write_stdout", side_effect=outputs.append),
            patch.object(sys, "stdin", _HookStdin()),
        ):
            await bridge_main.main_loop()

        tool_lists = [
            msg["result"]["tools"]
            for msg in outputs
            if msg.get("id") in (2, 3, 4, 5)
        ]
        self.assertEqual(len(tool_lists), 4)
        for tl in tool_lists:
            self.assertEqual([t["name"] for t in tl], EXPECTED_STATIC_TOOL_NAMES)
            self.assertEqual(tl, bridge_main.get_static_tools({}))
        # tools/list must never query upstream
        self.assertEqual([r for r in fake_client.requests if r["method"] == "tools/list"], [])
        self.assertTrue(fake_client.closed)

    async def test_initialize_capabilities_list_changed_false(self) -> None:
        fake_client = FakeUEClient(online=True)
        outputs: List[Dict[str, Any]] = []
        stdin = _ScriptedStdin([
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Antigravity"}},
            },
        ])

        with (
            patch.object(bridge_main, "load_profile", return_value={}),
            patch.object(bridge_main, "UE59StreamableHttpClient", return_value=fake_client),
            patch.object(bridge_main, "_write_stdout", side_effect=outputs.append),
            patch.object(sys, "stdin", stdin),
        ):
            await bridge_main.main_loop()

        self.assertEqual(len(outputs), 1)
        caps = outputs[0]["result"]["capabilities"]
        self.assertIs(caps["tools"]["listChanged"], False)
        self.assertIs(caps["resources"]["listChanged"], False)

    async def test_zero_list_changed_emissions_and_notification_filtering(self) -> None:
        fake_client = FakeUEClient(online=True)
        outputs: List[Dict[str, Any]] = []
        stdin = _ScriptedStdin([
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "clientInfo": {"name": "Test"}},
            },
            2.6,
        ])

        with (
            patch.object(bridge_main, "load_profile", return_value={}),
            patch.object(bridge_main, "UE59StreamableHttpClient", return_value=fake_client),
            patch.object(bridge_main, "_write_stdout", side_effect=outputs.append),
            patch.object(sys, "stdin", stdin),
        ):
            await bridge_main.main_loop()

        # Only the initialize response should have been emitted; no polling notifications
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0].get("id"), 1)

        # Direct notification filter check
        filtered_out: List[Dict[str, Any]] = []
        with patch.object(bridge_main, "_write_stdout", side_effect=filtered_out.append):
            await bridge_main._forward_notification({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            await bridge_main._forward_notification({"jsonrpc": "2.0", "method": "notifications/resources/list_changed"})
            await bridge_main._forward_notification({
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": "tok-1", "progress": 1, "total": 2},
            })

        self.assertEqual(len(filtered_out), 1)
        self.assertEqual(filtered_out[0]["method"], "notifications/progress")

    async def test_list_toolsets_enriches_with_top_level_tools(self) -> None:
        upstream_tools = [
            {"name": "call_tool", "description": "meta"},
            {"name": "describe_tools", "description": "meta"},
            {"name": "describe_toolsets", "description": "meta"},
            {"name": "list_toolsets", "description": "meta"},
            {"name": "RunConsoleCommand", "description": "Run a console command.\nMore details here."},
            {"name": "GetActorsByType", "description": "List actors by class."},
            {"name": "BlockedTool", "description": "Should be hidden."},
        ]

        def call_handler(req_id: int, params: Dict[str, Any]) -> Dict[str, Any]:
            self.assertEqual(params.get("name"), "list_toolsets")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": "Toolset catalog:\n- EditorToolset.ActorToolset"},
                        {"type": "text", "text": "- AgentFrameworkActions.AgentFrameworkCppToolset"},
                    ],
                    "isError": False,
                },
            }

        fake_client = FakeUEClient(online=True, tools=upstream_tools, call_handler=call_handler)
        outputs: List[Dict[str, Any]] = []
        with patch.object(bridge_main, "_write_stdout", side_effect=outputs.append):
            await bridge_main._handle_tools_call(
                msg_id=10,
                params={"name": "list_toolsets", "arguments": {}},
                ue_client=fake_client,
                profile={"disabled_tools": ["BlockedTool"]},
                mcp_url="http://127.0.0.1:8000/mcp",
                active_request_ids={},
                pending_requests=set(),
                pending_cancellations={},
            )

        self.assertEqual(len(outputs), 1)
        result = outputs[0]["result"]
        self.assertFalse(result["isError"])
        # Preserve original content items count
        self.assertEqual(len(result["content"]), 2)
        self.assertEqual(result["content"][0]["text"], "Toolset catalog:\n- EditorToolset.ActorToolset")
        enriched_text = result["content"][1]["text"]
        self.assertIn("AgentFrameworkActions.AgentFrameworkCppToolset", enriched_text)
        self.assertIn("Top-level MCP tools", enriched_text)
        self.assertIn("- RunConsoleCommand: Run a console command.", enriched_text)
        self.assertNotIn("More details here.", enriched_text)
        self.assertIn("- GetActorsByType: List actors by class.", enriched_text)
        self.assertNotIn("- BlockedTool", enriched_text)
        for meta_name in EXPECTED_META_TOOL_NAMES:
            self.assertNotIn(f"- {meta_name}", enriched_text)

    async def test_tool_search_disabled_fallbacks(self) -> None:
        upstream_tools = [
            {
                "name": "RunConsoleCommand",
                "description": "Execute console cmd",
                "inputSchema": {"type": "object", "properties": {"cmd": {"type": "string"}}},
            },
            {
                "name": "MyToolset.MyTool",
                "description": "Namespaced tool",
                "inputSchema": {"type": "object", "properties": {"x": {"type": "integer"}}},
            },
            {
                "name": "HiddenTool",
                "description": "Disabled tool",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]

        dispatched_calls: List[Dict[str, Any]] = []

        def call_handler(req_id: int, params: Dict[str, Any]) -> Dict[str, Any]:
            name = params.get("name")
            if name in ("list_toolsets", "describe_tools", "call_tool", "describe_toolsets"):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                }
            dispatched_calls.append(params)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"ran {name} with {json.dumps(params.get('arguments'))}"}],
                    "isError": False,
                },
            }

        fake_client = FakeUEClient(online=True, tools=upstream_tools, call_handler=call_handler)
        profile = {"disabled_tools": ["HiddenTool"]}

        async def invoke(msg_id: int, params: Dict[str, Any]) -> Dict[str, Any]:
            outputs: List[Dict[str, Any]] = []
            with patch.object(bridge_main, "_write_stdout", side_effect=outputs.append):
                await bridge_main._handle_tools_call(
                    msg_id=msg_id,
                    params=params,
                    ue_client=fake_client,
                    profile=profile,
                    mcp_url="http://127.0.0.1:8000/mcp",
                    active_request_ids={},
                    pending_requests=set(),
                    pending_cancellations={},
                )
            return outputs[0]["result"]

        # 1. list_toolsets fallback
        res_list = await invoke(1, {"name": "list_toolsets", "arguments": {}})
        self.assertFalse(res_list["isError"])
        list_text = res_list["content"][0]["text"]
        self.assertIn("bEnableToolSearch", list_text)
        self.assertIn("- RunConsoleCommand: Execute console cmd", list_text)
        self.assertIn("- MyToolset.MyTool: Namespaced tool", list_text)
        self.assertNotIn("HiddenTool", list_text)

        # 2. describe_tools fallback (case-insensitive)
        res_desc = await invoke(2, {
            "name": "describe_tools",
            "arguments": {"tool_names": ["runconsolecommand", "MissingTool", "hiddentool"]},
        })
        self.assertFalse(res_desc["isError"])
        desc_payload = json.loads(res_desc["content"][0]["text"])
        self.assertIn("RunConsoleCommand", desc_payload["tools"])
        self.assertIn("MissingTool", desc_payload["errors"])
        self.assertIn("hiddentool", desc_payload["errors"])
        self.assertIn("disabled", desc_payload["errors"]["hiddentool"].lower())

        # 3. call_tool fallback (bare tool + toolset-qualified tool + _meta + read timeout=None)
        res_bare = await invoke(3, {
            "name": "call_tool",
            "arguments": {"tool_name": "RunConsoleCommand", "arguments": {"cmd": "stat fps"}},
            "_meta": {"progressToken": "p-1"},
        })
        self.assertFalse(res_bare["isError"])
        self.assertIn("ran RunConsoleCommand", res_bare["content"][0]["text"])
        self.assertEqual(dispatched_calls[-1]["_meta"], {"progressToken": "p-1"})

        res_qualified = await invoke(4, {
            "name": "call_tool",
            "arguments": {"toolset_name": "MyToolset", "tool_name": "MyTool", "arguments": {"x": 42}},
        })
        self.assertFalse(res_qualified["isError"])
        self.assertIn("ran MyToolset.MyTool", res_qualified["content"][0]["text"])

        # Verify unlimited read timeout is passed to tools/call
        call_reqs = [r for r in fake_client.requests if r["method"] == "tools/call"]
        self.assertTrue(call_reqs)
        for req in call_reqs:
            self.assertIsInstance(req["timeout"], httpx.Timeout)
            self.assertEqual(req["timeout"].connect, 30.0)
            self.assertIsNone(req["timeout"].read)

        # 4. describe_toolsets fallback
        res_ts = await invoke(5, {"name": "describe_toolsets", "arguments": {"toolset_names": ["MyToolset"]}})
        self.assertTrue(res_ts["isError"])
        ts_text = res_ts["content"][0]["text"]
        self.assertIn("bEnableToolSearch", ts_text)
        self.assertIn("list_toolsets", ts_text)
        self.assertIn("describe_tools", ts_text)

    async def test_disabled_tools_rejected(self) -> None:
        fake_client = FakeUEClient(online=True)
        profile = {"disabled_tools": ["SecretTool", "SensitiveToolset.DeleteAll"]}

        cases = [
            {"name": "SecretTool", "arguments": {}},
            {"name": "call_tool", "arguments": {"tool_name": "SecretTool", "arguments": {}}},
            {
                "name": "call_tool",
                "arguments": {
                    "toolset_name": "SensitiveToolset",
                    "tool_name": "DeleteAll",
                    "arguments": {},
                },
            },
        ]

        for idx, params in enumerate(cases, start=1):
            outputs: List[Dict[str, Any]] = []
            with patch.object(bridge_main, "_write_stdout", side_effect=outputs.append):
                await bridge_main._handle_tools_call(
                    msg_id=idx,
                    params=params,
                    ue_client=fake_client,
                    profile=profile,
                    mcp_url="http://127.0.0.1:8000/mcp",
                    active_request_ids={},
                    pending_requests=set(),
                    pending_cancellations={},
                )
            self.assertTrue(outputs[0]["result"]["isError"])
            self.assertIn("disabled", outputs[0]["result"]["content"][0]["text"].lower())

        self.assertEqual(fake_client.requests, [])


if __name__ == "__main__":
    unittest.main()
