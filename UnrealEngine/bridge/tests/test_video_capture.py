import asyncio
import json
import struct
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from PIL import Image

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import bridge.main as bridge_main
import bridge.video_capture as vc


def _build_stream_frame(
    frame_id: int,
    width: int,
    height: int,
    color: tuple[int, int, int, int] = (200, 100, 50, 255),
    include_depth: bool = False,
    annotation_json: Optional[bytes] = None,
    camera_payload: Optional[bytes] = None,
) -> bytes:
    rgba = bytes(color) * (width * height)
    flags = 0
    trailers = bytearray()

    if include_depth:
        flags |= 0x01
        depth_bytes = b"\x80" * (width * height * 4)
        trailers += struct.pack("<III", width, height, len(depth_bytes)) + depth_bytes

    if annotation_json is not None:
        flags |= 0x20
        trailers += struct.pack("<I", len(annotation_json)) + annotation_json

    if camera_payload is not None:
        flags |= 0x40
        trailers += struct.pack("<I", len(camera_payload)) + camera_payload

    return (
        struct.pack("<BBI", 0x02, 2, frame_id)
        + struct.pack("<III", width, height, len(rgba))
        + rgba
        + struct.pack("<B", flags)
        + bytes(trailers)
    )


class _FakeUEClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls: List[Dict[str, Any]] = []

    async def request(self, method: str, params=None, timeout=60.0, on_request_id=None):
        self.calls.append({"method": method, "params": params})
        return await self._handler(method, params or {})


@pytest.fixture(autouse=True)
def _reset_session():
    vc.reset_active_session_for_tests()
    yield
    vc.reset_active_session_for_tests()


def test_canvas_stream_wire_parsing_media_job_and_cleanup(tmp_path: Path, monkeypatch):
    """Verify pull-protocol parsing, optional trailer skipping, even resize, MediaJobStart, and StopViewportStream cleanup."""
    monkeypatch.setenv("UE_CAPTURE_DIR", str(tmp_path))

    stop_called = {"count": 0}
    media_job_payloads: List[Dict[str, Any]] = []
    requests_received = {"count": 0}

    async def _run():
        async def _tcp_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                fid = 0
                while True:
                    req = await reader.readexactly(1)
                    assert req == b"\x01"
                    requests_received["count"] += 1
                    fid += 1
                    # Odd dimensions (321x241) + depth + annotation json + camera trailers
                    frame = _build_stream_frame(
                        fid,
                        321,
                        241,
                        color=(40 + fid * 20, 120, 200, 255),
                        include_depth=(fid == 1),
                        annotation_json=b'{"annotations":[]}' if fid == 2 else None,
                        camera_payload=b"\x00" * 16 if fid == 1 else None,
                    )
                    writer.write(frame)
                    await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionResetError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(_tcp_server, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        poll_state = {"calls": 0}

        async def _handler(method: str, params: Dict[str, Any]):
            if method == "tools/call":
                tname = params.get("name")
                targs = params.get("arguments", {})
                if tname == "StartViewportStream":
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"streaming": True, "port": port})}],
                            "isError": False,
                        },
                    }
                if tname == "StopViewportStream":
                    stop_called["count"] += 1
                    return {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"streaming": False, "wasStopped": True})}],
                            "isError": False,
                        },
                    }
                if tname == "MediaJobStart":
                    media_job_payloads.append(targs)
                    # Simulate MP4 file creation by transcoder
                    Path(targs["output"]).write_bytes(b"\x00\x00\x00\x18ftypmp42")
                    return {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"jobId": "job-123"})}],
                            "isError": False,
                        },
                    }
                if tname == "MediaJobStatus":
                    poll_state["calls"] += 1
                    return {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "jobId": "job-123",
                                            "state": "done",
                                            "progress": 1.0,
                                            "outputs": [media_job_payloads[-1]["output"]],
                                        }
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
            return {"jsonrpc": "2.0", "id": 99, "result": {"content": [], "isError": False}}

        client = _FakeUEClient(_handler)
        profile = {"image_support": True, "video_support": True, "video_fallback": "contact_sheet"}
        native_tools = ["StartViewportStream", "StopViewportStream", "MediaJobStart", "MediaJobStatus", "MediaJobCancel"]

        try:
            res = await vc.handle_bridge_tool(
                "record_viewport_video",
                {
                    "duration_seconds": 0.5,
                    "fps": 10,
                    "max_width": 320,
                    "backend": "canvas_stream",
                    "format": "auto",
                    "output_name": "test_clip",
                },
                client,
                profile,
                native_tools=native_tools,
            )
        finally:
            server.close()
            await server.wait_closed()

        assert res["isError"] is False
        assert stop_called["count"] == 1
        assert requests_received["count"] >= 2
        assert len(media_job_payloads) == 1
        assert media_job_payloads[0]["sequence"]["pattern"].endswith("frame_%06d.png")
        assert media_job_payloads[0]["output"].endswith("clip.mp4")

        meta = json.loads(res["content"][0]["text"])
        assert meta["backend"] == "canvas_stream"
        assert meta["width"] == 320
        assert meta["height"] % 2 == 0
        assert meta["encoder_used"] == "media_job"
        assert meta["video_path"] and Path(meta["video_path"]).is_file()
        assert "read_file" in meta["hint"]
        assert res["content"][1]["type"] == "resource_link"
        assert res["content"][1]["mimeType"] == "video/mp4"
        # Default keep_frames=False deletes raw PNG frames once MP4 succeeds.
        frames_dir = Path(meta["video_path"]).parent / "frames"
        assert not frames_dir.exists()

    asyncio.run(_run())


