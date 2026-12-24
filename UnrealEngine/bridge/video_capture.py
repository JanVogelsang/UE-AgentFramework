"""Multimodal viewport video capture orchestration for the UE 5.9 MCP bridge.

Exposes four bridge-owned MCP tools:
- record_viewport_video: One-shot bounded clip recording (agentframework C++ toolset primary,
  UnrealCanvasBridge StartViewportStream + MediaJobStart fallback).
- start_viewport_video: Start an episodic recording session so the agent can drive inputs/UI.
- stop_viewport_video: Stop the active recording session, encode/stitch outputs, and shape by profile.
- extract_video_contact_sheet: Extract evenly spaced frames from an existing video into a JPEG grid.

Transport contract (MCP 2025-11-25): Never base64-inline .mp4 bytes over stdio JSON-RPC.
Always write captures under <Project>/Saved/AgentCaptures/<session_id>/ (or UE_CAPTURE_DIR) and
return absolute paths + metadata + optional resource_link (video/mp4) or contact sheet image.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as _dt
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # pragma: no cover - surfaced explicitly when image ops run
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]

AF_TOOLSET_NAME = "AgentFrameworkActions.AgentFrameworkVideoCaptureToolset"
MAX_FRAMES_PER_SESSION = 900
MAX_RETAINED_SESSIONS = 20
MAX_CONTACT_SHEET_WIDTH = 1280
MAX_CONTACT_SHEET_BYTES = 400 * 1024
MAX_INLINE_KEYFRAMES = 6

_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

BRIDGE_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "record_viewport_video",
        "description": (
            "Record a bounded viewport video clip (.mp4 and/or contact_sheet/keyframes). "
            "Uses AgentFrameworkActions.AgentFrameworkVideoCaptureToolset when available, "
            "falling back to UnrealCanvasBridge StartViewportStream + MediaJobStart. "
            "Always writes captures to disk and returns metadata + profile-appropriate media blocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "duration_seconds": {
                    "type": "number",
                    "default": 5.0,
                    "minimum": 0.5,
                    "maximum": 60.0,
                    "description": "Recording duration in seconds (clamped to [0.5, 60.0]).",
                },
                "fps": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 30,
                    "description": "Capture frame rate (clamped to [1, 30]).",
                },
                "max_width": {
                    "type": "integer",
                    "default": 640,
                    "minimum": 320,
                    "maximum": 1280,
                    "description": "Maximum frame width in pixels; height preserves aspect ratio and rounds down to an even integer.",
                },
                "target": {
                    "type": "string",
                    "enum": ["auto", "pie", "editor"],
                    "default": "auto",
                    "description": "Viewport capture target (auto prefers PIE, falls back to Editor viewport).",
                },
                "include_ui": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include UMG/Slate UI overlay when supported by the backend.",
                },
                "include_audio": {
                    "type": "boolean",
                    "default": False,
                    "description": "Capture main submix audio as WAV and mux into MP4 (opt-in).",
                },
                "backend": {
                    "type": "string",
                    "enum": ["auto", "agentframework", "canvas_stream"],
                    "default": "auto",
                    "description": "Capture backend selection.",
                },
                "format": {
                    "type": "string",
                    "enum": ["auto", "mp4", "contact_sheet", "keyframes", "mp4_and_contact_sheet"],
                    "default": "auto",
                    "description": "Output format ('auto' respects active client profile; explicit values override it).",
                },
                "output_name": {
                    "type": "string",
                    "description": "Optional safe slug (A-Z, a-z, 0-9, _, -) for the capture folder.",
                },
                "keep_frames": {
                    "type": "boolean",
                    "default": False,
                    "description": "Retain raw PNG frames after MP4 encoding succeeds (always retained on failure or format='keyframes').",
                },
            },
        },
    },
    {
        "name": "start_viewport_video",
        "description": (
            "Start a bounded viewport video recording session so the agent can drive PIE inputs, "
            "Slate clicks, or actor UFunctions before calling stop_viewport_video."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["auto", "pie", "editor"],
                    "default": "auto",
                },
                "fps": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 30,
                },
                "max_width": {
                    "type": "integer",
                    "default": 640,
                    "minimum": 320,
                    "maximum": 1280,
                },
                "max_duration_seconds": {
                    "type": "number",
                    "default": 30.0,
                    "minimum": 0.5,
                    "maximum": 60.0,
                },
                "include_ui": {
                    "type": "boolean",
                    "default": True,
                },
                "include_audio": {
                    "type": "boolean",
                    "default": False,
                },
                "backend": {
                    "type": "string",
                    "enum": ["auto", "agentframework", "canvas_stream"],
                    "default": "auto",
                },
                "output_name": {
                    "type": "string",
                    "default": "",
                },
            },
        },
    },
    {
        "name": "stop_viewport_video",
        "description": (
            "Stop the active viewport video recording session, encode clip.mp4 if requested "
            "(via ffmpeg or UE 5.9 MediaJobStart), build contact_sheet.jpg when needed, and return "
            "profile-appropriate metadata + resource_link or image content blocks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["auto", "mp4", "contact_sheet", "keyframes", "mp4_and_contact_sheet"],
                    "default": "auto",
                },
                "contact_sheet_columns": {
                    "type": "integer",
                    "default": 4,
                    "minimum": 1,
                    "maximum": 8,
                },
                "contact_sheet_max_tiles": {
                    "type": "integer",
                    "default": 12,
                    "minimum": 1,
                    "maximum": 36,
                },
                "keep_frames": {
                    "type": "boolean",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "extract_video_contact_sheet",
        "description": (
            "Extract evenly spaced frames from an existing video file (.mp4) via UE 5.9 MediaJobStart "
            "or local ffmpeg and stitch them into a timestamped JPEG contact sheet."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "video_path": {
                    "type": "string",
                    "description": "Absolute path to an existing video file.",
                },
                "columns": {
                    "type": "integer",
                    "default": 4,
                    "minimum": 1,
                    "maximum": 8,
                },
                "max_tiles": {
                    "type": "integer",
                    "default": 12,
                    "minimum": 1,
                    "maximum": 36,
                },
                "return_inline_image": {
                    "type": "boolean",
                    "default": True,
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional absolute output JPEG path.",
                },
            },
            "required": ["video_path"],
        },
    },
]

BRIDGE_TOOL_NAMES = frozenset(t["name"] for t in BRIDGE_TOOLS)


@dataclass
class _ActiveSession:
    backend: str
    session_id: str
    output_dir: Path
    frames_dir: Path
    frame_pattern: str
    fps: int
    max_width: int
    target: str
    include_ui: bool
    include_audio: bool
    started_at: float
    task: Optional[asyncio.Task[Dict[str, Any]]] = None
    stop_event: Optional[asyncio.Event] = None
    warnings: List[str] = field(default_factory=list)


_active_session: Optional[_ActiveSession] = None
_session_lock = asyncio.Lock()


def _require_pil() -> None:
    if Image is None or ImageDraw is None:
        raise RuntimeError("Pillow is required for video capture frame processing. Install Pillow>=10.0.0.")


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        num = default
    return max(lo, min(hi, num))


def _clamp_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        num = default
    return max(lo, min(hi, num))


def _even_dim(value: int) -> int:
    return max(2, int(value) & ~1)


def _compute_target_size(src_w: int, src_h: int, max_width: int) -> Tuple[int, int]:
    if src_w <= 0 or src_h <= 0:
        raise ValueError(f"Invalid frame dimensions: {src_w}x{src_h}")
    if src_w > max_width:
        scale = max_width / float(src_w)
        out_w = max_width
        out_h = max(2, int(src_h * scale))
    else:
        out_w = src_w
        out_h = src_h
    return _even_dim(out_w), _even_dim(out_h)


def _sanitize_slug(output_name: str) -> str:
    slug = (output_name or "").strip()
    if not slug:
        return ""
    if ".." in slug or "/" in slug or "\\" in slug or not _SAFE_SLUG_RE.match(slug):
        raise ValueError(
            f"Invalid output_name '{output_name}'. Use 1-64 characters matching [A-Za-z0-9_-] with no path separators."
        )
    return slug


def _make_session_id(output_name: str = "") -> str:
    slug = _sanitize_slug(output_name)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    suffix = uuid.uuid4().hex[:6]
    if slug:
        return f"{stamp}_{slug}_{suffix}"
    return f"{stamp}_{suffix}"


def _resolve_capture_root() -> Path:
    explicit = os.environ.get("UE_CAPTURE_DIR", "").strip()
    if explicit:
        root = Path(explicit)
        root.mkdir(parents=True, exist_ok=True)
        return root

    candidate = Path.cwd() / "Saved" / "AgentCaptures"
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate
    except OSError:
        fallback = Path(tempfile.gettempdir()) / "AgentCaptures"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _prune_old_sessions(capture_root: Path, max_keep: int = MAX_RETAINED_SESSIONS) -> None:
    try:
        if not capture_root.exists():
            return
        dirs = [p for p in capture_root.iterdir() if p.is_dir()]
        if len(dirs) < max_keep:
            return
        dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        keep_count = max(0, max_keep - 1)
        for stale in dirs[keep_count:]:
            shutil.rmtree(stale, ignore_errors=True)
    except OSError as exc:
        print(f"[video_capture] Warning: failed pruning old captures under {capture_root}: {exc}", file=sys.stderr)


def _resolve_target_cpp(target: str) -> str:
    t = (target or "auto").strip().lower()
    if t == "pie":
        return "PIE"
    if t == "editor":
        return "EditorViewport"
    return "Auto"


def _resolve_effective_format(requested_format: str, profile: Dict[str, Any]) -> str:
    fmt = (requested_format or "auto").strip().lower()
    if fmt != "auto":
        return fmt
    if profile.get("video_support", False):
        return "mp4"
    if profile.get("image_support", False):
        fallback = str(profile.get("video_fallback", "contact_sheet")).strip().lower()
        return fallback if fallback in {"contact_sheet", "keyframes", "metadata_only"} else "contact_sheet"
    return "metadata_only"


def _text_result(text: str, is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _extract_mcp_text(resp: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Return (text, error_message) from a UE 5.9 MCP tools/call response."""
    if resp is None:
        return None, "Unreal Engine 5.9 MCP Server is not connected."
    if "error" in resp:
        err = resp["error"]
        return None, err.get("message", str(err)) if isinstance(err, dict) else str(err)
    result = resp.get("result")
    if not isinstance(result, dict):
        return None, "Malformed MCP tool result."
    texts: List[str] = []
    for item in result.get("content", []):
        if isinstance(item, dict) and item.get("type") == "text":
            texts.append(str(item.get("text", "")))
    combined = "\n".join(texts).strip()
    if result.get("isError"):
        return None, combined or "Upstream tool reported an error."
    return combined, None