def test_canvas_stream_cleanup_on_error():
    """StopViewportStream must still be called when the TCP stream errors out."""
    stop_called = {"count": 0}

    async def _run():
        async def _broken_server(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            await reader.readexactly(1)
            writer.write(b"\x99\x02\x00\x00\x00\x00")  # invalid proto byte
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(_broken_server, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def _handler(method: str, params: Dict[str, Any]):
            if params.get("name") == "StartViewportStream":
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"content": [{"type": "text", "text": json.dumps({"streaming": True, "port": port})}], "isError": False},
                }
            if params.get("name") == "StopViewportStream":
                stop_called["count"] += 1
                return {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"content": [{"type": "text", "text": json.dumps({"streaming": False})}], "isError": False},
                }
            return {"jsonrpc": "2.0", "id": 3, "result": {"content": [], "isError": False}}

        client = _FakeUEClient(_handler)
        try:
            res = await vc.handle_bridge_tool(
                "record_viewport_video",
                {"duration_seconds": 0.5, "fps": 5, "max_width": 320, "backend": "canvas_stream"},
                client,
                {"image_support": True, "video_support": True},
                native_tools=["StartViewportStream", "StopViewportStream"],
            )
        finally:
            server.close()
            await server.wait_closed()

        assert res["isError"] is True
        assert stop_called["count"] == 1

    asyncio.run(_run())


def test_agentframework_backend_media_job_fallback_and_frame_retention(tmp_path: Path):
    """Verify CaptureViewportClip call_tool unwrapping, MediaJobStart fallback, and keep_frames policy."""
    session_dir = tmp_path / "sess1"
    frames_dir = session_dir / "frames"
    frames_dir.mkdir(parents=True)
    for i in range(4):
        Image.new("RGB", (320, 180), (i * 50, 80, 140)).save(frames_dir / f"frame_{i:06d}.png")

    media_calls = []

    async def _run(keep_frames: bool, fmt: str):
        async def _handler(method: str, params: Dict[str, Any]):
            tname = params.get("name")
            targs = params.get("arguments", {})
            if tname == "list_toolsets":
                return {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "content": [{"type": "text", "text": "AgentFrameworkActions.AgentFrameworkVideoCaptureToolset"}],
                        "isError": False,
                    },
                }
            if tname == "call_tool":
                assert targs["toolset_name"] == vc.AF_TOOLSET_NAME
                assert targs["tool_name"] == "CaptureViewportClip"
                stop_payload = {
                    "SessionId": "sess1",
                    "VideoPath": "",
                    "ContactSheetPath": "",
                    "FramePattern": str(frames_dir / "frame_%06d.png"),
                    "AudioPath": "",
                    "FrameCount": 4,
                    "Width": 320,
                    "Height": 180,
                    "ActualFps": 10.0,
                    "DurationSeconds": 0.4,
                    "EncoderUsed": "none_frames_only",
                    "Warning": "",
                }
                return {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"returnValue": json.dumps(stop_payload)})}],
                        "isError": False,
                    },
                }
            if tname == "MediaJobStart":
                media_calls.append(targs)
                Path(targs["output"]).write_bytes(b"\x00\x00\x00\x18ftypmp42")
                return {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {"content": [{"type": "text", "text": json.dumps({"jobId": "mj-1"})}], "isError": False},
                }
            if tname == "MediaJobStatus":
                return {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"jobId": "mj-1", "state": "done", "outputs": [media_calls[-1]["output"]]})}],
                        "isError": False,
                    },
                }
            return {"jsonrpc": "2.0", "id": 5, "result": {"content": [], "isError": False}}

        client = _FakeUEClient(_handler)
        native_tools = ["list_toolsets", "call_tool", "MediaJobStart", "MediaJobStatus"]
        profile = {"image_support": True, "video_support": True, "video_fallback": "contact_sheet"}
        return await vc.handle_bridge_tool(
            "record_viewport_video",
            {"duration_seconds": 1.0, "fps": 10, "max_width": 320, "format": fmt, "keep_frames": keep_frames},
            client,
            profile,
            native_tools=native_tools,
        )

    # First run with format="keyframes" -> frames must be preserved and inline JPEGs returned
    res_kf = asyncio.run(_run(keep_frames=False, fmt="keyframes"))
    assert res_kf["isError"] is False
    assert frames_dir.exists()
    assert any(item.get("type") == "image" for item in res_kf["content"])

    # Second run with format="mp4_and_contact_sheet", keep_frames=False -> encodes via MediaJobStart and removes frames/
    res_both = asyncio.run(_run(keep_frames=False, fmt="mp4_and_contact_sheet"))
    assert res_both["isError"] is False
    assert len(media_calls) == 1
    types = [item.get("type") for item in res_both["content"]]
    assert "text" in types and "resource_link" in types and "image" in types
    assert not frames_dir.exists()