def _extract_tool_json(resp: Optional[Dict[str, Any]]) -> Tuple[Optional[Any], Optional[str]]:
    """Parse JSON from a UE 5.9 tools/call response, unwrapping {"returnValue": ...}."""
    text, err = _extract_mcp_text(resp)
    if err is not None:
        return None, err
    if not text:
        return {}, None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None, f"Expected JSON response from tool, got: {text[:300]}"
    if isinstance(parsed, dict) and "returnValue" in parsed:
        ret = parsed["returnValue"]
        if isinstance(ret, str):
            stripped = ret.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    return json.loads(stripped), None
                except json.JSONDecodeError:
                    pass
        return ret, None
    return parsed, None


def _normalize_cpp_keys(data: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize PascalCase UE USTRUCT fields to snake_case dict keys alongside originals."""
    def _val(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if k in data:
                return data[k]
        return default

    return {
        "session_id": _val("SessionId", "session_id", default=""),
        "output_directory": _val("OutputDirectory", "output_directory", default=""),
        "capture_target": _val("CaptureTarget", "capture_target", default=""),
        "video_path": _val("VideoPath", "video_path", default=""),
        "contact_sheet_path": _val("ContactSheetPath", "contact_sheet_path", default=""),
        "frame_pattern": _val("FramePattern", "frame_pattern", default=""),
        "audio_path": _val("AudioPath", "audio_path", default=""),
        "frame_count": int(_val("FrameCount", "frame_count", default=0) or 0),
        "width": int(_val("Width", "width", default=0) or 0),
        "height": int(_val("Height", "height", default=0) or 0),
        "actual_fps": float(_val("ActualFps", "actual_fps", default=0.0) or 0.0),
        "duration_seconds": float(_val("DurationSeconds", "duration_seconds", default=0.0) or 0.0),
        "encoder_used": _val("EncoderUsed", "encoder_used", default=""),
        "warning": _val("Warning", "warning", default=""),
    }


def _find_ffmpeg() -> Optional[str]:
    env_path = os.environ.get("AGENTFRAMEWORK_FFMPEG_PATH", "").strip()
    if env_path and os.path.isfile(env_path):
        return env_path
    return shutil.which("ffmpeg")


async def _detect_capabilities(ue_client: Any, native_tools: Sequence[str]) -> Dict[str, Any]:
    native_set = set(native_tools)
    has_call_tool = "call_tool" in native_set
    has_list_toolsets = "list_toolsets" in native_set
    has_canvas_stream = "StartViewportStream" in native_set and "StopViewportStream" in native_set
    has_media_job = "MediaJobStart" in native_set and "MediaJobStatus" in native_set

    af_available = False
    af_flattened: Dict[str, str] = {}
    if has_call_tool and has_list_toolsets:
        resp = await ue_client.request(
            "tools/call",
            {"name": "list_toolsets", "arguments": {}},
            timeout=10.0,
        )
        text, err = _extract_mcp_text(resp)
        if not err and text and AF_TOOLSET_NAME in text:
            af_available = True
    else:
        for tool_name in ("StartVideoCapture", "StopVideoCapture", "GetVideoCaptureStatus", "CaptureViewportClip"):
            for candidate in native_set:
                if candidate == tool_name or candidate.endswith(f"_{tool_name}") or candidate.endswith(f".{tool_name}"):
                    af_flattened[tool_name] = candidate
                    break
        af_available = "StartVideoCapture" in af_flattened and "StopVideoCapture" in af_flattened

    return {
        "has_call_tool": has_call_tool,
        "has_canvas_stream": has_canvas_stream,
        "has_media_job": has_media_job,
        "af_available": af_available,
        "af_flattened": af_flattened,
    }


async def _call_af_tool(
    ue_client: Any,
    caps: Dict[str, Any],
    tool_name: str,
    arguments: Dict[str, Any],
    timeout: float = 120.0,
) -> Tuple[Optional[Any], Optional[str]]:
    if caps.get("has_call_tool"):
        resp = await ue_client.request(
            "tools/call",
            {
                "name": "call_tool",
                "arguments": {
                    "toolset_name": AF_TOOLSET_NAME,
                    "tool_name": tool_name,
                    "arguments": arguments,
                },
            },
            timeout=timeout,
        )
    else:
        mapped = caps.get("af_flattened", {}).get(tool_name)
        if not mapped:
            return None, f"AgentFrameworkVideoCaptureToolset tool '{tool_name}' is not available."
        resp = await ue_client.request(
            "tools/call",
            {"name": mapped, "arguments": arguments},
            timeout=timeout,
        )
    return _extract_tool_json(resp)


async def _encode_sequence_via_media_job(
    ue_client: Any,
    frame_pattern: str,
    fps: float,
    output_mp4: str,
    audio_path: Optional[str] = None,
    cancel_event: Optional[asyncio.Event] = None,
    poll_interval: float = 0.5,
    timeout: float = 120.0,
) -> str:
    payload: Dict[str, Any] = {
        "sequence": {"pattern": frame_pattern, "frameRate": float(fps)},
        "output": output_mp4,
        "audio": bool(audio_path),
    }
    if audio_path:
        payload["audioInput"] = audio_path

    start_resp = await ue_client.request(
        "tools/call",
        {"name": "MediaJobStart", "arguments": payload},
        timeout=30.0,
    )
    start_data, err = _extract_tool_json(start_resp)
    if err or not isinstance(start_data, dict) or not start_data.get("jobId"):
        raise RuntimeError(f"MediaJobStart failed: {err or start_data}")

    job_id = str(start_data["jobId"])
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("Cancelled while waiting for MediaJob.")
            if time.monotonic() > deadline:
                raise TimeoutError(f"MediaJob '{job_id}' timed out after {timeout:.0f}s.")

            status_resp = await ue_client.request(
                "tools/call",
                {"name": "MediaJobStatus", "arguments": {"jobId": job_id}},
                timeout=15.0,
            )
            status_data, s_err = _extract_tool_json(status_resp)
            if s_err or not isinstance(status_data, dict):
                raise RuntimeError(f"MediaJobStatus failed: {s_err or status_data}")

            state = str(status_data.get("state", "")).lower()
            if state == "done":
                outputs = status_data.get("outputs") or []
                return str(outputs[0]) if outputs else output_mp4
            if state in {"failed", "cancelled"}:
                raise RuntimeError(f"MediaJob '{job_id}' ended with state '{state}': {status_data.get('error', '')}")

            await asyncio.sleep(poll_interval)
    except asyncio.CancelledError:
        try:
            await ue_client.request(
                "tools/call",
                {"name": "MediaJobCancel", "arguments": {"jobId": job_id}},
                timeout=5.0,
            )
        except Exception:
            pass
        raise


def _encode_sequence_via_ffmpeg(
    ffmpeg_path: str,
    frame_pattern: str,
    fps: float,
    output_mp4: str,
    audio_path: Optional[str] = None,
    timeout: float = 90.0,
) -> str:
    cmd = [
        ffmpeg_path,
        "-y",
        "-framerate",
        f"{max(1.0, float(fps)):.3f}",
        "-i",
        frame_pattern,
    ]
    if audio_path and os.path.isfile(audio_path):
        cmd.extend(["-i", audio_path, "-c:a", "aac", "-shortest"])
    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            output_mp4,
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if proc.returncode != 0 or not os.path.isfile(output_mp4):
        stderr_tail = (proc.stderr or proc.stdout or "")[-500:]
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}): {stderr_tail}")
    return output_mp4


async def _encode_frames_to_mp4(
    ue_client: Any,
    caps: Dict[str, Any],
    frame_pattern: str,
    fps: float,
    output_mp4: str,
    audio_path: Optional[str] = None,
    cancel_event: Optional[asyncio.Event] = None,
) -> Tuple[str, str, str]:
    """Return (video_path, encoder_used, warning)."""
    warnings: List[str] = []
    if caps.get("has_media_job"):
        try:
            out = await _encode_sequence_via_media_job(
                ue_client,
                frame_pattern=frame_pattern,
                fps=fps,
                output_mp4=output_mp4,
                audio_path=audio_path,
                cancel_event=cancel_event,
            )
            return out, "media_job", ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            warnings.append(f"MediaJobStart failed: {exc}")

    ffmpeg_path = _find_ffmpeg()
    if ffmpeg_path:
        try:
            out = await asyncio.to_thread(
                _encode_sequence_via_ffmpeg,
                ffmpeg_path,
                frame_pattern,
                fps,
                output_mp4,
                audio_path,
            )
            return out, "ffmpeg", "; ".join(warnings)
        except Exception as exc:
            warnings.append(f"ffmpeg failed: {exc}")
    else:
        warnings.append("Neither MediaJobStart nor ffmpeg was available to encode MP4.")

    return "", "none_frames_only", "; ".join(warnings)


def _select_indices(total: int, max_count: int) -> List[int]:
    if total <= 0 or max_count <= 0:
        return []
    if total <= max_count:
        return list(range(total))
    if max_count == 1:
        return [0]
    return [round(i * (total - 1) / (max_count - 1)) for i in range(max_count)]


def _save_jpeg_bounded(img: "Image.Image", output_path: Path, max_bytes: int = MAX_CONTACT_SHEET_BYTES) -> bytes:
    last_bytes = b""
    for quality in (85, 72, 60, 48):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        last_bytes = buf.getvalue()
        if len(last_bytes) <= max_bytes:
            break
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(last_bytes)
    return last_bytes


def build_contact_sheet(
    frame_paths: Sequence[Path],
    output_jpg: Path,
    columns: int = 4,
    max_tiles: int = 12,
    fps: float = 10.0,
    max_sheet_width: int = MAX_CONTACT_SHEET_WIDTH,
) -> Tuple[Path, int]:
    """Stitch evenly sampled frames into a timestamped JPEG contact sheet."""
    _require_pil()
    if not frame_paths:
        raise ValueError("No frames available to build a contact sheet.")

    cols = max(1, min(8, int(columns)))
    indices = _select_indices(len(frame_paths), max(1, min(36, int(max_tiles))))
    cols = min(cols, len(indices))
    rows = (len(indices) + cols - 1) // cols

    with Image.open(frame_paths[indices[0]]) as first:
        src_w, src_h = first.size

    tile_w = max(80, min(src_w, max_sheet_width // cols))
    tile_h = max(45, int(round(src_h * (tile_w / float(src_w)))))
    pad = 4
    sheet_w = cols * tile_w + (cols + 1) * pad
    sheet_h = rows * tile_h + (rows + 1) * pad

    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 18, 22))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()
    safe_fps = fps if fps > 0 else 10.0

    for tile_idx, frame_idx in enumerate(indices):
        r = tile_idx // cols
        c = tile_idx % cols
        x0 = pad + c * (tile_w + pad)
        y0 = pad + r * (tile_h + pad)
        with Image.open(frame_paths[frame_idx]) as im:
            tile = im.convert("RGB").resize((tile_w, tile_h), Image.Resampling.BILINEAR)
        sheet.paste(tile, (x0, y0))

        timestamp = frame_idx / safe_fps
        label = f"{timestamp:.1f}s"
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.rectangle([x0 + 4, y0 + 4, x0 + tw + 12, y0 + th + 10], fill=(0, 0, 0))
        draw.text((x0 + 8, y0 + 6), label, fill=(255, 255, 255), font=font)

    if sheet.width > max_sheet_width:
        scale = max_sheet_width / float(sheet.width)
        sheet = sheet.resize((max_sheet_width, max(2, int(sheet.height * scale))), Image.Resampling.BILINEAR)

    _save_jpeg_bounded(sheet, output_jpg, MAX_CONTACT_SHEET_BYTES)
    return output_jpg, len(indices)


def _list_session_frames(frames_dir: Path) -> List[Path]:
    if not frames_dir.exists():
        return []
    return sorted(p for p in frames_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png")


def _encode_inline_jpeg(path: Path, max_width: int = 640, quality: int = 80) -> Dict[str, Any]:
    _require_pil()
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        if rgb.width > max_width:
            scale = max_width / float(rgb.width)
            rgb = rgb.resize((max_width, max(2, int(rgb.height * scale))), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return {
        "type": "image",
        "mimeType": "image/jpeg",
        "data": base64.b64encode(buf.getvalue()).decode("ascii"),
    }


def _cleanup_frames_if_allowed(
    frames_dir: Path,
    video_path: str,
    keep_frames: bool,
    effective_format: str,
) -> None:
    if keep_frames or effective_format == "keyframes":
        return
    if not video_path or not os.path.isfile(video_path):
        return
    if frames_dir.exists():
        shutil.rmtree(frames_dir, ignore_errors=True)


async def read_canvas_stream_frame(reader: asyncio.StreamReader) -> Tuple[int, int, int, bytes]:
    """Read one pull-protocol frame from UE 5.9 UnrealCanvasViewportStreamer.

    Wire layout (little-endian):
      [proto:u8=0x02][proto_version:u8=2][frame_id:u32]
      [W:u32][H:u32][color_len:u32][color_rgba]
      [flags:u8]
      if flags & 0x01: depth pass   ([w:u32][h:u32][len:u32][bytes])
      if flags & 0x02: normal pass  ([w:u32][h:u32][len:u32][bytes])
      if flags & 0x04: matte pass   ([w:u32][h:u32][len:u32][bytes])
      if flags & 0x10: annotations  ([w:u32][h:u32][len:u32][bytes])
      if flags & 0x20: annot json   ([len:u32][utf8])
      if flags & 0x40: camera block ([len:u32][payload])
    """
    hdr = await reader.readexactly(6)
    proto, version, frame_id = struct.unpack("<BBI", hdr)
    if proto != 0x02:
        raise ValueError(f"Unexpected StartViewportStream protocol byte: 0x{proto:02x} (expected 0x02)")
    if version != 2:
        raise ValueError(f"Unsupported StartViewportStream proto_version: {version} (expected 2)")

    color_hdr = await reader.readexactly(12)
    width, height, color_len = struct.unpack("<III", color_hdr)
    expected_len = width * height * 4
    if color_len != expected_len:
        raise ValueError(f"Invalid color_len {color_len} for {width}x{height} RGBA (expected {expected_len})")
    color_rgba = await reader.readexactly(color_len)

    (flags,) = struct.unpack("<B", await reader.readexactly(1))

    # Skip optional image passes in exact wire order so stream remains synchronized.
    for bit in (0x01, 0x02, 0x04, 0x10):
        if flags & bit:
            _pw, _ph, plen = struct.unpack("<III", await reader.readexactly(12))
            if plen > 0:
                await reader.readexactly(plen)

    # Skip annotation JSON sidecar.
    if flags & 0x20:
        (jlen,) = struct.unpack("<I", await reader.readexactly(4))
        if jlen > 0:
            await reader.readexactly(jlen)

    # Skip camera metadata block.
    if flags & 0x40:
        (clen,) = struct.unpack("<I", await reader.readexactly(4))
        if clen > 0:
            await reader.readexactly(clen)

    return frame_id, width, height, color_rgba


async def _capture_canvas_stream(
    ue_client: Any,
    session_id: str,
    output_dir: Path,
    frames_dir: Path,
    duration_seconds: float,
    fps: int,
    max_width: int,
    stop_event: Optional[asyncio.Event] = None,
    cancel_event: Optional[asyncio.Event] = None,
    host: str = "127.0.0.1",
) -> Dict[str, Any]:
    _require_pil()
    frames_dir.mkdir(parents=True, exist_ok=True)
    frame_pattern = str((frames_dir / "frame_%06d.png").resolve())

    start_resp = await ue_client.request(
        "tools/call",
        {
            "name": "StartViewportStream",
            "arguments": {
                "width": max_width,
                "height": max_width,
                "fps": fps,
                "enable_color": True,
                "enable_depth": False,
                "enable_normal": False,
                "enable_stencil": False,
            },
        },
        timeout=15.0,
    )
    start_data, err = _extract_tool_json(start_resp)
    if err or not isinstance(start_data, dict):
        raise RuntimeError(f"StartViewportStream failed: {err or start_data}")

    port = int(start_data.get("port", 9880))
    writer: Optional[asyncio.StreamWriter] = None
    frame_count = 0
    out_w = 0
    out_h = 0
    warnings: List[str] = []
    started = time.monotonic()
    interval = 1.0 / float(max(1, fps))

    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
        next_frame_at = started
        while frame_count < MAX_FRAMES_PER_SESSION:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError("canvas_stream capture cancelled.")
            if stop_event is not None and stop_event.is_set():
                break
            elapsed = time.monotonic() - started
            if elapsed >= duration_seconds:
                break

            now = time.monotonic()
            if now < next_frame_at:
                sleep_for = min(0.05, next_frame_at - now)
                await asyncio.sleep(sleep_for)
                continue

            writer.write(b"\x01")
            await writer.drain()

            remaining = max(1.0, min(5.0, duration_seconds - (time.monotonic() - started) + 2.0))
            _fid, width, height, color_rgba = await asyncio.wait_for(
                read_canvas_stream_frame(reader),
                timeout=remaining,
            )

            target_w, target_h = _compute_target_size(width, height, max_width)
            img = Image.frombytes("RGBA", (width, height), color_rgba).convert("RGB")
            if (target_w, target_h) != img.size:
                img = img.resize((target_w, target_h), Image.Resampling.BILINEAR)
            frame_path = frames_dir / f"frame_{frame_count:06d}.png"
            img.save(frame_path, format="PNG")
            out_w, out_h = target_w, target_h
            frame_count += 1

            next_frame_at += interval
            if next_frame_at < time.monotonic() - interval:
                next_frame_at = time.monotonic()
    except asyncio.TimeoutError:
        if frame_count == 0:
            raise RuntimeError(f"Timed out waiting for frames from StartViewportStream on {host}:{port}.")
        warnings.append("Timed out waiting for trailing frame from StartViewportStream.")
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        try:
            await ue_client.request(
                "tools/call",
                {"name": "StopViewportStream", "arguments": {}},
                timeout=10.0,
            )
        except Exception as exc:
            warnings.append(f"StopViewportStream cleanup warning: {exc}")

    actual_duration = max(0.001, time.monotonic() - started)
    actual_fps = frame_count / actual_duration if frame_count > 0 else 0.0
    if frame_count > 0 and actual_fps < fps * 0.5:
        warnings.append(f"Captured at {actual_fps:.1f} FPS (target {fps} FPS).")

    return {
        "session_id": session_id,
        "output_directory": str(output_dir.resolve()),
        "capture_target": "EditorViewport",
        "video_path": "",
        "contact_sheet_path": "",
        "frame_pattern": frame_pattern,
        "audio_path": "",
        "frame_count": frame_count,
        "width": out_w,
        "height": out_h,
        "actual_fps": round(actual_fps, 2),
        "duration_seconds": round(actual_duration, 3),
        "encoder_used": "none_frames_only",
        "warning": "; ".join(warnings),
    }


def format_video_tool_result(
    meta: Dict[str, Any],
    profile: Dict[str, Any],
    requested_format: str = "auto",
    frame_paths: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    """Shape capture metadata and artifacts into an MCP 2025-11-25 result respecting profile."""
    effective_format = _resolve_effective_format(requested_format, profile)
    video_path = str(meta.get("video_path") or "")
    contact_sheet_path = str(meta.get("contact_sheet_path") or "")
    has_video_file = bool(video_path and os.path.isfile(video_path))
    has_sheet_file = bool(contact_sheet_path and os.path.isfile(contact_sheet_path))

    video_allowed = bool(profile.get("video_support", False))
    image_allowed = profile.get("image_support", True) is not False

    wants_mp4 = effective_format in {"mp4", "mp4_and_contact_sheet"}
    wants_sheet = effective_format in {"contact_sheet", "mp4_and_contact_sheet"}
    wants_keyframes = effective_format == "keyframes"

    if wants_mp4 and has_video_file and video_allowed:
        hint = "Read video_path with read_file to watch the clip."
    elif wants_sheet and has_sheet_file and image_allowed:
        hint = "Inspect the inline contact_sheet.jpg image (video_path saved on disk for human review)."
    elif wants_keyframes and image_allowed:
        hint = "Inspect the inline keyframe images (video_path saved on disk if encoded)."
    else:
        hint = "Text metadata only for the active client profile."

    payload: Dict[str, Any] = {
        "session_id": meta.get("session_id", ""),
        "backend": meta.get("backend", ""),
        "capture_target": meta.get("capture_target", ""),
        "format": effective_format,
        "video_path": video_path or None,
        "contact_sheet_path": contact_sheet_path or None,
        "audio_path": meta.get("audio_path") or None,
        "has_audio": bool(meta.get("audio_path")),
        "frame_count": int(meta.get("frame_count", 0) or 0),
        "width": int(meta.get("width", 0) or 0),
        "height": int(meta.get("height", 0) or 0),
        "fps": meta.get("fps"),
        "actual_fps": meta.get("actual_fps"),
        "duration_seconds": meta.get("duration_seconds"),
        "encoder_used": meta.get("encoder_used", ""),
        "warnings": [w for w in str(meta.get("warning") or "").split("; ") if w],
        "hint": hint,
    }

    content: List[Dict[str, Any]] = []
    if wants_keyframes and image_allowed and frame_paths:
        selected = [frame_paths[i] for i in _select_indices(len(frame_paths), MAX_INLINE_KEYFRAMES)]
        payload["keyframes"] = [str(p) for p in selected]
        content.append({"type": "text", "text": json.dumps(payload, indent=2)})
        for kp in selected:
            if kp.is_file():
                content.append(_encode_inline_jpeg(kp))
        return {"content": content, "isError": False}

    content.append({"type": "text", "text": json.dumps(payload, indent=2)})

    if wants_mp4 and has_video_file and video_allowed:
        vp = Path(video_path).resolve()
        content.append(
            {
                "type": "resource_link",
                "uri": vp.as_uri(),
                "name": vp.name,
                "mimeType": "video/mp4",
            }
        )

    if wants_sheet and has_sheet_file and image_allowed:
        sheet_bytes = Path(contact_sheet_path).read_bytes()
        content.append(
            {
                "type": "image",
                "mimeType": "image/jpeg",
                "data": base64.b64encode(sheet_bytes).decode("ascii"),
            }
        )

    return {"content": content, "isError": False}


async def _finalize_outputs(
    raw_meta: Dict[str, Any],
    backend: str,
    requested_fps: int,
    requested_format: str,
    profile: Dict[str, Any],
    ue_client: Any,
    caps: Dict[str, Any],
    columns: int = 4,
    max_tiles: int = 12,
    keep_frames: bool = False,
    cancel_event: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    effective_format = _resolve_effective_format(requested_format, profile)
    meta = dict(raw_meta)
    meta["backend"] = backend
    meta["fps"] = requested_fps

    warnings = [w for w in str(meta.get("warning") or "").split("; ") if w]
    output_dir = Path(meta["output_directory"]) if meta.get("output_directory") else None
    frame_pattern = str(meta.get("frame_pattern") or "")
    frames_dir = Path(frame_pattern).parent if frame_pattern else (output_dir / "frames" if output_dir else Path())
    if output_dir is None:
        if frame_pattern:
            output_dir = frames_dir.parent
        elif meta.get("video_path"):
            output_dir = Path(str(meta["video_path"])).parent
    frame_paths = _list_session_frames(frames_dir) if frame_pattern or meta.get("output_directory") else []

    needs_mp4 = effective_format in {"mp4", "mp4_and_contact_sheet"} or (
        effective_format == "contact_sheet" and not meta.get("video_path") and bool(frame_pattern)
    )
    if needs_mp4 and not meta.get("video_path") and frame_pattern and frame_paths and output_dir is not None:
        encode_fps = float(meta.get("actual_fps") or requested_fps)
        if encode_fps < 1.0:
            encode_fps = float(requested_fps)
        output_mp4 = str((output_dir / "clip.mp4").resolve())
        audio_path = str(meta.get("audio_path") or "") or None
        video_path, encoder_used, enc_warn = await _encode_frames_to_mp4(
            ue_client,
            caps,
            frame_pattern=frame_pattern,
            fps=encode_fps,
            output_mp4=output_mp4,
            audio_path=audio_path,
            cancel_event=cancel_event,
        )
        if video_path:
            meta["video_path"] = video_path
            meta["encoder_used"] = encoder_used
        if enc_warn:
            warnings.append(enc_warn)

    needs_sheet = effective_format in {"contact_sheet", "mp4_and_contact_sheet"} or (
        not profile.get("video_support", False) and profile.get("image_support", False)
    )
    if needs_sheet and not meta.get("contact_sheet_path") and frame_paths and output_dir is not None:
        try:
            sheet_path, _tiles = await asyncio.to_thread(
                build_contact_sheet,
                frame_paths,
                output_dir / "contact_sheet.jpg",
                columns,
                max_tiles,
                float(meta.get("actual_fps") or requested_fps),
            )
            meta["contact_sheet_path"] = str(sheet_path.resolve())
        except Exception as exc:
            warnings.append(f"Contact sheet generation failed: {exc}")

    # Load keyframe list before optional frame cleanup.
    kept_frame_paths = list(frame_paths) if effective_format == "keyframes" else []

    if frames_dir:
        _cleanup_frames_if_allowed(
            frames_dir,
            video_path=str(meta.get("video_path") or ""),
            keep_frames=keep_frames,
            effective_format=effective_format,
        )

    meta["warning"] = "; ".join(warnings)
    return format_video_tool_result(
        meta,
        profile=profile,
        requested_format=requested_format,
        frame_paths=kept_frame_paths,
    )


async def _handle_record_viewport_video(
    args: Dict[str, Any],
    ue_client: Any,
    profile: Dict[str, Any],
    caps: Dict[str, Any],
    cancel_event: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    duration = _clamp_float(args.get("duration_seconds"), 5.0, 0.5, 60.0)
    fps = _clamp_int(args.get("fps"), 10, 1, 30)
    max_width = _even_dim(_clamp_int(args.get("max_width"), 640, 320, 1280))
    target = str(args.get("target", "auto")).lower()
    include_ui = bool(args.get("include_ui", True))
    include_audio = bool(args.get("include_audio", False))
    backend_req = str(args.get("backend", "auto")).lower()
    requested_format = str(args.get("format", "auto")).lower()
    output_name = _sanitize_slug(str(args.get("output_name", "") or ""))
    keep_frames = bool(args.get("keep_frames", False))

    effective_format = _resolve_effective_format(requested_format, profile)
    want_sheet = effective_format in {"contact_sheet", "mp4_and_contact_sheet"}
    cpp_keep_frames = keep_frames or effective_format == "keyframes" or not caps.get("has_media_job")

    if backend_req == "auto":
        if caps["af_available"]:
            backend = "agentframework"
        elif caps["has_canvas_stream"]:
            backend = "canvas_stream"
        else:
            return _text_result(
                "No video capture backend available: neither AgentFrameworkVideoCaptureToolset nor StartViewportStream is registered.",
                is_error=True,
            )
    elif backend_req == "agentframework":
        if not caps["af_available"]:
            return _text_result(f"Backend 'agentframework' unavailable ({AF_TOOLSET_NAME} not registered).", is_error=True)
        backend = "agentframework"
    else:
        if not caps["has_canvas_stream"]:
            return _text_result("Backend 'canvas_stream' unavailable (StartViewportStream not registered).", is_error=True)
        backend = "canvas_stream"

    if backend == "agentframework":
        raw_res, err = await _call_af_tool(
            ue_client,
            caps,
            "CaptureViewportClip",
            {
                "DurationSeconds": min(30.0, duration),
                "CaptureTarget": _resolve_target_cpp(target),
                "Fps": fps,
                "MaxWidth": max_width,
                "bIncludeUI": include_ui,
                "bIncludeAudio": include_audio,
                "bEncodeMp4": effective_format in {"mp4", "mp4_and_contact_sheet", "contact_sheet"},
                "bGenerateContactSheet": want_sheet,
                "ContactSheetColumns": 4,
                "ContactSheetMaxTiles": 12,
                "bKeepFrames": cpp_keep_frames,
                "OutputName": output_name,
            },
            timeout=max(60.0, duration + 90.0),
        )
        if err or not isinstance(raw_res, dict):
            return _text_result(f"CaptureViewportClip failed: {err or raw_res}", is_error=True)
        meta = _normalize_cpp_keys(raw_res)
    else:
        session_id = _make_session_id(output_name)
        capture_root = _resolve_capture_root()
        _prune_old_sessions(capture_root, MAX_RETAINED_SESSIONS)
        output_dir = capture_root / session_id
        frames_dir = output_dir / "frames"
        meta = await _capture_canvas_stream(
            ue_client=ue_client,
            session_id=session_id,
            output_dir=output_dir,
            frames_dir=frames_dir,
            duration_seconds=duration,
            fps=fps,
            max_width=max_width,
            cancel_event=cancel_event,
        )

    return await _finalize_outputs(
        raw_meta=meta,
        backend=backend,
        requested_fps=fps,
        requested_format=requested_format,
        profile=profile,
        ue_client=ue_client,
        caps=caps,
        keep_frames=keep_frames,
        cancel_event=cancel_event,
    )


async def _handle_start_viewport_video(
    args: Dict[str, Any],
    ue_client: Any,
    caps: Dict[str, Any],
) -> Dict[str, Any]:
    global _active_session
    async with _session_lock:
        if _active_session is not None:
            return _text_result(
                f"Video capture session '{_active_session.session_id}' is already active. Call stop_viewport_video first.",
                is_error=True,
            )

        fps = _clamp_int(args.get("fps"), 10, 1, 30)
        max_width = _even_dim(_clamp_int(args.get("max_width"), 640, 320, 1280))
        max_duration = _clamp_float(args.get("max_duration_seconds"), 30.0, 0.5, 60.0)
        target = str(args.get("target", "auto")).lower()
        include_ui = bool(args.get("include_ui", True))
        include_audio = bool(args.get("include_audio", False))
        backend_req = str(args.get("backend", "auto")).lower()
        output_name = _sanitize_slug(str(args.get("output_name", "") or ""))

        if backend_req == "auto":
            if caps["af_available"]:
                backend = "agentframework"
            elif caps["has_canvas_stream"]:
                backend = "canvas_stream"
            else:
                return _text_result("No video capture backend available.", is_error=True)
        elif backend_req == "agentframework":
            if not caps["af_available"]:
                return _text_result(f"Backend 'agentframework' unavailable ({AF_TOOLSET_NAME} not registered).", is_error=True)
            backend = "agentframework"
        else:
            if not caps["has_canvas_stream"]:
                return _text_result("Backend 'canvas_stream' unavailable (StartViewportStream not registered).", is_error=True)
            backend = "canvas_stream"

        if backend == "agentframework":
            raw_res, err = await _call_af_tool(
                ue_client,
                caps,
                "StartVideoCapture",
                {
                    "CaptureTarget": _resolve_target_cpp(target),
                    "Fps": fps,
                    "MaxWidth": max_width,
                    "MaxDurationSeconds": max_duration,
                    "bIncludeUI": include_ui,
                    "bIncludeAudio": include_audio,
                    "OutputName": output_name,
                },
                timeout=30.0,
            )
            if err or not isinstance(raw_res, dict):
                return _text_result(f"StartVideoCapture failed: {err or raw_res}", is_error=True)
            session_id = str(raw_res.get("SessionId", raw_res.get("session_id", "")))
            out_dir = Path(str(raw_res.get("OutputDirectory", raw_res.get("output_directory", ""))))
            frames_dir = out_dir / "frames"
            _active_session = _ActiveSession(
                backend="agentframework",
                session_id=session_id,
                output_dir=out_dir,
                frames_dir=frames_dir,
                frame_pattern=str((frames_dir / "frame_%06d.png").resolve()),
                fps=fps,
                max_width=max_width,
                target=str(raw_res.get("CaptureTarget", target)),
                include_ui=bool(raw_res.get("bIncludeUI", include_ui)),
                include_audio=bool(raw_res.get("bIncludeAudio", include_audio)),
                started_at=time.monotonic(),
            )
            return _text_result(
                json.dumps(
                    {
                        "recording": True,
                        "backend": "agentframework",
                        "session_id": session_id,
                        "output_directory": str(out_dir),
                        "capture_target": _active_session.target,
                        "width": raw_res.get("Width", max_width),
                        "height": raw_res.get("Height", 0),
                        "fps": fps,
                        "max_duration_seconds": max_duration,
                        "include_ui": _active_session.include_ui,
                        "include_audio": _active_session.include_audio,
                    },
                    indent=2,
                )
            )

        session_id = _make_session_id(output_name)
        capture_root = _resolve_capture_root()
        _prune_old_sessions(capture_root, MAX_RETAINED_SESSIONS)
        out_dir = capture_root / session_id
        frames_dir = out_dir / "frames"
        stop_event = asyncio.Event()
        task = asyncio.create_task(
            _capture_canvas_stream(
                ue_client=ue_client,
                session_id=session_id,
                output_dir=out_dir,
                frames_dir=frames_dir,
                duration_seconds=max_duration,
                fps=fps,
                max_width=max_width,
                stop_event=stop_event,
            )
        )
        _active_session = _ActiveSession(
            backend="canvas_stream",
            session_id=session_id,
            output_dir=out_dir,
            frames_dir=frames_dir,
            frame_pattern=str((frames_dir / "frame_%06d.png").resolve()),
            fps=fps,
            max_width=max_width,
            target="EditorViewport",
            include_ui=False,
            include_audio=False,
            started_at=time.monotonic(),
            task=task,
            stop_event=stop_event,
        )
        return _text_result(
            json.dumps(
                {
                    "recording": True,
                    "backend": "canvas_stream",
                    "session_id": session_id,
                    "output_directory": str(out_dir.resolve()),
                    "capture_target": "EditorViewport",
                    "fps": fps,
                    "max_width": max_width,
                    "max_duration_seconds": max_duration,
                    "include_ui": False,
                    "include_audio": False,
                },
                indent=2,
            )
        )


async def _handle_stop_viewport_video(
    args: Dict[str, Any],
    ue_client: Any,
    profile: Dict[str, Any],
    caps: Dict[str, Any],
    cancel_event: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    global _active_session
    async with _session_lock:
        session = _active_session
        _active_session = None

    if session is None:
        return _text_result("No active viewport video capture session.", is_error=True)

    requested_format = str(args.get("format", "auto")).lower()
    columns = _clamp_int(args.get("contact_sheet_columns"), 4, 1, 8)
    max_tiles = _clamp_int(args.get("contact_sheet_max_tiles"), 12, 1, 36)
    keep_frames = bool(args.get("keep_frames", False))
    effective_format = _resolve_effective_format(requested_format, profile)

    if session.backend == "agentframework":
        raw_res, err = await _call_af_tool(
            ue_client,
            caps,
            "StopVideoCapture",
            {
                "bEncodeMp4": effective_format in {"mp4", "mp4_and_contact_sheet", "contact_sheet"},
                "bGenerateContactSheet": effective_format in {"contact_sheet", "mp4_and_contact_sheet"},
                "ContactSheetColumns": columns,
                "ContactSheetMaxTiles": max_tiles,
                "bKeepFrames": keep_frames or effective_format == "keyframes",
            },
            timeout=120.0,
        )
        if err or not isinstance(raw_res, dict):
            return _text_result(f"StopVideoCapture failed: {err or raw_res}", is_error=True)
        meta = _normalize_cpp_keys(raw_res)
    else:
        if session.stop_event is not None:
            session.stop_event.set()
        if session.task is None:
            return _text_result("Active canvas_stream session had no capture task.", is_error=True)
        meta = await session.task

    return await _finalize_outputs(
        raw_meta=meta,
        backend=session.backend,
        requested_fps=session.fps,
        requested_format=requested_format,
        profile=profile,
        ue_client=ue_client,
        caps=caps,
        columns=columns,
        max_tiles=max_tiles,
        keep_frames=keep_frames,
        cancel_event=cancel_event,
    )


async def _extract_frames_from_video(
    video_path: Path,
    temp_dir: Path,
    ue_client: Any,
    caps: Dict[str, Any],
    max_tiles: int,
    cancel_event: Optional[asyncio.Event] = None,
) -> List[Path]:
    temp_dir.mkdir(parents=True, exist_ok=True)
    if caps.get("has_media_job"):
        payload = {
            "input": str(video_path.resolve()),
            "outputSequence": {"dir": str(temp_dir.resolve()), "pattern": "tile_%06d.png"},
        }
        start_resp = await ue_client.request("tools/call", {"name": "MediaJobStart", "arguments": payload}, timeout=30.0)
        start_data, err = _extract_tool_json(start_resp)
        if not err and isinstance(start_data, dict) and start_data.get("jobId"):
            job_id = str(start_data["jobId"])
            deadline = time.monotonic() + 120.0
            try:
                while time.monotonic() < deadline:
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError("Cancelled contact sheet frame extraction.")
                    st_resp = await ue_client.request(
                        "tools/call",
                        {"name": "MediaJobStatus", "arguments": {"jobId": job_id}},
                        timeout=15.0,
                    )
                    st_data, s_err = _extract_tool_json(st_resp)
                    if s_err or not isinstance(st_data, dict):
                        break
                    state = str(st_data.get("state", "")).lower()
                    if state == "done":
                        frames = _list_session_frames(temp_dir)
                        if frames:
                            return frames
                        break
                    if state in {"failed", "cancelled"}:
                        break
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                try:
                    await ue_client.request("tools/call", {"name": "MediaJobCancel", "arguments": {"jobId": job_id}}, timeout=5.0)
                except Exception:
                    pass
                raise

    ffmpeg_path = _find_ffmpeg()
    if not ffmpeg_path:
        raise RuntimeError("Neither UE 5.9 MediaJobStart nor ffmpeg is available to extract frames.")

    pattern = str((temp_dir / "tile_%06d.png").resolve())
    cmd = [ffmpeg_path, "-y", "-i", str(video_path.resolve()), "-vf", "fps=2", "-frames:v", str(max(max_tiles, 24)), pattern]
    proc = await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg frame extraction failed: {(proc.stderr or '')[-400:]}")
    return _list_session_frames(temp_dir)


async def _handle_extract_video_contact_sheet(
    args: Dict[str, Any],
    ue_client: Any,
    profile: Dict[str, Any],
    caps: Dict[str, Any],
    cancel_event: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    raw_path = str(args.get("video_path") or "").strip()
    if not raw_path:
        return _text_result("video_path is required.", is_error=True)
    video_path = Path(raw_path)
    if not video_path.is_file():
        return _text_result(f"Video file not found: {video_path}", is_error=True)

    columns = _clamp_int(args.get("columns"), 4, 1, 8)
    max_tiles = _clamp_int(args.get("max_tiles"), 12, 1, 36)
    return_inline = bool(args.get("return_inline_image", True))
    out_raw = str(args.get("output_path") or "").strip()
    output_jpg = Path(out_raw) if out_raw else video_path.with_name(f"{video_path.stem}_contact_sheet.jpg")

    with tempfile.TemporaryDirectory(prefix="ue_contact_sheet_") as tmp:
        frames = await _extract_frames_from_video(
            video_path=video_path,
            temp_dir=Path(tmp),
            ue_client=ue_client,
            caps=caps,
            max_tiles=max_tiles,
            cancel_event=cancel_event,
        )
        if not frames:
            return _text_result(f"No frames could be extracted from '{video_path}'.", is_error=True)
        sheet_path, tile_count = await asyncio.to_thread(
            build_contact_sheet,
            frames,
            output_jpg,
            columns,
            max_tiles,
            2.0,
        )

    payload = {
        "video_path": str(video_path.resolve()),
        "contact_sheet_path": str(sheet_path.resolve()),
        "tile_count": tile_count,
        "columns": columns,
        "size_bytes": sheet_path.stat().st_size,
    }
    content: List[Dict[str, Any]] = [{"type": "text", "text": json.dumps(payload, indent=2)}]
    if return_inline and profile.get("image_support", True) is not False:
        content.append(
            {
                "type": "image",
                "mimeType": "image/jpeg",
                "data": base64.b64encode(sheet_path.read_bytes()).decode("ascii"),
            }
        )
    return {"content": content, "isError": False}


async def handle_bridge_tool(
    name: str,
    args: Dict[str, Any],
    ue_client: Any,
    profile: Dict[str, Any],
    native_tools: Sequence[str] = (),
    cancel_event: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    """Dispatch a bridge-owned video capture tool call."""
    try:
        caps = await _detect_capabilities(ue_client, native_tools)
        if name == "record_viewport_video":
            return await _handle_record_viewport_video(args or {}, ue_client, profile, caps, cancel_event=cancel_event)
        if name == "start_viewport_video":
            return await _handle_start_viewport_video(args or {}, ue_client, caps)
        if name == "stop_viewport_video":
            return await _handle_stop_viewport_video(args or {}, ue_client, profile, caps, cancel_event=cancel_event)
        if name == "extract_video_contact_sheet":
            return await _handle_extract_video_contact_sheet(args or {}, ue_client, profile, caps, cancel_event=cancel_event)
        return _text_result(f"Unknown bridge tool '{name}'.", is_error=True)
    except asyncio.CancelledError:
        return _text_result(f"Tool '{name}' was cancelled.", is_error=True)
    except Exception as exc:
        return _text_result(f"Error in '{name}': {exc}", is_error=True)


def reset_active_session_for_tests() -> None:
    """Clear in-memory session pointer (used by unit tests)."""
    global _active_session
    _active_session = None