def test_start_stop_session_agentframework(tmp_path: Path):
    frames_dir = tmp_path / "sess_ep" / "frames"
    frames_dir.mkdir(parents=True)
    for i in range(3):
        Image.new("RGB", (320, 180), (10, i * 80, 50)).save(frames_dir / f"frame_{i:06d}.png")
    mp4_path = tmp_path / "sess_ep" / "clip.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    async def _handler(method: str, params: Dict[str, Any]):
        tname = params.get("name")
        targs = params.get("arguments", {})
        if tname == "list_toolsets":
            return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": vc.AF_TOOLSET_NAME}], "isError": False}}
        if tname == "call_tool":
            inner = targs["tool_name"]
            if inner == "StartVideoCapture":
                return {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "returnValue": {
                                            "SessionId": "sess_ep",
                                            "OutputDirectory": str(tmp_path / "sess_ep"),
                                            "CaptureTarget": "PIE",
                                            "Width": 320,
                                            "Height": 180,
                                            "Fps": 10,
                                        }
                                    }
                                ),
                            }
                        ],
                        "isError": False,
                    },
                }
            if inner == "StopVideoCapture":
                return {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {
                                        "returnValue": {
                                            "SessionId": "sess_ep",
                                            "VideoPath": str(mp4_path),
                                            "ContactSheetPath": "",
                                            "FramePattern": str(frames_dir / "frame_%06d.png"),
                                            "FrameCount": 3,
                                            "Width": 320,
                                            "Height": 180,
                                            "ActualFps": 10.0,
                                            "DurationSeconds": 0.3,
                                            "EncoderUsed": "ffmpeg",
                                        }
                                    }
                                ),
                            }
                        ],
                        "isError": False,
                    },
                }
        return {"jsonrpc": "2.0", "id": 4, "result": {"content": [], "isError": False}}

    async def _run():
        client = _FakeUEClient(_handler)
        native_tools = ["list_toolsets", "call_tool"]
        s_res = await vc.handle_bridge_tool("start_viewport_video", {"target": "pie"}, client, {}, native_tools=native_tools)
        assert s_res["isError"] is False
        # Claude profile: video_support=False, image_support=True -> auto-generates contact sheet & returns inline image
        claude_profile = {"image_support": True, "video_support": False, "video_fallback": "contact_sheet"}
        e_res = await vc.handle_bridge_tool("stop_viewport_video", {"format": "auto"}, client, claude_profile, native_tools=native_tools)
        assert e_res["isError"] is False
        types = [item["type"] for item in e_res["content"]]
        assert "text" in types and "image" in types
        assert "resource_link" not in types

    asyncio.run(_run())


def test_build_contact_sheet_bounds(tmp_path: Path):
    frames = []
    for i in range(16):
        p = tmp_path / f"frame_{i:06d}.png"
        Image.new("RGB", (640, 360), (i * 15 % 255, (i * 37) % 255, 128)).save(p)
        frames.append(p)

    out_jpg = tmp_path / "sheet.jpg"
    result_path, tile_count = vc.build_contact_sheet(frames, out_jpg, columns=4, max_tiles=12, fps=10.0)
    assert result_path.is_file()
    assert tile_count == 12
    assert result_path.stat().st_size <= vc.MAX_CONTACT_SHEET_BYTES
    with Image.open(result_path) as im:
        assert im.width <= vc.MAX_CONTACT_SHEET_WIDTH


def test_profile_shaping_and_sanitize_tool_result(tmp_path: Path):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    sheet = tmp_path / "contact_sheet.jpg"
    Image.new("RGB", (320, 180), (10, 20, 30)).save(sheet, format="JPEG")

    base_meta = {
        "session_id": "s1",
        "backend": "agentframework",
        "capture_target": "PIE",
        "video_path": str(mp4),
        "contact_sheet_path": str(sheet),
        "frame_count": 10,
        "width": 320,
        "height": 180,
        "fps": 10,
        "actual_fps": 10.0,
        "duration_seconds": 1.0,
        "encoder_used": "ffmpeg",
    }

    # Tier 1: antigravity / gemini (video_support=True)
    for prof_name in ("antigravity", "gemini"):
        prof = json.loads((PLUGIN_ROOT / "profiles" / f"{prof_name}.json").read_text(encoding="utf-8"))
        res = vc.format_video_tool_result(base_meta, prof, requested_format="auto")
        assert [c["type"] for c in res["content"]] == ["text", "resource_link"]
        assert res["content"][1]["mimeType"] == "video/mp4"

    # Explicit override on video-capable profile
    anti = json.loads((PLUGIN_ROOT / "profiles" / "antigravity.json").read_text(encoding="utf-8"))
    res_ov = vc.format_video_tool_result(base_meta, anti, requested_format="contact_sheet")
    assert [c["type"] for c in res_ov["content"]] == ["text", "image"]

    # Tier 2: claude (video_support=False, image_support=True)
    claude = json.loads((PLUGIN_ROOT / "profiles" / "claude.json").read_text(encoding="utf-8"))
    res_cl = vc.format_video_tool_result(base_meta, claude, requested_format="auto")
    assert [c["type"] for c in res_cl["content"]] == ["text", "image"]

    # Tier 3: default / deepseek-v4 / kimi-k2 (both False)
    for prof_name in ("default", "deepseek-v4", "kimi-k2"):
        prof = json.loads((PLUGIN_ROOT / "profiles" / f"{prof_name}.json").read_text(encoding="utf-8"))
        res_txt = vc.format_video_tool_result(base_meta, prof, requested_format="auto")
        assert [c["type"] for c in res_txt["content"]] == ["text"]

    # sanitize_tool_result strips video resource_link and images when unsupported
    mixed = {
        "content": [
            {"type": "text", "text": "meta"},
            {"type": "resource_link", "uri": mp4.as_uri(), "name": "clip.mp4", "mimeType": "video/mp4"},
            {"type": "image", "mimeType": "image/jpeg", "data": "AAAA"},
        ],
        "isError": False,
    }
    sanitized_claude = bridge_main.sanitize_tool_result(mixed, claude)
    assert [c["type"] for c in sanitized_claude["content"]] == ["text", "text", "image"]
    assert "video_support=false" in sanitized_claude["content"][1]["text"]

    sanitized_default = bridge_main.sanitize_tool_result(mixed, {"image_support": False, "video_support": False})
    assert [c["type"] for c in sanitized_default["content"]] == ["text", "text", "text"]
    assert "video_support=false" in sanitized_default["content"][1]["text"]
    assert "image_support=false" in sanitized_default["content"][2]["text"]


def test_static_tools_expose_bridge_tools_and_honor_disabled_tools():
    tools = bridge_main.get_static_tools({})
    names = [t["name"] for t in tools]
    for bname in vc.BRIDGE_TOOL_NAMES:
        assert bname in names

    filtered = bridge_main.get_static_tools(
        {
            "disabled_tools": ["record_viewport_video"],
            "tool_overrides": {"stop_viewport_video": {"description": "Custom stop"}},
        }
    )
    fnames = [t["name"] for t in filtered]
    assert "record_viewport_video" not in fnames
    stop_tool = next(t for t in filtered if t["name"] == "stop_viewport_video")
    assert stop_tool["description"] == "Custom stop"


def test_extract_video_contact_sheet_with_media_job(tmp_path: Path):
    mp4 = tmp_path / "demo.mp4"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    async def _handler(method: str, params: Dict[str, Any]):
        tname = params.get("name")
        targs = params.get("arguments", {})
        if tname == "MediaJobStart":
            out_dir = Path(targs["outputSequence"]["dir"])
            for i in range(6):
                Image.new("RGB", (320, 180), (i * 40, 100, 180)).save(out_dir / f"tile_{i:06d}.png")
            return {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps({"jobId": "ex-1"})}], "isError": False}}
        if tname == "MediaJobStatus":
            return {"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": json.dumps({"jobId": "ex-1", "state": "done"})}], "isError": False}}
        return {"jsonrpc": "2.0", "id": 3, "result": {"content": [], "isError": False}}

    async def _run():
        client = _FakeUEClient(_handler)
        res = await vc.handle_bridge_tool(
            "extract_video_contact_sheet",
            {"video_path": str(mp4), "columns": 3, "max_tiles": 6, "return_inline_image": True},
            client,
            {"image_support": True, "video_support": False},
            native_tools=["MediaJobStart", "MediaJobStatus"],
        )
        assert res["isError"] is False
        meta = json.loads(res["content"][0]["text"])
        assert meta["tile_count"] == 6
        assert Path(meta["contact_sheet_path"]).is_file()
        assert res["content"][1]["type"] == "image"

    asyncio.run(_run())
