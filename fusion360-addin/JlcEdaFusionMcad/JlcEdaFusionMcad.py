# -*- coding: utf-8 -*-
"""JLCEDA Pro <-> Autodesk Fusion 360 Bidirectional MCAD Sync Add-In (v1.0.0).

Self-contained, zero third-party dependency Fusion 360 Add-In that runs a local
RFC 6455 WebSocket server (default ws://127.0.0.1:8767) and executes all Fusion
API calls safely on Fusion's main thread via CustomEvent + Queue.

Features:
- Chunked STEP upload & import via official importManager (active design or new doc)
- Full PCB 3D geometry support (Components, Vias, Silkscreen, Signal-Layer Copper)
- Multi-board-outline filtering & optional independent per-board assembly splitting
- Automatic geometric constraints after import (switchable live without re-import):
  * planar (default): Grounds PCB substrate/vias/silkscreen/copper and attaches an
    As-Built Planar Joint to every electronic component so users can ONLY drag/rotate
    components smoothly along the PCB plane (works at any board tilt / Y-up / Z-up).
  * rigid: Creates a Rigid Group locking the entire PCB assembly & grounds it.
  * none: Leaves components unconstrained (optional board ground only).
- Board-Move Rigid-Carry Engine (during bidirectional sync):
  * Moving EITHER the top PCB assembly OR directly selecting & moving the 'Board'
    substrate model automatically carries all components & board features with the
    exact same rigid transform, keeping every component's board-relative pose 100%
    invariant and suppressing false EDA sync messages (hooked on ui.commandTerminated
    and pre-poll checks).
- Configurable up-axis (auto / Y-up / Z-up), board offset (mm) & X/Y/Z rotation (deg)
- Preserves manual board moves when re-applying placement settings
- Parametric timeline Capture Position management (single-snapshot replacement)
- Exact bidirectional EDA <-> Fusion offset mapping (move, rotate, cross-probe, delete)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import platform
import queue
import re
import statistics
import struct
import sys
import tempfile
import threading
import time
import traceback
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import adsk.core  # type: ignore
    import adsk.fusion  # type: ignore
    FUSION_AVAILABLE = True
except ImportError:
    adsk = None  # type: ignore
    FUSION_AVAILABLE = False

# ==================== Metadata & Config ====================
ADDIN_VERSION = "1.0.0"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8767
_MAX_MEMORY_LOGS = 1000
PALETTE_WIDTH = 400
PALETTE_HEIGHT = 525
PALETTE_MARGIN_RIGHT = 18
PALETTE_MARGIN_BOTTOM = 48

_CONFIG_FILE = os.path.join(os.path.expanduser("~"), "jlceda_fusion360_mcad_config.json")
_LOG_FILE = os.path.join(os.path.expanduser("~"), "jlceda_fusion360_mcad.log")
_TEMP_DIR = tempfile.gettempdir()

ATTR_GROUP = "JlcEdaMcad"
CAPTURE_NAME = "JlcEda PCB"
PLACEMENT_CAPTURE_NAME = "JlcEda Placement"
ANCHOR_COMP_NAME = "JlcEda_BoardAnchor"
RIGID_GROUP_PREFIX = "JlcEda_RigidGroup"
PLANAR_JOINT_PREFIX = "JlcEda_Planar_"

CMD_DEF_ID = "JlcEdaFusionMcadPanelCmd_v4"
LEGACY_CMD_DEF_IDS = (
    "JlcEdaFusionMcadStatusCmd_v1",
    "JlcEdaFusionMcadPanelCmd_v2",
    "JlcEdaFusionMcadPanelCmd_v3",
)
PALETTE_ID = "JlcEdaFusionMcadPalette_v4"
LEGACY_PALETTE_IDS = (
    "JlcEdaFusionMcadPalette_v1",
    "JlcEdaFusionMcadPalette_v2",
    "JlcEdaFusionMcadPalette_v3",
)
ICON_FOLDER_NAME = "jlceda_fusion_logo_v100"
CMD_NAME = "嘉立创EDA机电协同"
CMD_DESC = "点击打开或隐藏嘉立创EDA ⇄ Fusion 360 机电协同配置面板：查看版本与连接状态、极速切换「PCB 整体移动 / 器件位置编辑」、配置端口并导出日志。"
LEGACY_TOP_TOOLBARS_TO_CLEAN = ("QAT", "QATRight")
PREFERRED_PANELS = ("InsertPanel", "SolidScriptsAddinsPanel")

# ==================== Runtime Defaults ====================
DEFAULT_OPTIONS: Dict[str, Any] = {
    "importMode": "active",       # "active" | "new"
    "upAxis": "auto",             # "auto" | "y" | "z"
    "constraintMode": "rigid",    # "rigid" (board_move) | "planar" (component_move) | "none"
    "groundBoard": False,         # False in board_move so Board moves freely while all parts stay rigidly fixed on Board
    "exportByOutline": False,     # filter/split by detected board outlines
    "splitMultiBoards": False,    # off by default to avoid importing large STEPs multiple times
    "captureMode": "end",         # "end" | "auto" | "off"
    "captureDelay": 3.0,          # seconds when captureMode == "auto"
    "singleCapture": True,        # replace previous add-in snapshot
    "replaceExisting": False,     # replace previously tagged board on re-export
    "offsetX": 0.0,
    "offsetY": 0.0,
    "offsetZ": 0.0,
    "rotX": 0.0,
    "rotY": 0.0,
    "rotZ": 0.0,
}

_BOARD_FIXED_KEYWORDS = (
    "pcb",
    "board",
    "substrate",
    "fr4",
    "via",
    "vias",
    "silk",
    "silkscreen",
    "topsilkscreen",
    "bottomsilkscreen",
    "copper",
    "topcopper",
    "bottomcopper",
    "innercopper",
    "innerlayer",
    "signal",
    "wire",
    "track",
    "trace",
    "pad",
    "pads",
    "solder",
    "soldermask",
    "topsoldermask",
    "bottomsoldermask",
    "mask",
    "paste",
    "toppaste",
    "bottompaste",
    "stiffener",
    "fpcstiffener",
    "topfpcstiffener",
    "bottomfpcstiffener",
    "layer",
    "outline",
    "drill",
    "hole",
    "anchor",
    "jlceda_boardanchor",
)
_BOARD_FIXED_HEAD_SUBSTRINGS = (
    "copper",
    "silkscreen",
    "silk",
    "stiffener",
    "soldermask",
    "innerlayer",
    "substrate",
    "board",
    "outline",
    "anchor",
)
_SUBSTRATE_PREF_KEYWORDS = ("board", "pcb", "substrate", "fr4")
_DESIGNATOR_FALLBACK_RE = re.compile(r"^[A-Za-z]{1,4}\d+[A-Za-z0-9_-]*$")

# ==================== Global State ====================
_host = DEFAULT_HOST
_port = DEFAULT_PORT
_opts: Dict[str, Any] = dict(DEFAULT_OPTIONS)

designator_map: Dict[str, str] = {}
name_to_designator: Dict[str, str] = {}
# designator -> (eda_x_mm, eda_y_mm, eda_rot_deg, fx_cm, fy_cm, fz_cm, frot_deg)
_initial_offsets: Dict[str, Tuple[float, float, float, float, float, float, float]] = {}
_occ_objs: Dict[str, Any] = {}
_last_positions: Dict[str, Tuple[float, float, float]] = {}
_last_selected: set = set()
_upload_sessions: Dict[str, Dict[str, Any]] = {}
_known_component_designators: List[str] = []
_last_constraint_summary: str = ""
_last_constraint_errors: List[str] = []
_last_mapping_report: Dict[str, Any] = {}
_last_import_report: Dict[str, Any] = {}
_recent_errors: List[Dict[str, Any]] = []
_memory_logs: List[str] = []
_memory_logs_lock = threading.Lock()

# Multi-board & board-move rigid-carry state
_board_occs: List[Any] = []
_board_contexts: Dict[str, Dict[str, Any]] = {}
_designator_to_board_id: Dict[str, str] = {}
_carry_in_progress = False

monitor_enabled = False
_active_client: Optional["_WebSocketConnection"] = None
_ws_loop: Optional[asyncio.AbstractEventLoop] = None
_ws_server: Optional[Any] = None
_ws_thread: Optional[threading.Thread] = None
_ws_stopping = False

_imported_design: Optional[Any] = None
_imported_doc_name: str = ""
_last_move_time = 0.0
_importing = False
_import_stage_label: str = ""

_poll_interval_s = 1.5
_poll_active = False
_plane_guard_interval_s = 0.6
_plane_guard_active = False

_task_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()
_custom_event_id = "jlceda-mcad-sync-" + uuid.uuid4().hex[:8]
_handlers: List[Any] = []
_cmd_terminated_handler: Optional[Any] = None
_added_controls: List[Any] = []
_registered_toolbar_targets: List[str] = []
_icon_resource_folder: str = ""
_palette_ready = False
_palette_html_handler: Optional[Any] = None
_palette_close_handler: Optional[Any] = None
_palette_html_path: str = ""


# ==================== Local Config Persistence ====================
def _load_server_config() -> Tuple[str, int]:
    host = DEFAULT_HOST
    port = DEFAULT_PORT
    try:
        if os.path.exists(_CONFIG_FILE):
            with open(_CONFIG_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                h = str(raw.get("host", DEFAULT_HOST)).strip()
                if h in ("127.0.0.1", "localhost"):
                    host = "127.0.0.1"
                p = int(raw.get("port", DEFAULT_PORT))
                if 1024 <= p <= 65535:
                    port = p
    except Exception:
        pass
    return host, port


def _save_server_config(host: str, port: int) -> None:
    try:
        with open(_CONFIG_FILE, "w", encoding="utf-8") as fh:
            json.dump({"host": host, "port": port}, fh, indent=2)
    except Exception:
        pass


# ==================== Logging & AI Diagnostics (Main-Thread Safe) ====================
def _now_ms_str() -> str:
    now = time.time()
    ms = int((now - int(now)) * 1000)
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}.{ms:03d}"


def _log(msg: str) -> None:
    timestamp = _now_ms_str()
    tname = "main" if threading.current_thread() is threading.main_thread() else "ws"
    line = f"[{timestamp}] [JlcEdaMcad:{tname}] {msg}"
    with _memory_logs_lock:
        _memory_logs.append(line)
        if len(_memory_logs) > _MAX_MEMORY_LOGS:
            del _memory_logs[: len(_memory_logs) - _MAX_MEMORY_LOGS]
    try:
        with open(_LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    if FUSION_AVAILABLE:
        if tname == "main":
            _main_log(line)
        else:
            try:
                _call_main_fire(_main_log, line)
            except Exception:
                pass
        return
    print(line)


def _record_error(context: str, exc: Optional[BaseException] = None, detail: str = "") -> None:
    """Capture structured error + full traceback into a dedicated ring buffer so it is never scrolled out."""
    tb_text = ""
    err_str = detail
    if exc is not None:
        err_str = f"{type(exc).__name__}: {exc}" + (f" ({detail})" if detail else "")
        tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
    else:
        cur_tb = traceback.format_exc().strip()
        if cur_tb and cur_tb != "NoneType: None":
            tb_text = cur_tb
            if not err_str:
                err_str = cur_tb.splitlines()[-1]
    entry = {
        "time": _now_ms_str(),
        "thread": "main" if threading.current_thread() is threading.main_thread() else "ws",
        "context": context,
        "error": err_str or "Unknown error",
        "traceback": tb_text[:4000],
    }
    with _memory_logs_lock:
        _recent_errors.append(entry)
        if len(_recent_errors) > 30:
            del _recent_errors[: len(_recent_errors) - 30]
    _log(f"[ERROR:{context}] {entry['error']}")


def read_recent_logs(max_lines: int = 800) -> Dict[str, Any]:
    """Read tail of persistent Fusion log file (falling back to in-memory ring buffer)."""
    limit = max(20, min(2000, int(max_lines or 800)))
    lines: List[str] = []
    try:
        if os.path.exists(_LOG_FILE):
            with open(_LOG_FILE, "r", encoding="utf-8", errors="replace") as fh:
                lines = [ln.rstrip("\r\n") for ln in fh.readlines()]
    except Exception:
        lines = []

    if not lines:
        with _memory_logs_lock:
            lines = list(_memory_logs)

    total = len(lines)
    tail = lines[-limit:] if total > limit else lines
    return {
        "logFile": _LOG_FILE,
        "lines": tail,
        "totalLines": total,
        "truncated": total > len(tail),
    }


def _safe_occ_pos_mm(occ: Any, world: bool = False) -> Optional[List[float]]:
    try:
        mat = occ.transform2 if world else occ.transform
        if mat is not None:
            t = mat.translation
            return [round(t.x * 10.0, 3), round(t.y * 10.0, 3), round(t.z * 10.0, 3)]
    except Exception:
        pass
    return None


def _safe_occ_bbox_size_mm(occ: Any) -> Optional[List[float]]:
    try:
        bb = getattr(occ, "boundingBox", None)
        if bb is not None and bb.minPoint is not None and bb.maxPoint is not None:
            return [
                round((bb.maxPoint.x - bb.minPoint.x) * 10.0, 3),
                round((bb.maxPoint.y - bb.minPoint.y) * 10.0, 3),
                round((bb.maxPoint.z - bb.minPoint.z) * 10.0, 3),
            ]
    except Exception:
        pass
    return None


def _as_root_proxy(occ: Any, ctx_occ: Optional[Any], design: Optional[Any] = None) -> Any:
    """Resolve a sub-component occurrence into its root-assembly proxy so transform2 & isGrounded work
    across arbitrary nesting depths (e.g. root -> f3d_assembly -> EasyEDA_PCB -> Board/Component).
    """
    if occ is None or ctx_occ is None or occ is ctx_occ:
        return occ
    try:
        if getattr(occ, "assemblyContext", None) is not None:
            return occ
    except Exception:
        pass

    create_proxy = getattr(occ, "createForAssemblyContext", None)
    if create_proxy is not None:
        try:
            proxy = create_proxy(ctx_occ)
            if proxy is not None and getattr(proxy, "isValid", True):
                if (not FUSION_AVAILABLE) or getattr(proxy, "assemblyContext", None) is not None:
                    return proxy
        except Exception:
            pass

    # Fallback: resolve exact root-assembly proxy from design.rootComponent.allOccurrences by fullPathName
    if FUSION_AVAILABLE:
        try:
            d = design or _get_design()
            ctx_fp = getattr(ctx_occ, "fullPathName", "") or getattr(ctx_occ, "name", "")
            occ_name = getattr(occ, "name", "")
            if d is not None and ctx_fp and occ_name:
                target_fp = f"{ctx_fp}+{occ_name}"
                all_occs = d.rootComponent.allOccurrences
                for i in range(all_occs.count):
                    cand = all_occs.item(i)
                    try:
                        if getattr(cand, "fullPathName", "") == target_fp and getattr(cand, "isValid", True):
                            return cand
                    except Exception:
                        pass
        except Exception:
            pass
    return occ


def _safe_get_grounded(occ: Any, top_occ: Optional[Any] = None) -> Optional[bool]:
    """Read isGrounded safely across both root occurrences and sub-component occurrences."""
    if occ is None:
        return None
    target = _as_root_proxy(occ, top_occ) if top_occ is not None else occ
    for candidate in (target, occ):
        if candidate is None:
            continue
        try:
            return bool(candidate.isGrounded)
        except Exception:
            continue
    return None


def _safe_set_grounded(occ: Any, value: bool, top_occ: Optional[Any] = None) -> bool:
    """Set isGrounded safely via root proxy when occ belongs to a sub-component (never raises)."""
    if occ is None:
        return False
    target = _as_root_proxy(occ, top_occ) if top_occ is not None else occ
    tried = set()
    for candidate in (target, occ):
        if candidate is None or id(candidate) in tried:
            continue
        tried.add(id(candidate))
        try:
            candidate.isGrounded = bool(value)
            return True
        except Exception:
            continue
    return False


def _dump_scene_tree(design: Any, max_nodes: int = 120, max_depth: int = 3) -> Dict[str, Any]:
    """Safely serialize active Fusion design occurrence hierarchy for AI root-cause debugging."""
    nodes: List[Dict[str, Any]] = []
    truncated = False
    if design is None:
        return {"nodes": nodes, "truncated": False}

    def _visit(occ: Any, depth: int, top_ctx: Optional[Any]) -> None:
        nonlocal truncated
        if len(nodes) >= max_nodes:
            truncated = True
            return
        try:
            comp = getattr(occ, "component", None)
            child_occs = getattr(comp, "occurrences", None) if comp is not None else None
            bodies = getattr(comp, "bRepBodies", None) if comp is not None else None
            rgs = getattr(comp, "rigidGroups", None) if comp is not None else None
            abjs = getattr(comp, "asBuiltJoints", None) if comp is not None else None
            eval_occ = _as_root_proxy(occ, top_ctx) if depth > 0 else occ
            nodes.append(
                {
                    "depth": depth,
                    "name": getattr(occ, "name", ""),
                    "compName": getattr(comp, "name", "") if comp is not None else "",
                    "fullPath": getattr(eval_occ, "fullPathName", getattr(occ, "fullPathName", "")),
                    "isValid": bool(getattr(occ, "isValid", True)),
                    "isGrounded": _safe_get_grounded(occ, top_ctx if depth > 0 else None),
                    "isVisible": bool(getattr(occ, "isLightBulbOn", True)),
                    "localPosMm": _safe_occ_pos_mm(occ, world=False),
                    "worldPosMm": _safe_occ_pos_mm(eval_occ, world=True),
                    "bboxSizeMm": _safe_occ_bbox_size_mm(eval_occ),
                    "childOccCount": int(child_occs.count) if child_occs is not None else 0,
                    "bodyCount": int(bodies.count) if bodies is not None else 0,
                    "rigidGroupCount": int(rgs.count) if rgs is not None else 0,
                    "asBuiltJointCount": int(abjs.count) if abjs is not None else 0,
                }
            )
            if depth < max_depth and child_occs is not None:
                next_ctx = occ if depth == 0 else top_ctx
                for idx in range(child_occs.count):
                    if len(nodes) >= max_nodes:
                        truncated = True
                        break
                    _visit(child_occs.item(idx), depth + 1, next_ctx)
        except Exception as exc:
            nodes.append({"depth": depth, "error": str(exc)})

    try:
        root = design.rootComponent
        if root is not None and getattr(root, "occurrences", None) is not None:
            for i in range(root.occurrences.count):
                if len(nodes) >= max_nodes:
                    truncated = True
                    break
                _visit(root.occurrences.item(i), 0, None)
    except Exception as exc:
        return {"nodes": nodes, "truncated": truncated, "error": str(exc)}
    return {"nodes": nodes, "truncated": truncated}


def _dump_managed_constraints(design: Any) -> Dict[str, Any]:
    joints_out: List[Dict[str, Any]] = []
    rgs_out: List[Dict[str, Any]] = []
    if design is None:
        return {"asBuiltJoints": joints_out, "rigidGroups": rgs_out}
    scopes: List[Any] = []
    try:
        if design.rootComponent is not None:
            scopes.append(design.rootComponent)
    except Exception:
        pass
    for ctx in _board_contexts.values():
        hc = ctx.get("host_comp")
        if hc is not None and hc not in scopes:
            scopes.append(hc)
    for comp in scopes:
        comp_name = getattr(comp, "name", "")
        abjs = getattr(comp, "asBuiltJoints", None)
        if abjs is not None:
            for i in range(min(abjs.count, 100)):
                try:
                    j = abjs.item(i)
                    jm = getattr(j, "jointMotion", None)
                    joints_out.append(
                        {
                            "host": comp_name,
                            "name": getattr(j, "name", ""),
                            "managed": _get_attr(j, "managed_joint") == "1",
                            "designator": _get_attr(j, "designator") or "",
                            "motionType": getattr(jm, "objectType", type(jm).__name__) if jm else "",
                            "isSuppressed": bool(getattr(j, "isSuppressed", False)),
                            "healthState": str(getattr(j, "healthState", "")),
                        }
                    )
                except Exception as exc:
                    joints_out.append({"host": comp_name, "error": str(exc)})
        rgs = getattr(comp, "rigidGroups", None)
        if rgs is not None:
            for i in range(min(rgs.count, 40)):
                try:
                    rg = rgs.item(i)
                    tl_name = ""
                    try:
                        tl_name = rg.timelineObject.name
                    except Exception:
                        tl_name = getattr(rg, "name", "") or ""
                    rgs_out.append(
                        {
                            "host": comp_name,
                            "name": tl_name,
                            "managed": _get_attr(rg, "managed_rigid") == "1",
                            "isSuppressed": bool(getattr(rg, "isSuppressed", False)),
                            "occCount": int(rg.occurrences.count) if getattr(rg, "occurrences", None) else 0,
                        }
                    )
                except Exception as exc:
                    rgs_out.append({"host": comp_name, "error": str(exc)})
    return {"asBuiltJoints": joints_out, "rigidGroups": rgs_out}


def collect_diagnostics_snapshot() -> Dict[str, Any]:
    """Collect a rich, AI-ready Fusion 360 runtime & scene diagnostic snapshot (main-thread safe)."""
    log_size = 0
    try:
        if os.path.exists(_LOG_FILE):
            log_size = os.path.getsize(_LOG_FILE)
    except Exception:
        pass

    info = _get_fusion_info()
    design = _get_design()
    units = ""
    timeline_info: Dict[str, Any] = {}
    if design is not None:
        try:
            units = str(design.unitsManager.defaultLengthUnits)
        except Exception:
            pass
        try:
            tl = getattr(design, "timeline", None)
            if tl is not None:
                timeline_info = {
                    "count": int(tl.count),
                    "markerPosition": int(tl.markerPosition),
                }
        except Exception:
            pass

    board_ctx_summary: List[Dict[str, Any]] = []
    for bid, ctx in _board_contexts.items():
        top_o = ctx.get("top_occ")
        host_o = ctx.get("host_occ") or top_o
        sub_o = ctx.get("substrate_occ")
        anc_o = ctx.get("anchor_occ")
        board_ctx_summary.append(
            {
                "boardId": bid,
                "topOccName": getattr(top_o, "name", None) if top_o is not None else None,
                "hostOccPath": getattr(host_o, "fullPathName", getattr(host_o, "name", None)) if host_o is not None else None,
                "topOccValid": bool(getattr(top_o, "isValid", False)) if top_o is not None else False,
                "topOccGrounded": _safe_get_grounded(top_o),
                "topOccPosMm": _safe_occ_pos_mm(top_o, world=True) if top_o is not None else None,
                "substrateOccName": getattr(sub_o, "name", None) if sub_o is not None else None,
                "substrateOccValid": bool(getattr(sub_o, "isValid", False)) if sub_o is not None else False,
                "substrateOccGrounded": _safe_get_grounded(sub_o, host_o),
                "substrateOccPosMm": _safe_occ_pos_mm(_as_root_proxy(sub_o, host_o, design), world=True) if sub_o is not None else None,
                "anchorOccName": getattr(anc_o, "name", None) if anc_o is not None else None,
                "fixedPartCount": len(ctx.get("fixed_occs") or []),
                "trackedCompCount": len(ctx.get("comp_occs") or []),
            }
        )

    sample_mappings = [
        {
            "designator": d,
            "fusionName": fname,
            "boardId": _designator_to_board_id.get(d, ""),
        }
        for d, fname in list(designator_map.items())[:40]
    ]

    with _memory_logs_lock:
        recent_errs_copy = list(_recent_errors[-30:])

    return {
        "collectedAt": _now_ms_str(),
        "environment": {
            "addinVersion": ADDIN_VERSION,
            "pythonVersion": sys.version.split()[0],
            "platform": platform.platform(),
            "fusionAvailable": FUSION_AVAILABLE,
            "wsEndpoint": f"ws://{_host}:{_port}",
            "logFile": _LOG_FILE,
            "logFileSizeBytes": log_size,
            "configFile": _CONFIG_FILE,
        },
        "fusionHost": {
            **info,
            "defaultLengthUnits": units,
            "isParametric": _is_parametric(design) if design is not None else None,
            "timeline": timeline_info,
        },
        "runtimeState": {
            "wsClientConnected": _active_client is not None,
            "monitorEnabled": monitor_enabled,
            "importing": _importing,
            "pollActive": _poll_active,
            "carryInProgress": _carry_in_progress,
            "boardOccCount": len(_board_occs),
            "boardContextCount": len(_board_contexts),
            "knownDesignatorCount": len(_known_component_designators),
            "mappedCount": len(designator_map),
            "lastConstraintSummary": _last_constraint_summary,
            "registeredToolbarTargets": list(_registered_toolbar_targets),
            "iconResourceFolder": _icon_resource_folder,
            "options": dict(_opts),
        },
        "boardContexts": board_ctx_summary,
        "managedConstraints": _dump_managed_constraints(design),
        "sceneTree": _dump_scene_tree(design),
        "mappingSnapshot": {
            "mappedCount": len(designator_map),
            "sampleMappings": sample_mappings,
            "lastMappingReport": dict(_last_mapping_report),
        },
        "lastImportReport": dict(_last_import_report),
        "lastConstraintErrors": list(_last_constraint_errors[:40]),
        "recentErrors": recent_errs_copy,
    }


def export_logs_to_path(target_path: str, max_lines: int = 1000) -> Tuple[bool, str]:
    """Write a standalone AI-ready Fusion 360 diagnostic log report to target_path."""
    try:
        data = read_recent_logs(max_lines)
        diag = collect_diagnostics_snapshot()
        info = diag.get("fusionHost", {})
        header = [
            "================================================================================",
            "JLCEDA <-> Fusion 360 MCAD Sync - Fusion 360 AI Diagnostic Bundle",
            "================================================================================",
            f"Exported At   : {_now_ms_str()}",
            f"Add-In Version: v{ADDIN_VERSION}",
            f"WebSocket     : ws://{_host}:{_port} (client={'connected' if _active_client else 'disconnected'})",
            f"Fusion Info   : version={info.get('fusionVersion', '')}, doc={info.get('activeDocument', '')}, mode={info.get('designType', '')}",
            f"Sync Status   : monitor={monitor_enabled}, boards={len(_board_contexts)}, mapped={len(designator_map)}",
            f"Constraints   : {_last_constraint_summary or _constraint_mode()}",
            f"Recent Errors : {len(diag.get('recentErrors', []))} captured",
            f"Source Log    : {data['logFile']} ({len(data['lines'])}/{data['totalLines']} lines)",
            "",
            "[1] FUSION 360 DEEP DIAGNOSTICS SNAPSHOT (JSON)",
            "--------------------------------------------------------------------------------",
            json.dumps(diag, ensure_ascii=False, indent=2),
            "",
            f"[2] FUSION 360 RUNTIME LOG TAIL ({len(data['lines'])}/{data['totalLines']} lines)",
            "--------------------------------------------------------------------------------",
        ]
        with open(target_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(header + data["lines"]) + "\n")
        return True, target_path
    except Exception as exc:
        return False, str(exc)


def _main_log(line: str) -> None:
    if not FUSION_AVAILABLE:
        return
    try:
        app = adsk.core.Application.get()
        if app:
            app.log(line)
    except Exception:
        pass


# ==================== Option Helpers ====================
def _import_active() -> bool:
    return str(_opts.get("importMode", "active")) == "active"


def _up_axis() -> str:
    v = str(_opts.get("upAxis", "auto")).lower()
    return v if v in ("auto", "y", "z") else "auto"


def _constraint_mode() -> str:
    v = str(_opts.get("constraintMode", "planar")).lower()
    return v if v in ("planar", "rigid", "none") else "planar"


def _ground_board() -> bool:
    return bool(_opts.get("groundBoard", True))


def _export_by_outline() -> bool:
    return bool(_opts.get("exportByOutline", False))


def _split_multi_boards() -> bool:
    return bool(_opts.get("splitMultiBoards", True))


def _capture_mode() -> str:
    v = str(_opts.get("captureMode", "end")).lower()
    return v if v in ("end", "auto", "off") else "end"


def _capture_delay() -> float:
    if _capture_mode() != "auto":
        return 0.0
    try:
        return max(0.5, float(_opts.get("captureDelay", 3.0)))
    except Exception:
        return 3.0


def _single_capture() -> bool:
    return bool(_opts.get("singleCapture", True))


def _replace_existing() -> bool:
    return bool(_opts.get("replaceExisting", False))


def _optf(key: str) -> float:
    try:
        val = float(_opts.get(key, 0.0) or 0.0)
        return val if math.isfinite(val) else 0.0
    except Exception:
        return 0.0


# ==================== Pure-Python RFC 6455 WebSocket ====================
_WS_OP_CONT = 0x0
_WS_OP_TEXT = 0x1
_WS_OP_BINARY = 0x2
_WS_OP_CLOSE = 0x8
_WS_OP_PING = 0x9
_WS_OP_PONG = 0xA
_WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _WebSocketConnection:
    """Minimal zero-dependency RFC 6455 WebSocket server connection."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self.remote_address = writer.get_extra_info("peername")
        self._closed = False
        self._send_lock = asyncio.Lock()
        self.last_frame_stats: Dict[str, float] = {"read_ms": 0.0, "unmask_ms": 0.0, "raw_bytes": 0.0}

    async def send(self, data: Any) -> None:
        if self._closed:
            return
        if isinstance(data, str):
            payload = data.encode("utf-8")
            opcode = _WS_OP_TEXT
        else:
            payload = bytes(data)
            opcode = _WS_OP_BINARY
        frame = self._encode_frame(opcode, payload)
        async with self._send_lock:
            if self._closed:
                return
            self._writer.write(frame)
            await self._writer.drain()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._writer.write(self._encode_frame(_WS_OP_CLOSE, b""))
            await self._writer.drain()
        except Exception:
            pass
        try:
            self._writer.close()
        except Exception:
            pass

    @staticmethod
    def _encode_frame(opcode: int, payload: bytes) -> bytes:
        frame = bytearray()
        frame.append(0x80 | opcode)
        length = len(payload)
        if length < 126:
            frame.append(length)
        elif length < 65536:
            frame.append(126)
            frame.extend(struct.pack("!H", length))
        else:
            frame.append(127)
            frame.extend(struct.pack("!Q", length))
        frame.extend(payload)
        return bytes(frame)

    async def _read_frame(self) -> Tuple[bool, Optional[int], Optional[bytes]]:
        try:
            header = await self._reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self._closed = True
            return False, None, None
        fin = (header[0] & 0x80) != 0
        opcode = header[0] & 0x0F
        masked = (header[1] & 0x80) != 0
        length = header[1] & 0x7F
        try:
            t_read0 = time.perf_counter()
            if length == 126:
                length = struct.unpack("!H", await self._reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self._reader.readexactly(8))[0]
            if masked:
                mask_key = await self._reader.readexactly(4)
                raw = await self._reader.readexactly(length)
                t_unmask0 = time.perf_counter()
                if length:
                    repeated = (mask_key * (length // 4 + 1))[:length]
                    payload = (
                        int.from_bytes(raw, "big") ^ int.from_bytes(repeated, "big")
                    ).to_bytes(length, "big")
                else:
                    payload = b""
                t_unmask1 = time.perf_counter()
                self.last_frame_stats = {
                    "read_ms": (t_unmask0 - t_read0) * 1000.0,
                    "unmask_ms": (t_unmask1 - t_unmask0) * 1000.0,
                    "raw_bytes": float(length),
                }
            else:
                payload = await self._reader.readexactly(length)
                t_read1 = time.perf_counter()
                self.last_frame_stats = {
                    "read_ms": (t_read1 - t_read0) * 1000.0,
                    "unmask_ms": 0.0,
                    "raw_bytes": float(length),
                }
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self._closed = True
            return False, None, None
        return fin, opcode, payload

    async def __aiter__(self):
        while not self._closed:
            message_data = bytearray()
            message_opcode: Optional[int] = None
            while True:
                fin, opcode, payload = await self._read_frame()
                if opcode is None or payload is None:
                    self._closed = True
                    break
                if opcode == _WS_OP_PING:
                    async with self._send_lock:
                        self._writer.write(self._encode_frame(_WS_OP_PONG, payload))
                        await self._writer.drain()
                    continue
                if opcode == _WS_OP_PONG:
                    continue
                if opcode == _WS_OP_CLOSE:
                    await self.close()
                    break
                if message_opcode is None:
                    if opcode not in (_WS_OP_TEXT, _WS_OP_BINARY):
                        self._closed = True
                        break
                    message_opcode = opcode
                else:
                    if opcode != _WS_OP_CONT:
                        self._closed = True
                        break
                message_data.extend(payload)
                if fin:
                    break
            if self._closed or message_opcode is None:
                break
            if message_opcode == _WS_OP_TEXT:
                yield message_data.decode("utf-8")
            else:
                yield bytes(message_data)


async def _ws_handshake(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
    request_line = await reader.readline()
    if not request_line:
        return False
    headers: Dict[bytes, bytes] = {}
    while True:
        line = await reader.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        if b":" in line:
            key, val = line.split(b":", 1)
            headers[key.strip().lower()] = val.strip()
    ws_key = headers.get(b"sec-websocket-key", b"")
    if not ws_key:
        writer.write(
            b"HTTP/1.1 400 Bad Request\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n"
            b"Connection: close\r\n\r\n"
            b"WebSocket upgrade required\n"
        )
        await writer.drain()
        return False
    accept = base64.b64encode(hashlib.sha1(ws_key + _WS_MAGIC).digest()).decode("ascii")
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    )
    writer.write(response.encode("ascii"))
    await writer.drain()
    return True


async def _ws_serve(handler: Callable[[_WebSocketConnection], Any], host: str, port: int) -> None:
    global _ws_server

    async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            ok = await _ws_handshake(reader, writer)
            if not ok:
                writer.close()
                return
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            return
        ws = _WebSocketConnection(reader, writer)
        try:
            await handler(ws)
        except Exception as exc:
            _log(f"Client handler error: {exc}")
        finally:
            await ws.close()

    server = await asyncio.start_server(on_connect, host, port)
    _ws_server = server
    _log(f"WebSocket server listening on ws://{host}:{port}")
    async with server:
        await server.serve_forever()


# ==================== Pure-Python 4x4 Rigid-Body & 2D Board Geometry Math ====================
Matrix4 = List[List[float]]

IDENT_MAT: Matrix4 = [
    [1.0, 0.0, 0.0, 0.0],
    [0.0, 1.0, 0.0, 0.0],
    [0.0, 0.0, 1.0, 0.0],
    [0.0, 0.0, 0.0, 1.0],
]


def mat_copy(m: Matrix4) -> Matrix4:
    return [row[:] for row in m]


def mat_mul(a: Matrix4, b: Matrix4) -> Matrix4:
    return [
        [sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)]
        for i in range(4)
    ]


def mat_inv_rigid(a: Matrix4) -> Matrix4:
    """Invert an orthonormal rigid-body 4x4 transform matrix (R^T, -R^T * t)."""
    r = [[a[j][i] for j in range(3)] for i in range(3)]
    t = [a[0][3], a[1][3], a[2][3]]
    out = [
        [r[i][0], r[i][1], r[i][2], -sum(r[i][k] * t[k] for k in range(3))]
        for i in range(3)
    ]
    out.append([0.0, 0.0, 0.0, 1.0])
    return out


def mat_rot(axis: str, deg: float) -> Matrix4:
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    if axis == "x":
        r = [[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]]
    elif axis == "y":
        r = [[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]]
    else:
        r = [[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]]
    return [row + [0.0] for row in r] + [[0.0, 0.0, 0.0, 1.0]]


def matrices_differ(a: Matrix4, b: Matrix4, pos_tol_cm: float = 1e-3, rot_tol: float = 1e-4) -> bool:
    """Return True if two rigid-body 4x4 matrices differ beyond translation/rotation tolerance."""
    for i in range(3):
        if abs(a[i][3] - b[i][3]) > pos_tol_cm:
            return True
        for j in range(3):
            if abs(a[i][j] - b[i][j]) > rot_tol:
                return True
    return False


def angle_diff_deg(a: float, b: float) -> float:
    """Shortest signed angular difference (a - b) in [-180, 180)."""
    return ((a - b + 180.0) % 360.0) - 180.0


def normalize_angle_360(deg: float) -> float:
    val = deg % 360.0
    if abs(val - 360.0) < 1e-9 or abs(val) < 1e-9:
        return 0.0
    return val


def extract_local_pose(local_mat: Matrix4) -> Tuple[float, float, float, float]:
    """Return (x_cm, y_cm, z_cm, rot_deg) in board frame."""
    hx, hy = local_mat[0][0], local_mat[1][0]
    if math.hypot(hx, hy) < 1e-6:
        rot = math.degrees(math.atan2(local_mat[1][1], local_mat[0][1]))
    else:
        rot = math.degrees(math.atan2(hy, hx))
    return local_mat[0][3], local_mat[1][3], local_mat[2][3], rot


def apply_local_pose(
    local_mat: Matrix4,
    x_cm: float,
    y_cm: float,
    z_cm: float,
    target_rot_deg: float,
) -> Matrix4:
    """Rotate around board +Z by delta angle and set board-frame translation."""
    _, _, _, cur_rot = extract_local_pose(local_mat)
    delta = angle_diff_deg(target_rot_deg, cur_rot)
    rz = mat_rot("z", delta)
    rotated = mat_mul(rz, mat_copy(local_mat))
    rotated[0][3] = x_cm
    rotated[1][3] = y_cm
    rotated[2][3] = z_cm
    return rotated


def compute_placement_matrix(
    up_axis: str,
    rot_x: float,
    rot_y: float,
    rot_z: float,
    offset_x_mm: float,
    offset_y_mm: float,
    offset_z_mm: float,
    fusion_y_up_pref: bool = False,
) -> Tuple[Matrix4, str]:
    """Build board-frame -> design-frame placement matrix (Fusion unit: cm)."""
    axis = up_axis
    if axis == "auto":
        axis = "y" if fusion_y_up_pref else "z"
    m = mat_rot("x", -90.0) if axis == "y" else mat_copy(IDENT_MAT)
    m = mat_mul(mat_rot("z", rot_z), mat_mul(mat_rot("y", rot_y), mat_mul(mat_rot("x", rot_x), m)))
    m[0][3] += offset_x_mm / 10.0
    m[1][3] += offset_y_mm / 10.0
    m[2][3] += offset_z_mm / 10.0
    return m, axis


def compute_reapplied_world(
    current_world: Matrix4,
    old_placement: Optional[Matrix4],
    new_placement: Matrix4,
) -> Matrix4:
    """Replace old placement with new placement while preserving manual moves in Fusion."""
    base = mat_mul(mat_inv_rigid(old_placement), current_world) if old_placement else mat_copy(current_world)
    return mat_mul(new_placement, base)


def eda_to_fusion_local(
    eda_x_mm: float,
    eda_y_mm: float,
    eda_rot_deg: float,
    offset: Tuple[float, float, float, float, float, float, float],
) -> Tuple[float, float, float, float]:
    """Map EasyEDA absolute (mm, deg) to Fusion board-local (cm, deg)."""
    init_ex, init_ey, init_erot, init_fx, init_fy, init_fz, init_frot = offset
    new_fx = init_fx + (eda_x_mm - init_ex) / 10.0
    new_fy = init_fy + (eda_y_mm - init_ey) / 10.0
    new_frot = init_frot + angle_diff_deg(eda_rot_deg, init_erot)
    return new_fx, new_fy, init_fz, new_frot


def fusion_local_to_eda(
    fx_cm: float,
    fy_cm: float,
    frot_deg: float,
    offset: Optional[Tuple[float, float, float, float, float, float, float]],
) -> Tuple[float, float, float]:
    """Map Fusion board-local (cm, deg) back to EasyEDA absolute (mm, deg)."""
    if not offset:
        return fx_cm * 10.0, fy_cm * 10.0, normalize_angle_360(frot_deg)
    init_ex, init_ey, init_erot, init_fx, init_fy, _init_fz, init_frot = offset
    eda_x = init_ex + (fx_cm - init_fx) * 10.0
    eda_y = init_ey + (fy_cm - init_fy) * 10.0
    eda_rot = normalize_angle_360(init_erot + angle_diff_deg(frot_deg, init_frot))
    return eda_x, eda_y, eda_rot


def match_designator(short_name: str, designator: str) -> bool:
    """Match EasyEDA STEP component naming formats like 'R1~0603', 'U3 STM32', 'C12'."""
    if not short_name or not designator:
        return False
    target = designator.strip()
    if not target:
        return False
    for part in short_name.replace("/", " ").split():
        head = part.split("~")[0].strip()
        if head == target:
            return True
    return False


def classify_occurrence_role(
    short_name: str,
    component_designators: Optional[Sequence[str]] = None,
) -> Tuple[str, str]:
    """Classify a child occurrence as ('component', designator), ('board_fixed', ''), or ('anchor', '')."""
    cleaned = short_name.strip()
    lower = cleaned.lower()
    if not cleaned or lower.startswith(ANCHOR_COMP_NAME.lower()):
        return "anchor", ""

    if component_designators:
        for desig in component_designators:
            d = str(desig).strip()
            if d and match_designator(cleaned, d):
                return "component", d
        return "board_fixed", ""

    head_raw = cleaned.split("~")[0].strip() if "~" in cleaned else cleaned
    head_lower = head_raw.lower()
    for kw in _BOARD_FIXED_KEYWORDS:
        if (
            lower == kw
            or head_lower == kw
            or lower.startswith(kw + "_")
            or lower.startswith(kw + " ")
            or lower.startswith(kw + "~")
            or lower.endswith("_" + kw)
        ):
            return "board_fixed", ""
    if any(sub in head_lower for sub in _BOARD_FIXED_HEAD_SUBSTRINGS):
        return "board_fixed", ""

    if "~" in cleaned:
        head = head_raw
        if head and not any(head.lower() == kw for kw in _BOARD_FIXED_KEYWORDS):
            return "component", head

    first_token = cleaned.split()[0]
    if _DESIGNATOR_FALLBACK_RE.match(first_token) and first_token.lower() not in _BOARD_FIXED_KEYWORDS:
        return "component", first_token

    return "board_fixed", ""


def point_in_polygon(x: float, y: float, polygon: Sequence[Sequence[float]]) -> bool:
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(polygon[i][0]), float(polygon[i][1])
        xj, yj = float(polygon[j][0]), float(polygon[j][1])
        denom = (yj - yi) if abs(yj - yi) > 1e-12 else 1e-12
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / denom + xi):
            inside = not inside
        j = i
    return inside


def dist_to_polygon(px: float, py: float, polygon: Sequence[Sequence[float]]) -> float:
    n = len(polygon)
    if n == 0:
        return float("inf")
    best = float("inf")
    for i in range(n):
        ax, ay = float(polygon[i][0]), float(polygon[i][1])
        bx, by = float(polygon[(i + 1) % n][0]), float(polygon[(i + 1) % n][1])
        dx, dy = bx - ax, by - ay
        len_sq = dx * dx + dy * dy
        if len_sq < 1e-12:
            d = math.hypot(px - ax, py - ay)
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len_sq))
            d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if d < best:
            best = d
    return best


def classify_point_to_board_id(
    x_mm: float,
    y_mm: float,
    board_regions: Sequence[Dict[str, Any]],
) -> Optional[str]:
    """Assign a 2D point (in calibrated EDA mm coordinates) to its owning board region ID."""
    if not board_regions:
        return None
    for reg in board_regions:
        poly = reg.get("polygon") or []
        if poly and point_in_polygon(x_mm, y_mm, poly):
            return str(reg["id"])
        min_x = float(reg.get("minX", 0.0))
        max_x = float(reg.get("maxX", 0.0))
        min_y = float(reg.get("minY", 0.0))
        max_y = float(reg.get("maxY", 0.0))
        if not poly and min_x <= x_mm <= max_x and min_y <= y_mm <= max_y:
            return str(reg["id"])

    # Fallback: nearest board polygon boundary (handles vias/silkscreen/overhanging parts)
    best_id: Optional[str] = None
    best_dist = float("inf")
    for reg in board_regions:
        poly = reg.get("polygon") or []
        if poly:
            d = dist_to_polygon(x_mm, y_mm, poly)
        else:
            cx = (float(reg.get("minX", 0.0)) + float(reg.get("maxX", 0.0))) * 0.5
            cy = (float(reg.get("minY", 0.0)) + float(reg.get("maxY", 0.0))) * 0.5
            d = math.hypot(x_mm - cx, y_mm - cy)
        if d < best_dist:
            best_dist = d
            best_id = str(reg["id"])
    return best_id


def calibrate_eda_to_step_shift(
    step_comp_xy_mm: Dict[str, Tuple[float, float]],
    eda_comp_xy_mm: Dict[str, Tuple[float, float]],
    step_bbox_mm: Optional[Tuple[float, float, float, float]] = None,
    eda_bbox_mm: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[float, float]:
    """Compute (shift_x_mm, shift_y_mm) such that eda_xy = step_xy - shift_xy."""
    dxs: List[float] = []
    dys: List[float] = []
    for des, (sx, sy) in step_comp_xy_mm.items():
        if des in eda_comp_xy_mm:
            ex, ey = eda_comp_xy_mm[des]
            dxs.append(sx - ex)
            dys.append(sy - ey)
    if dxs and dys:
        return float(statistics.median(dxs)), float(statistics.median(dys))
    if step_bbox_mm is not None and eda_bbox_mm is not None:
        scx = (step_bbox_mm[0] + step_bbox_mm[2]) * 0.5
        scy = (step_bbox_mm[1] + step_bbox_mm[3]) * 0.5
        ecx = (eda_bbox_mm[0] + eda_bbox_mm[2]) * 0.5
        ecy = (eda_bbox_mm[1] + eda_bbox_mm[3]) * 0.5
        return scx - ecx, scy - ecy
    return 0.0, 0.0


# ==================== Main-Thread Task Scheduler ====================
if FUSION_AVAILABLE:
    class _TaskEventHandler(adsk.core.CustomEventHandler):
        def notify(self, args: Any) -> None:
            while True:
                try:
                    task = _task_queue.get_nowait()
                except queue.Empty:
                    break
                fname = getattr(task["func"], "__name__", "?")
                verbose = fname not in ("_main_log", "_do_poll_and_push", "_do_plane_guard_tick")
                t0 = time.time()
                if verbose:
                    _log(f"[TM] start: {fname}")
                try:
                    task["result"] = task["func"](*task.get("args", ()), **task.get("kwargs", {}))
                except Exception:
                    task["result"] = None
                    task["error"] = traceback.format_exc()
                finally:
                    task["done"].set()
                    if verbose:
                        err_tag = " ERROR" if task.get("error") else ""
                        _log(f"[TM] done: {fname} ({time.time() - t0:.2f}s){err_tag}")

    class _CommandTerminatedHandler(adsk.core.ApplicationCommandEventHandler):
        """Instantly preserve Board-Component parent-child rigidity AND enforce PCB-plane alignment
        after any Fusion command finishes — works regardless of whether bidirectional sync is enabled!
        """
        def notify(self, args: Any) -> None:
            try:
                if _carry_in_progress or _importing:
                    return
                cmd_id = str(getattr(args, "commandId", "") or "")
                if cmd_id in ("", CMD_DEF_ID) or cmd_id in LEGACY_CMD_DEF_IDS:
                    return
                design = _get_design()
                if design is not None and not _board_contexts:
                    _find_boards()
                    if _board_occs:
                        _ensure_board_contexts_initialized(design)
                if not _board_contexts:
                    return
                moved = _sync_board_rigid_carry()
                if not moved:
                    _enforce_fixed_board_parts_locked(design)
                    if get_interaction_mode() == "component_move":
                        _enforce_component_plane_constraint(design)
            except Exception:
                pass


def _enqueue_main(func: Callable[..., Any], *args: Any) -> Dict[str, Any]:
    task: Dict[str, Any] = {
        "func": func,
        "args": args,
        "kwargs": {},
        "result": None,
        "error": None,
        "done": threading.Event(),
    }
    if not FUSION_AVAILABLE:
        try:
            task["result"] = func(*args)
        except Exception:
            task["error"] = traceback.format_exc()
        finally:
            task["done"].set()
        return task

    _task_queue.put(task)
    try:
        app = adsk.core.Application.get()
        if app:
            app.fireCustomEvent(_custom_event_id)
    except Exception:
        pass
    return task


def _call_main_fire(func: Callable[..., Any], *args: Any) -> None:
    _enqueue_main(func, *args)


async def _call_main_await(
    func: Callable[..., Any],
    *args: Any,
    timeout: float = 30.0,
    on_tick: Optional[Callable[[float], Any]] = None,
    tick_interval: float = 3.0,
) -> Any:
    task = _enqueue_main(func, *args)
    start = time.time()
    deadline = start + timeout
    next_tick = start + tick_interval
    while not task["done"].is_set():
        await asyncio.sleep(0.05)
        now = time.time()
        if on_tick is not None and now >= next_tick:
            next_tick = now + tick_interval
            try:
                res = on_tick((now - start) * 1000.0)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass
        if now > deadline:
            _log(f"[TM] async timeout: {getattr(func, '__name__', '?')}")
            return None
    if task["error"]:
        _log(f"[TM] error in {getattr(func, '__name__', '?')}: {task['error'][:300]}")
        return None
    return task["result"]


def _push_to_client(data: Dict[str, Any]) -> None:
    if _active_client is not None and _ws_loop is not None and _ws_loop.is_running():
        try:
            asyncio.run_coroutine_threadsafe(_send_to_client(data), _ws_loop)
        except Exception:
            pass


# ==================== Fusion 360 API Helpers (Main Thread Only) ====================
def _get_app() -> Optional[Any]:
    if not FUSION_AVAILABLE:
        return None
    return adsk.core.Application.get()


def _get_fusion_info() -> Dict[str, str]:
    app = _get_app()
    if not app:
        return {
            "fusionVersion": "Standalone",
            "activeDocument": "None",
            "designType": "None",
            "constraintSummary": _last_constraint_summary,
        }
    version = getattr(app, "version", "") or ""
    doc_name = ""
    design_type = "None"
    try:
        if app.activeDocument:
            doc_name = app.activeDocument.name
        design = adsk.fusion.Design.cast(app.activeProduct)
        if design:
            design_type = (
                "Parametric"
                if design.designType == adsk.fusion.DesignTypes.ParametricDesignType
                else "Direct"
            )
    except Exception:
        pass
    return {
        "fusionVersion": str(version),
        "activeDocument": str(doc_name),
        "designType": design_type,
        "constraintSummary": _last_constraint_summary,
    }


def _get_design() -> Optional[Any]:
    global _imported_design
    if _imported_design is not None:
        try:
            if _imported_design.isValid:
                return _imported_design
        except Exception:
            pass
        _imported_design = None
    app = _get_app()
    if not app:
        return None
    design = adsk.fusion.Design.cast(app.activeProduct)
    return design if design else None


def _m2l(m: Any) -> Matrix4:
    return [[float(m.getCell(i, j)) for j in range(4)] for i in range(4)]


def _l2m(a: Matrix4) -> Any:
    m = adsk.core.Matrix3D.create()
    for i in range(4):
        for j in range(4):
            m.setCell(i, j, float(a[i][j]))
    return m


def _get_attr(entity: Any, name: str) -> Optional[str]:
    try:
        attr = entity.attributes.itemByName(ATTR_GROUP, name)
        return attr.value if attr else None
    except Exception:
        return None


def _set_attr(entity: Any, name: str, value: str) -> None:
    try:
        entity.attributes.add(ATTR_GROUP, name, value)
    except Exception:
        pass


def _del_attr(entity: Any, name: str) -> None:
    try:
        attr = entity.attributes.itemByName(ATTR_GROUP, name)
        if attr:
            attr.deleteMe()
    except Exception:
        pass


def _is_parametric(design: Any) -> bool:
    if not FUSION_AVAILABLE:
        return bool(getattr(design, "isParametric", True))
    try:
        return design.designType == adsk.fusion.DesignTypes.ParametricDesignType
    except Exception:
        return False


def _fusion_y_up_preference() -> bool:
    try:
        app = _get_app()
        if not app:
            return False
        pref = app.preferences.generalPreferences.defaultModelingOrientation
        return pref == adsk.core.DefaultModelingOrientations.YUpModelingOrientation
    except Exception:
        return False


def _find_boards() -> None:
    global _board_occs
    if any(getattr(b, "isValid", False) for b in _board_occs):
        _board_occs = [b for b in _board_occs if getattr(b, "isValid", False)]
        return
    design = _get_design()
    if not design:
        return
    found: List[Any] = []
    try:
        for attr in design.findAttributes(ATTR_GROUP, "board"):
            occ = adsk.fusion.Occurrence.cast(attr.parent) if FUSION_AVAILABLE else attr.parent
            if occ and getattr(occ, "isValid", False):
                found.append(occ)
    except Exception:
        _log("Board lookup failed: " + traceback.format_exc()[:200])
    _board_occs = found
    if found:
        _log("Found tagged board(s): " + ", ".join(o.name for o in found))


def _in_board(occ: Any) -> bool:
    live = []
    for b in _board_occs:
        try:
            if b and b.isValid:
                live.append(b)
        except Exception:
            pass
    if not live:
        return True
    try:
        fp = occ.fullPathName
    except Exception:
        return True
    return any(fp == b.fullPathName or fp.startswith(b.fullPathName + "+") for b in live)


def _board_id_for_occ(occ: Any) -> str:
    """Determine which tracked board context owns a given occurrence."""
    try:
        fp = occ.fullPathName
    except Exception:
        fp = ""
    for bid, ctx in _board_contexts.items():
        top = ctx.get("top_occ")
        if top is not None:
            try:
                if top.isValid and (fp == top.fullPathName or fp.startswith(top.fullPathName + "+")):
                    return bid
            except Exception:
                pass
    for b in _board_occs:
        try:
            if b.isValid and (fp == b.fullPathName or fp.startswith(b.fullPathName + "+")):
                return _get_attr(b, "board") or b.name
        except Exception:
            pass
    if _board_contexts:
        return next(iter(_board_contexts.keys()))
    return "default"


def _get_board_ref_world(ctx: Dict[str, Any]) -> Matrix4:
    """Return authoritative ROOT-WORLD transform of the Board model (always evaluated in root assembly context)."""
    host_ctx = ctx.get("host_occ") or ctx.get("top_occ")
    top = ctx.get("top_occ")
    sub = ctx.get("substrate_occ")
    if sub is not None:
        try:
            sub_proxy = _as_root_proxy(sub, host_ctx)
            if sub_proxy is not None and getattr(sub_proxy, "isValid", True):
                return _m2l(sub_proxy.transform2)
        except Exception:
            pass
    if host_ctx is not None:
        try:
            if getattr(host_ctx, "isValid", True):
                return _m2l(host_ctx.transform2)
        except Exception:
            pass
    if top is not None:
        try:
            if top.isValid:
                return _m2l(top.transform2)
        except Exception:
            pass
    return mat_copy(IDENT_MAT)


def _board_mat(designator: Optional[str] = None) -> Matrix4:
    if designator:
        bid = _designator_to_board_id.get(designator)
        if bid and bid in _board_contexts:
            return _get_board_ref_world(_board_contexts[bid])
    if _board_contexts:
        first_ctx = next(iter(_board_contexts.values()))
        return _get_board_ref_world(first_ctx)
    for b in _board_occs:
        try:
            if b and b.isValid:
                return _m2l(b.transform2)
        except Exception:
            pass
    return mat_copy(IDENT_MAT)


def _occ_local_mat(occ: Any, designator: Optional[str] = None) -> Matrix4:
    return mat_mul(mat_inv_rigid(_board_mat(designator)), _m2l(occ.transform2))


def _get_occ_transform(occ: Any, designator: Optional[str] = None) -> Tuple[float, float, float, float]:
    return extract_local_pose(_occ_local_mat(occ, designator))


def _set_occ_transform(
    occ: Any,
    x_cm: float,
    y_cm: float,
    z_cm: float,
    rotation_deg: float,
    designator: Optional[str] = None,
) -> None:
    b = _board_mat(designator)
    local_mat = mat_mul(mat_inv_rigid(b), _m2l(occ.transform2))
    updated_local = apply_local_pose(local_mat, x_cm, y_cm, z_cm, rotation_deg)
    occ.transform2 = _l2m(mat_mul(b, updated_local))


def _get_world_xyz(occ: Any) -> Tuple[float, float, float]:
    t = occ.transform2.translation
    return float(t.x), float(t.y), float(t.z)


def _find_primary_substrate_occ(fixed_occs: Sequence[Any]) -> Optional[Any]:
    """Identify the primary Board/PCB substrate occurrence among fixed board children."""
    if not fixed_occs:
        return None
    # Prefer occurrences explicitly named Board / PCB / Substrate
    scored: List[Tuple[int, float, Any]] = []
    for occ in fixed_occs:
        try:
            if not getattr(occ, "isValid", True):
                continue
            short = occ.name.split(":")[0].strip().lower()
            name_score = 0
            for kw in _SUBSTRATE_PREF_KEYWORDS:
                if short == kw or kw in short:
                    name_score = 2 if short == kw else 1
                    break
            # Tie-break by XY bounding-box footprint area when available
            area = 0.0
            try:
                bb = occ.boundingBox
                if bb is not None:
                    area = abs(bb.maxPoint.x - bb.minPoint.x) * abs(bb.maxPoint.y - bb.minPoint.y)
            except Exception:
                pass
            scored.append((name_score, area, occ))
        except Exception:
            pass
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return scored[0][2]


def _record_board_context(
    board_id: str,
    top_occ: Optional[Any],
    host_comp: Any,
    substrate_occ: Optional[Any],
    anchor_occ: Optional[Any],
    fixed_occs: List[Any],
    comp_occs: List[Tuple[Any, str]],
    host_occ: Optional[Any] = None,
    design: Optional[Any] = None,
) -> None:
    """Register or refresh a board context using exact root-assembly proxies (supports N-level nesting)."""
    proxy_ctx = host_occ if host_occ is not None else top_occ
    sub_proxy = _as_root_proxy(substrate_occ, proxy_ctx, design) if substrate_occ is not None else None
    anc_proxy = _as_root_proxy(anchor_occ, proxy_ctx, design) if anchor_occ is not None else None
    fixed_proxies = [_as_root_proxy(f, proxy_ctx, design) for f in fixed_occs if f is not None]
    comp_proxies = [(_as_root_proxy(o, proxy_ctx, design), d) for o, d in comp_occs if o is not None]

    ctx: Dict[str, Any] = {
        "board_id": board_id,
        "top_occ": top_occ,
        "host_occ": proxy_ctx,
        "host_comp": host_comp,
        "substrate_occ": sub_proxy,
        "anchor_occ": anc_proxy,
        "raw_substrate_occ": substrate_occ,
        "raw_anchor_occ": anchor_occ,
        "fixed_occs": fixed_proxies,
        "raw_fixed_occs": [f for f in fixed_occs if f is not None],
        "designators": [d for _, d in comp_proxies if d],
        "comp_occs": {d: o for o, d in comp_proxies if d},
        "raw_comp_occs": {d: o for o, d in comp_occs if d},
        "saved_comp_locals": {},
        "saved_fixed_locals": {},
        "saved_fixed_sub_locals": [],
        "last_board_world": mat_copy(IDENT_MAT),
    }
    board_world = _get_board_ref_world(ctx)
    ctx["last_board_world"] = board_world
    inv_board = mat_inv_rigid(board_world)

    for occ, desig in comp_proxies:
        if not desig:
            continue
        _designator_to_board_id[desig] = board_id
        try:
            ctx["saved_comp_locals"][desig] = mat_mul(inv_board, _m2l(occ.transform2))
        except Exception:
            pass

    for f_occ in ([anc_proxy] if anc_proxy is not None else []) + list(fixed_proxies):
        if f_occ is None or f_occ is sub_proxy:
            continue
        try:
            key = getattr(f_occ, "fullPathName", f_occ.name)
            ctx["saved_fixed_locals"][key] = (f_occ, mat_mul(inv_board, _m2l(f_occ.transform2)))
        except Exception:
            pass

    for raw_f in fixed_occs:
        if raw_f is None:
            continue
        try:
            f_comp = getattr(raw_f, "component", None)
            sub_occs = getattr(f_comp, "occurrences", None) if f_comp is not None else None
            if sub_occs is None or sub_occs.count == 0:
                continue
            for si in range(sub_occs.count):
                s_occ = sub_occs.item(si)
                if s_occ is not None and getattr(s_occ, "isValid", True):
                    ctx["saved_fixed_sub_locals"].append((s_occ, _m2l(s_occ.transform2)))
        except Exception:
            pass

    _board_contexts[board_id] = ctx


def _refresh_board_context_snapshots() -> None:
    """Ensure every mapped component's current board-relative matrix is cached before monitoring."""
    for bid, ctx in _board_contexts.items():
        board_world = _get_board_ref_world(ctx)
        ctx["last_board_world"] = board_world
        inv_board = mat_inv_rigid(board_world)

        # Include all mapped components belonging to this board
        for desig, occ in list(_occ_objs.items()):
            owner_bid = _designator_to_board_id.get(desig) or _board_id_for_occ(occ)
            if owner_bid != bid:
                continue
            _designator_to_board_id[desig] = bid
            if desig not in ctx["designators"]:
                ctx["designators"].append(desig)
            ctx["comp_occs"][desig] = occ
            try:
                if occ.isValid:
                    ctx["saved_comp_locals"][desig] = mat_mul(inv_board, _m2l(occ.transform2))
            except Exception:
                pass

        # Refresh fixed sibling relative matrices (silkscreen, vias, anchor)
        sub = ctx.get("substrate_occ")
        anchor = ctx.get("anchor_occ")
        for f_occ in ([anchor] if anchor is not None else []) + list(ctx.get("fixed_occs", [])):
            if f_occ is None or f_occ is sub:
                continue
            try:
                if f_occ.isValid:
                    key = getattr(f_occ, "fullPathName", f_occ.name)
                    ctx["saved_fixed_locals"][key] = (f_occ, mat_mul(inv_board, _m2l(f_occ.transform2)))
            except Exception:
                pass


def _sync_board_rigid_carry() -> bool:
    """Detect if any Board model moved/rotated and rigidly carry all its components & board parts.

    Returns True if one or more boards moved (and all component relative poses were preserved).
    """
    global _carry_in_progress
    if _carry_in_progress or not _board_contexts:
        return False
    _carry_in_progress = True
    any_moved = False
    try:
        for bid, ctx in list(_board_contexts.items()):
            cur_world = _get_board_ref_world(ctx)
            prev_world = ctx.get("last_board_world")
            if prev_world is None:
                ctx["last_board_world"] = cur_world
                continue
            if not matrices_differ(cur_world, prev_world):
                continue

            any_moved = True
            inv_cur = mat_inv_rigid(cur_world)
            carried_comps = 0
            carried_fixed = 0

            # 1. Carry fixed siblings (anchor, silkscreen, vias, copper) rigidly with Board
            sub = ctx.get("substrate_occ")
            host_ctx = ctx.get("host_occ") or ctx.get("top_occ")
            for _key, (f_occ, saved_local) in list(ctx.get("saved_fixed_locals", {}).items()):
                if f_occ is None or f_occ is sub:
                    continue
                try:
                    if not f_occ.isValid:
                        continue
                    cur_local = mat_mul(inv_cur, _m2l(f_occ.transform2))
                    if matrices_differ(cur_local, saved_local):
                        was_grounded = bool(_safe_get_grounded(f_occ, host_ctx))
                        if was_grounded:
                            _safe_set_grounded(f_occ, False, host_ctx)
                        f_occ.transform2 = _l2m(mat_mul(cur_world, saved_local))
                        if was_grounded:
                            _safe_set_grounded(f_occ, True, host_ctx)
                        carried_fixed += 1
                except Exception:
                    pass

            # 2. Carry every component on THIS board so its board-relative pose stays 100% invariant
            for desig, saved_local in list(ctx.get("saved_comp_locals", {}).items()):
                occ = _occ_objs.get(desig) or ctx.get("comp_occs", {}).get(desig)
                if occ is None:
                    continue
                try:
                    if not occ.isValid:
                        continue
                    cur_local = mat_mul(inv_cur, _m2l(occ.transform2))
                    if matrices_differ(cur_local, saved_local):
                        occ.transform2 = _l2m(mat_mul(cur_world, saved_local))
                        carried_comps += 1
                    # Keep poll baseline synced to invariant board-local pose -> ZERO false EDA updates!
                    lx, ly, _lz, lrot = extract_local_pose(saved_local)
                    _last_positions[desig] = (lx * 10.0, ly * 10.0, lrot)
                except Exception:
                    pass

            ctx["last_board_world"] = cur_world
            _log(
                f"Board '{bid}' moved: preserved relative pose for {len(ctx.get('saved_comp_locals', {}))} "
                f"component(s) (re-aligned {carried_comps} comp, {carried_fixed} board part)"
            )

        if any_moved:
            app = _get_app()
            if app and getattr(app, "activeViewport", None):
                try:
                    app.activeViewport.refresh()
                except Exception:
                    pass
    finally:
        _carry_in_progress = False
    return any_moved


def _snap_component_to_board_plane(
    occ: Any,
    board_world: Matrix4,
    ref_local: Matrix4,
    cur_local: Optional[Matrix4] = None,
    orig_fz: Optional[float] = None,
) -> Tuple[bool, Matrix4]:
    """Project a dragged component smoothly back onto the PCB plane (works at ANY board rotation/tilt).

    Preserves the component's in-plane (X, Y) position and in-plane rotation around the Board +Z normal,
    while eliminating off-board Z lift and out-of-plane pitch/roll tilt.
    Returns (snapped_bool, final_local_matrix).
    """
    if cur_local is None:
        cur_local = mat_mul(mat_inv_rigid(board_world), _m2l(occ.transform2))
    fx, fy, fz, frot = extract_local_pose(cur_local)
    target_z = orig_fz if orig_fz is not None else float(ref_local[2][3])
    ref_nz = float(ref_local[2][2])
    z_drift = abs(fz - target_z) > 0.002
    tilt_drift = (
        abs(float(cur_local[2][2]) - ref_nz) > 1e-3
        or abs(float(cur_local[2][0])) > 1e-3
        or abs(float(cur_local[2][1])) > 1e-3
    )
    if not z_drift and not tilt_drift:
        return False, cur_local

    snapped_local = apply_local_pose(ref_local, fx, fy, target_z, frot)
    try:
        occ.transform2 = _l2m(mat_mul(board_world, snapped_local))
        return True, snapped_local
    except Exception:
        return False, cur_local


def _enforce_fixed_board_parts_locked(design: Optional[Any] = None) -> int:
    """Keep ALL fixed PCB layers (Top/Bottom Copper, Silkscreen, Stiffeners, Vias) strictly
    locked to their Board substrate in BOTH 'board_move' and 'component_move' modes.
    """
    if _carry_in_progress or not _board_contexts:
        return 0
    if design is None:
        design = _get_design()
    if not design:
        return 0

    snapped = 0
    for _bid, ctx in list(_board_contexts.items()):
        board_world = _get_board_ref_world(ctx)
        inv_board = mat_inv_rigid(board_world)
        sub = ctx.get("substrate_occ")
        host_ctx = ctx.get("host_occ") or ctx.get("top_occ")

        for _key, (f_occ, saved_local) in list((ctx.get("saved_fixed_locals") or {}).items()):
            if f_occ is None or f_occ is sub:
                continue
            try:
                if not getattr(f_occ, "isValid", True):
                    continue
                cur_local = mat_mul(inv_board, _m2l(f_occ.transform2))
                if matrices_differ(cur_local, saved_local, pos_tol_cm=1e-4, rot_tol=1e-4):
                    was_grounded = bool(_safe_get_grounded(f_occ, host_ctx))
                    if was_grounded:
                        _safe_set_grounded(f_occ, False, host_ctx)
                    f_occ.transform2 = _l2m(mat_mul(board_world, saved_local))
                    if was_grounded:
                        _safe_set_grounded(f_occ, True, host_ctx)
                    snapped += 1
            except Exception:
                pass

        for s_occ, saved_sub_local in list(ctx.get("saved_fixed_sub_locals") or []):
            if s_occ is None:
                continue
            try:
                if not getattr(s_occ, "isValid", True):
                    continue
                cur_sub_local = _m2l(s_occ.transform2)
                if matrices_differ(cur_sub_local, saved_sub_local, pos_tol_cm=1e-4, rot_tol=1e-4):
                    was_g = bool(getattr(s_occ, "isGrounded", False))
                    if was_g:
                        try:
                            s_occ.isGrounded = False
                        except Exception:
                            pass
                    s_occ.transform2 = _l2m(saved_sub_local)
                    if was_g:
                        try:
                            s_occ.isGrounded = True
                        except Exception:
                            pass
                    snapped += 1
            except Exception:
                pass

    if snapped > 0:
        app = _get_app()
        if app and getattr(app, "activeViewport", None):
            try:
                app.activeViewport.refresh()
            except Exception:
                pass
    return snapped


def _enforce_component_plane_constraint(design: Optional[Any] = None) -> int:
    """Enforce PCB-plane constraint for ALL tracked components in 'component_move' mode.

    Runs independently of bidirectional sync (monitor_enabled) so users get strict PCB-plane
    component editing even when bidirectional sync is OFF!
    """
    if get_interaction_mode() != "component_move" or _carry_in_progress or not _board_contexts:
        return 0
    if design is None:
        design = _get_design()
    if not design:
        return 0

    snapped_count = 0
    for _bid, ctx in list(_board_contexts.items()):
        board_world = _get_board_ref_world(ctx)
        inv_board = mat_inv_rigid(board_world)
        saved_locals = ctx.get("saved_comp_locals") or {}
        comp_occs = ctx.get("comp_occs") or {}
        for desig, ref_local in list(saved_locals.items()):
            occ = _occ_objs.get(desig) or comp_occs.get(desig)
            if occ is None:
                continue
            try:
                if not getattr(occ, "isValid", True):
                    continue
                cur_local = mat_mul(inv_board, _m2l(occ.transform2))
                init_off = _initial_offsets.get(desig)
                target_z = init_off[5] if init_off is not None else float(ref_local[2][3])
                snapped, final_local = _snap_component_to_board_plane(
                    occ, board_world, ref_local, cur_local=cur_local, orig_fz=target_z
                )
                if snapped:
                    snapped_count += 1
                    saved_locals[desig] = final_local
                elif matrices_differ(cur_local, ref_local):
                    # Valid in-plane move (no Z/tilt drift) -> update saved in-plane pose!
                    saved_locals[desig] = cur_local
            except Exception:
                pass

    if snapped_count > 0:
        app = _get_app()
        if app and getattr(app, "activeViewport", None):
            try:
                app.activeViewport.refresh()
            except Exception:
                pass
    return snapped_count


def _commit_pending_snapshot_no_delete(design: Any, name: str = CAPTURE_NAME) -> bool:
    """Commit any pending component/board moves into the Parametric timeline WITHOUT deleting prior snapshots.

    CRITICAL: Deleting an old Position snapshot before removing/rebuilding a RigidGroup causes Fusion's
    Parametric solver to snap moved components back to their pre-move positions!
    """
    if not design or not _is_parametric(design):
        return False
    try:
        snaps = getattr(design, "snapshots", None)
        if snaps is not None and snaps.hasPendingSnapshot:
            new_snap = snaps.add()
            try:
                new_snap.timelineObject.name = name
            except Exception:
                pass
            return True
    except Exception:
        pass
    return False


def _capture_preserving(
    design: Any,
    tops: List[Any],
    extra_occs: List[Any],
    name: str,
    single: bool,
) -> Tuple[bool, int]:
    """Capture Position safely while handling grounded tops and single-capture replacement."""
    snaps = design.snapshots
    occs: List[Any] = []
    seen = set()
    for o in list(tops) + list(extra_occs):
        try:
            if o is not None and o.isValid and o.fullPathName not in seen:
                seen.add(o.fullPathName)
                occs.append(o)
        except Exception:
            pass
    saved = [(o, o.transform2.copy()) for o in occs]
    grounded: List[Any] = []
    for t in tops:
        try:
            if t.isValid and _safe_get_grounded(t):
                _safe_set_grounded(t, False)
                grounded.append(t)
        except Exception:
            pass

    old = []
    if single:
        for i in range(snaps.count):
            s = snaps.item(i)
            try:
                if s.timelineObject.name.startswith(name):
                    old.append(s)
            except Exception:
                pass
    for s in old:
        try:
            s.deleteMe()
        except Exception:
            pass
    if old:
        for o, m in saved:
            try:
                o.transform2 = m
            except Exception:
                pass

    made = False
    if snaps.hasPendingSnapshot:
        new_snap = snaps.add()
        try:
            new_snap.timelineObject.name = name
        except Exception:
            pass
        made = True

    for t in grounded:
        try:
            _safe_set_grounded(t, True)
        except Exception:
            pass
    return made, len(old)


# ==================== Multi-Board Outline Pruning ====================
def _get_entity_xy_center_mm(entity: Any, inv_host_world: Matrix4) -> Optional[Tuple[float, float]]:
    """Return (cx_mm, cy_mm) of an Occurrence or BRepBody in host_comp's local frame."""
    try:
        bb = getattr(entity, "boundingBox", None)
        if bb is not None:
            wx = (float(bb.minPoint.x) + float(bb.maxPoint.x)) * 0.5
            wy = (float(bb.minPoint.y) + float(bb.maxPoint.y)) * 0.5
            wz = (float(bb.minPoint.z) + float(bb.maxPoint.z)) * 0.5
            lx = inv_host_world[0][0] * wx + inv_host_world[0][1] * wy + inv_host_world[0][2] * wz + inv_host_world[0][3]
            ly = inv_host_world[1][0] * wx + inv_host_world[1][1] * wy + inv_host_world[1][2] * wz + inv_host_world[1][3]
            return lx * 10.0, ly * 10.0
    except Exception:
        pass
    try:
        m = _m2l(entity.transform2)
        local_m = mat_mul(inv_host_world, m)
        return local_m[0][3] * 10.0, local_m[1][3] * 10.0
    except Exception:
        return None


def _batch_delete_entities(design: Optional[Any], entities: Sequence[Any]) -> int:
    """Delete bodies/occurrences in atomic batches via design.deleteEntities to avoid N timeline recomputes."""
    valid_items: List[Any] = []
    for ent in entities:
        try:
            if ent is not None and getattr(ent, "isValid", True):
                valid_items.append(ent)
        except Exception:
            pass
    if not valid_items:
        return 0

    deleted = 0
    if FUSION_AVAILABLE and design is not None and hasattr(design, "deleteEntities"):
        batch_size = 500
        remaining: List[Any] = []
        for start in range(0, len(valid_items), batch_size):
            chunk = valid_items[start : start + batch_size]
            try:
                coll = adsk.core.ObjectCollection.create()
                for item in chunk:
                    coll.add(item)
                if coll.count > 0:
                    design.deleteEntities(coll)
                    deleted += coll.count
            except Exception:
                remaining.extend(chunk)
        valid_items = remaining

    for ent in reversed(valid_items):
        try:
            if getattr(ent, "isValid", True):
                ent.deleteMe()
                deleted += 1
        except Exception:
            pass
    return deleted


def _safe_remove_bodies(
    design: Optional[Any],
    body_entries: Sequence[Tuple[Any, Any, Optional[Any]]],
) -> int:
    """Safely remove BRepBodies without destroying sibling bodies in a shared Parametric BaseFeature.

    CRITICAL Fusion 360 API rule:
    - In Parametric mode, calling deleteMe() or design.deleteEntities() on a BRepBody imported via STEP
      destroys the ENTIRE upstream BaseFeature, wiping out EVERY board's PCB substrate at once!
      Therefore Parametric mode MUST use component.features.removeFeatures.add(body) ("Remove").
    - In Direct mode (no timeline / BaseFeature), batch deleteEntities / deleteMe removes ONLY the
      exact targeted body in ~50ms.
    """
    if not body_entries:
        return 0

    is_param = bool(design is not None and _is_parametric(design))
    if not is_param:
        return _batch_delete_entities(design, [b for _, b, _ in body_entries])

    removed = 0
    for owner_comp, body, occ_ctx in body_entries:
        try:
            if body is None or not getattr(body, "isValid", True):
                continue
            done = False
            # 1) Official Fusion API: RemoveFeature on the owning component
            feats = getattr(owner_comp, "features", None)
            rem_feats = getattr(feats, "removeFeatures", None) if feats is not None else None
            if rem_feats is not None:
                try:
                    rem_feats.add(body)
                    done = True
                except Exception:
                    done = False
            # 2) Fallback: RemoveFeature on rootComponent using assembly-context proxy
            if not done and design is not None:
                root_feats = getattr(getattr(design, "rootComponent", None), "features", None)
                root_rem = getattr(root_feats, "removeFeatures", None) if root_feats is not None else None
                if root_rem is not None:
                    try:
                        target_b = (
                            body.createForAssemblyContext(occ_ctx)
                            if (FUSION_AVAILABLE and occ_ctx is not None)
                            else body
                        )
                        root_rem.add(target_b)
                        done = True
                    except Exception:
                        done = False
            if done:
                removed += 1
        except Exception:
            pass
    return removed


def _prune_board_to_regions(
    host_comp: Any,
    top_occ: Optional[Any],
    keep_region_ids: Sequence[str],
    all_regions: Sequence[Dict[str, Any]],
    component_poses: Sequence[Dict[str, Any]],
    design: Optional[Any] = None,
) -> Tuple[int, int]:
    """Batch-delete/remove occurrences & BRepBodies belonging to board outlines outside keep_region_ids.

    Returns (removed_occurrences, removed_bodies).
    """
    keep_set = set(str(r) for r in keep_region_ids)
    if not all_regions or len(keep_set) >= len(all_regions):
        return 0, 0
    if design is None:
        design = _get_design()

    host_world = _m2l(top_occ.transform2) if top_occ is not None else mat_copy(IDENT_MAT)
    inv_host = mat_inv_rigid(host_world)

    keep_designators = {
        str(d)
        for reg in all_regions
        if str(reg.get("id", "")) in keep_set
        for d in (reg.get("designators") or [])
    }
    drop_designators = {
        str(d)
        for reg in all_regions
        if str(reg.get("id", "")) not in keep_set
        for d in (reg.get("designators") or [])
    }

    # 1. Calibrate EDA mm <-> STEP local mm offset using matched components or overall bbox
    eda_comp_xy: Dict[str, Tuple[float, float]] = {
        str(c["designator"]): (float(c["x"]), float(c["y"]))
        for c in component_poses
        if c.get("designator")
    }
    step_comp_xy: Dict[str, Tuple[float, float]] = {}
    all_desigs = list(keep_designators | drop_designators)

    children: List[Any] = []
    for i in range(host_comp.occurrences.count):
        occ = host_comp.occurrences.item(i)
        if getattr(occ, "isValid", True):
            children.append(occ)

    for occ in children:
        short = occ.name.split(":")[0].strip()
        role, matched_d = classify_occurrence_role(short, all_desigs if all_desigs else None)
        if role == "component" and matched_d:
            xy = _get_entity_xy_center_mm(occ, inv_host)
            if xy is not None:
                step_comp_xy[matched_d] = xy

    eda_bbox = (
        min(float(r.get("minX", 0.0)) for r in all_regions),
        min(float(r.get("minY", 0.0)) for r in all_regions),
        max(float(r.get("maxX", 0.0)) for r in all_regions),
        max(float(r.get("maxY", 0.0)) for r in all_regions),
    )
    step_bbox = None
    try:
        bb_target = top_occ if top_occ is not None else host_comp
        bb = getattr(bb_target, "boundingBox", None)
        if bb is not None:
            p_min = _get_entity_xy_center_mm(
                type("_Pt", (), {"boundingBox": type("_B", (), {"minPoint": bb.minPoint, "maxPoint": bb.minPoint})()})(),
                inv_host,
            )
            p_max = _get_entity_xy_center_mm(
                type("_Pt", (), {"boundingBox": type("_B", (), {"minPoint": bb.maxPoint, "maxPoint": bb.maxPoint})()})(),
                inv_host,
            )
            if p_min and p_max:
                step_bbox = (min(p_min[0], p_max[0]), min(p_min[1], p_max[1]), max(p_min[0], p_max[0]), max(p_min[1], p_max[1]))
    except Exception:
        pass

    shift_x, shift_y = calibrate_eda_to_step_shift(step_comp_xy, eda_comp_xy, step_bbox, eda_bbox)

    # List of (owner_comp, body, occ_ctx) so Parametric mode can safely call owner_comp.features.removeFeatures.add(body)
    bodies_to_remove: List[Tuple[Any, Any, Optional[Any]]] = []
    occs_to_delete: List[Any] = []
    empty_check_occs: List[Tuple[Any, Any]] = []

    def _is_substrate_comp(comp_obj: Any, occ_ctx: Optional[Any] = None) -> bool:
        nm = (getattr(occ_ctx, "name", "") or getattr(comp_obj, "name", "") or "").lower()
        return any(kw in nm for kw in _SUBSTRATE_PREF_KEYWORDS)

    def _collect_bodies_to_delete(comp_obj: Any, occ_ctx: Optional[Any] = None) -> int:
        bodies = getattr(comp_obj, "bRepBodies", None)
        if bodies is None or bodies.count == 0:
            return 0
        total_valid = 0
        pending_local: List[Tuple[Any, Any, Optional[Any]]] = []
        for i in range(bodies.count):
            body = bodies.item(i)
            try:
                if not getattr(body, "isValid", True):
                    continue
                total_valid += 1
                target = body.createForAssemblyContext(occ_ctx) if (FUSION_AVAILABLE and occ_ctx is not None) else body
                xy = _get_entity_xy_center_mm(target, inv_host)
                if xy is None:
                    continue
                owner_id = classify_point_to_board_id(xy[0] - shift_x, xy[1] - shift_y, all_regions)
                if owner_id is not None and owner_id not in keep_set:
                    pending_local.append((comp_obj, body, occ_ctx))
            except Exception:
                pass
        # Safety guard: NEVER wipe out ALL bodies of a multi-body PCB substrate component
        if _is_substrate_comp(comp_obj, occ_ctx) and total_valid >= 2 and len(pending_local) >= total_valid:
            _log(
                f"[PRUNE GUARD] Prevented removing ALL {total_valid} bodies of substrate "
                f"'{getattr(occ_ctx or comp_obj, 'name', '?')}' (shift=({shift_x:.2f}, {shift_y:.2f}))"
            )
            return 0
        bodies_to_remove.extend(pending_local)
        if _is_substrate_comp(comp_obj, occ_ctx) and total_valid > 0:
            _log(
                f"[PRUNE SUBSTRATE] '{getattr(occ_ctx or comp_obj, 'name', '?')}': "
                f"keep {total_valid - len(pending_local)}/{total_valid} body(ies), remove {len(pending_local)}"
            )
        return len(pending_local)

    def _occ_bbox_eda_mm(occ_obj: Any) -> Optional[Tuple[float, float, float, float]]:
        try:
            bb = getattr(occ_obj, "boundingBox", None)
            if bb is None or bb.minPoint is None or bb.maxPoint is None:
                return None
            p1 = _get_entity_xy_center_mm(
                type("_Pt", (), {"boundingBox": type("_B", (), {"minPoint": bb.minPoint, "maxPoint": bb.minPoint})()})(),
                inv_host,
            )
            p2 = _get_entity_xy_center_mm(
                type("_Pt", (), {"boundingBox": type("_B", (), {"minPoint": bb.maxPoint, "maxPoint": bb.maxPoint})()})(),
                inv_host,
            )
            if p1 and p2:
                return (
                    min(p1[0], p2[0]) - shift_x,
                    min(p1[1], p2[1]) - shift_y,
                    max(p1[0], p2[0]) - shift_x,
                    max(p1[1], p2[1]) - shift_y,
                )
        except Exception:
            pass
        return None

    # 2. Collect direct BRepBodies on host_comp to safely remove
    _collect_bodies_to_delete(host_comp)

    # Track nested sub-occurrences (e.g. TopCopper/BottomCopper/TopSilkscreen/BottomSilkscreen child occs)
    # as (root_proxy, raw_sub_occ) pairs so batch delete or raw deleteMe() cleanly removes unselected board layers!
    sub_occs_to_delete: List[Tuple[Any, Any]] = []

    def _prune_container_recursive(
        occ: Any,
        parent_proxy: Optional[Any],
        depth: int = 0,
    ) -> Tuple[int, int]:
        """Recursively prune a multi-body or multi-occurrence board layer container (Board/Copper/Silkscreen/Stiffener).

        Returns (queued_sub_occs, queued_bodies) for diagnostic logging.
        """
        occ_proxy = _as_root_proxy(occ, parent_proxy, design) if parent_proxy is not None else occ
        occ_comp = getattr(occ, "component", None)
        body_cnt = (
            occ_comp.bRepBodies.count
            if (occ_comp is not None and getattr(occ_comp, "bRepBodies", None) is not None)
            else 0
        )
        sub_occ_coll = getattr(occ_comp, "occurrences", None) if occ_comp is not None else None
        sub_occ_cnt = sub_occ_coll.count if sub_occ_coll is not None else 0

        # Leaf single-body / empty occurrence -> classify directly by XY center in host_comp frame
        if body_cnt <= 1 and sub_occ_cnt == 0:
            xy = _get_entity_xy_center_mm(occ_proxy, inv_host)
            if xy is not None:
                owner_id = classify_point_to_board_id(xy[0] - shift_x, xy[1] - shift_y, all_regions)
                if owner_id is not None and owner_id not in keep_set:
                    if depth == 0:
                        occs_to_delete.append(occ)
                    else:
                        sub_occs_to_delete.append((occ_proxy, occ))
                    return 1, 0
            return 0, 0

        # Fast-path bbox check for container occurrences (skip if fully inside keep or delete if fully outside)
        is_sub_root = depth == 0 and _is_substrate_comp(occ_comp, occ)
        obb = _occ_bbox_eda_mm(occ_proxy)
        if obb is not None:
            ox0, oy0, ox1, oy1 = obb
            overlapping_rids = [
                str(r.get("id", ""))
                for r in all_regions
                if ox1 >= float(r.get("minX", 0.0)) - 1.0
                and ox0 <= float(r.get("maxX", 0.0)) + 1.0
                and oy1 >= float(r.get("minY", 0.0)) - 1.0
                and oy0 <= float(r.get("maxY", 0.0)) + 1.0
            ]
            if overlapping_rids and all(rid in keep_set for rid in overlapping_rids):
                return 0, 0
            if overlapping_rids and all(rid not in keep_set for rid in overlapping_rids) and not is_sub_root:
                if depth == 0:
                    occs_to_delete.append(occ)
                else:
                    sub_occs_to_delete.append((occ_proxy, occ))
                return 1, 0

        # Spans multiple board regions -> prune direct bodies AND recurse into nested child occurrences!
        queued_b = 0
        queued_o = 0
        if body_cnt > 0 and occ_comp is not None:
            queued_b += _collect_bodies_to_delete(occ_comp, occ_proxy)

        if sub_occ_cnt > 0 and sub_occ_coll is not None and depth < 6:
            for si in range(sub_occ_cnt):
                try:
                    s_occ = sub_occ_coll.item(si)
                    if s_occ is None or not getattr(s_occ, "isValid", True):
                        continue
                    qo, qb = _prune_container_recursive(s_occ, occ_proxy, depth + 1)
                    queued_o += qo
                    queued_b += qb
                except Exception:
                    pass

        if depth == 0 and occ_comp is not None and (queued_o > 0 or queued_b > 0):
            empty_check_occs.append((occ, occ_comp))
            if not _is_substrate_comp(occ_comp, occ):
                _log(
                    f"[PRUNE LAYER] '{getattr(occ, 'name', '?')}': "
                    f"removed {queued_o}/{sub_occ_cnt} sub-occ(s), {queued_b}/{body_cnt} body(ies)"
                )
        return queued_o, queued_b

    # 3. Classify child occurrences (components by designator + recursive pruning for Board/Copper/Silkscreen layers)
    for occ in children:
        try:
            if not getattr(occ, "isValid", True):
                continue
            short = occ.name.split(":")[0].strip()
            role, matched_d = classify_occurrence_role(short, all_desigs if all_desigs else None)
            if role == "anchor":
                continue
            if role == "component":
                if matched_d in drop_designators:
                    occs_to_delete.append(occ)
                    continue
                if matched_d in keep_designators:
                    continue

            _prune_container_recursive(occ, top_occ, depth=0)
        except Exception:
            pass

    body_mode = "removeFeature" if (design is not None and _is_parametric(design)) else "directDelete"
    removed_bodies = _safe_remove_bodies(design, bodies_to_remove)

    # Delete pruned nested layer sub-occurrences (TopCopper / BottomCopper / TopSilkscreen / BottomSilkscreen)
    removed_sub_occs = 0
    if sub_occs_to_delete:
        proxy_batch = [p for p, _raw in sub_occs_to_delete if p is not None]
        if FUSION_AVAILABLE and design is not None and hasattr(design, "deleteEntities") and proxy_batch:
            batch_size = 500
            for start in range(0, len(proxy_batch), batch_size):
                chunk = proxy_batch[start : start + batch_size]
                try:
                    coll = adsk.core.ObjectCollection.create()
                    for item in chunk:
                        if getattr(item, "isValid", True):
                            coll.add(item)
                    if coll.count > 0:
                        design.deleteEntities(coll)
                except Exception:
                    pass
        for _p, raw_sub in reversed(sub_occs_to_delete):
            try:
                if raw_sub is None:
                    continue
                if not getattr(raw_sub, "isValid", True):
                    removed_sub_occs += 1
                    continue
                raw_sub.deleteMe()
                removed_sub_occs += 1
            except Exception:
                pass

    for occ, occ_comp in empty_check_occs:
        try:
            # Only delete empty container occurrence in Direct mode (in Parametric mode RemoveFeature hides bodies cleanly)
            if (
                not (design is not None and _is_parametric(design))
                and getattr(occ, "isValid", True)
                and occ_comp.bRepBodies.count == 0
                and getattr(occ_comp, "occurrences", None)
                and occ_comp.occurrences.count == 0
            ):
                occs_to_delete.append(occ)
        except Exception:
            pass
    removed_occs = _batch_delete_entities(design, occs_to_delete) + removed_sub_occs

    _log(
        f"Board prune (keep={sorted(keep_set)}, mode={body_mode}): "
        f"removed {removed_occs} occ(s) (incl. {removed_sub_occs} layer sub-occ), {removed_bodies} body(ies)"
    )
    return removed_occs, removed_bodies


# ==================== Geometric Constraint Engine (Planar / Rigid / None) ====================
def _resolve_constraint_hosts(design: Any) -> List[Tuple[str, Any, Optional[Any], Optional[Any]]]:
    """Return list of (board_id, host_component, top_board_occurrence, host_occurrence_root_proxy)
    for every tracked board, accurately descending through arbitrary wrapper levels (e.g. .f3d relay).
    """
    _find_boards()
    live_boards = []
    for b in _board_occs:
        try:
            if b and b.isValid:
                live_boards.append(b)
        except Exception:
            pass

    if live_boards:
        hosts: List[Tuple[str, Any, Optional[Any], Optional[Any]]] = []
        for idx, top_occ in enumerate(live_boards):
            bid = _get_attr(top_occ, "board") or f"board-{idx + 1}"
            if bid == "1":
                bid = f"board-{idx + 1}"
            comp = getattr(top_occ, "component", None)
            host_occ = top_occ
            if comp is not None and comp.occurrences.count > 0:
                while comp.occurrences.count == 1:
                    only_child = comp.occurrences.item(0)
                    child_comp = getattr(only_child, "component", None)
                    if child_comp is not None and child_comp.occurrences.count >= 2:
                        host_occ = _as_root_proxy(only_child, host_occ, design)
                        comp = child_comp
                    else:
                        break
                hosts.append((bid, comp, top_occ, host_occ))
            else:
                hosts.append((bid, design.rootComponent, top_occ, top_occ))
        return hosts

    return [("board-1", design.rootComponent, None, None)]


def _find_z_normal_planar_face(component: Any, occ_context: Optional[Any] = None) -> Optional[Any]:
    if not FUSION_AVAILABLE or component is None:
        return None
    best_face = None
    best_area = 0.0
    try:
        bodies = component.bRepBodies
        for bi in range(bodies.count):
            body = bodies.item(bi)
            faces = body.faces
            for fi in range(faces.count):
                face = faces.item(fi)
                geom = face.geometry
                if isinstance(geom, adsk.core.Plane):
                    n = geom.normal
                    if abs(n.z) > 0.99 and face.area > best_area:
                        best_area = face.area
                        best_face = face
        if best_face is not None and occ_context is not None:
            return best_face.createForAssemblyContext(occ_context)
    except Exception:
        pass
    return best_face


def _ensure_anchor_occurrence(host_comp: Any, top_board_occ: Optional[Any] = None) -> Optional[Any]:
    """Find or create a hidden identity-frame anchor occurrence inside host_comp (never fails on sub-occ grounding)."""
    for i in range(host_comp.occurrences.count):
        occ = host_comp.occurrences.item(i)
        try:
            if not getattr(occ, "isValid", True):
                continue
            short = occ.name.split(":")[0].strip()
            if short == ANCHOR_COMP_NAME or _get_attr(occ, "anchor") == "1":
                _safe_set_grounded(occ, _ground_board(), top_board_occ)
                try:
                    occ.isLightBulbOn = False
                except Exception:
                    pass
                return occ
        except Exception:
            pass

    try:
        ident = adsk.core.Matrix3D.create() if FUSION_AVAILABLE else _l2m(IDENT_MAT)
        anchor = host_comp.occurrences.addNewComponent(ident)
        if getattr(anchor, "component", None) is not None:
            anchor.component.name = ANCHOR_COMP_NAME
        _safe_set_grounded(anchor, _ground_board(), top_board_occ)
        try:
            anchor.isLightBulbOn = False
        except Exception:
            pass
        _set_attr(anchor, "anchor", "1")
        return anchor
    except Exception as exc:
        _record_error("ensure_anchor_occurrence", exc)
        return None


def _create_planar_as_built_joint(
    design: Any,
    host_comp: Any,
    top_board_occ: Optional[Any],
    comp_occ: Any,
    ref_occ: Any,
    designator: str,
    fallback_planar_face: Optional[Any] = None,
) -> Optional[Any]:
    """Create a PCB-plane Planar As-Built Joint between comp_occ and ref_occ.

    Tries native host_comp scope first (fastest & cleanest), then falls back to
    rootComponent scope with root-assembly proxies so it works on every Fusion version.
    """
    joint_name = f"{PLANAR_JOINT_PREFIX}{designator}" if designator else f"{PLANAR_JOINT_PREFIX}{comp_occ.name}"
    last_err = ""

    def _try_in_scope(
        scope_comp: Any,
        occ_one: Any,
        occ_two: Any,
        geom: Any,
        use_custom_z: bool = False,
    ) -> Optional[Any]:
        nonlocal last_err
        ab_joints = getattr(scope_comp, "asBuiltJoints", None)
        if ab_joints is None:
            return None
        try:
            j_input = ab_joints.createInput(occ_one, occ_two, geom)
            if j_input is None:
                return None
            if FUSION_AVAILABLE:
                if use_custom_z:
                    z_axis = occ_two.component.zConstructionAxis.createForAssemblyContext(occ_two)
                    j_input.setAsPlanarJointMotion(adsk.fusion.JointDirections.CustomJointDirection, z_axis)
                else:
                    j_input.setAsPlanarJointMotion(adsk.fusion.JointDirections.ZAxisJointDirection)
            else:
                j_input.setAsPlanarJointMotion("ZAxisJointDirection")
            joint = ab_joints.add(j_input)
            if joint is not None:
                try:
                    joint.name = joint_name
                except Exception:
                    pass
                try:
                    joint.isLightBulbOn = False
                except Exception:
                    pass
                _set_attr(joint, "managed_joint", "1")
                if designator:
                    _set_attr(joint, "designator", designator)
            return joint
        except Exception as exc:
            last_err = str(exc)
            return None

    def _build_origin_geom(target_ref: Any) -> Any:
        if not FUSION_AVAILABLE:
            return ("point", target_ref.name)
        try:
            origin_pt = target_ref.component.originConstructionPoint.createForAssemblyContext(target_ref)
            return adsk.fusion.JointGeometry.createByPoint(origin_pt)
        except Exception:
            return None

    # Scope 1: host_comp (native child occurrences inside PCB assembly)
    ref_pt_geom = _build_origin_geom(ref_occ)
    comp_pt_geom = _build_origin_geom(comp_occ)
    face_geom = None
    if fallback_planar_face is not None and FUSION_AVAILABLE:
        try:
            face_geom = adsk.fusion.JointGeometry.createByPlanarFace(
                fallback_planar_face,
                None,
                adsk.fusion.JointKeyPointTypes.CenterKeyPoint,
            )
        except Exception:
            face_geom = None

    # Official Autodesk recommended order:
    # 1) JointGeometry on ref origin + ZAxisJointDirection
    # 2) geom=None + ZAxisJointDirection (infers exact in-place planar relationship)
    # 3) JointGeometry on comp origin + ZAxisJointDirection
    # 4) Planar face geometry + ZAxisJointDirection
    # 5) Custom Z axis (ref_occ.zConstructionAxis)
    attempts: List[Tuple[Any, bool]] = []
    if ref_pt_geom is not None:
        attempts.append((ref_pt_geom, False))
    attempts.append((None, False))
    if comp_pt_geom is not None:
        attempts.append((comp_pt_geom, False))
    if face_geom is not None:
        attempts.append((face_geom, False))
    if ref_pt_geom is not None and FUSION_AVAILABLE:
        attempts.append((ref_pt_geom, True))
    if FUSION_AVAILABLE:
        attempts.append((None, True))

    for geom, use_custom_z in attempts:
        j = _try_in_scope(host_comp, comp_occ, ref_occ, geom, use_custom_z=use_custom_z)
        if j is not None:
            return j

    # Scope 2: rootComponent fallback with root-assembly proxies
    if FUSION_AVAILABLE and design is not None and top_board_occ is not None and design.rootComponent is not host_comp:
        comp_proxy = _as_root_proxy(comp_occ, top_board_occ)
        ref_proxy = _as_root_proxy(ref_occ, top_board_occ)
        proxy_pt = _build_origin_geom(ref_proxy)
        proxy_attempts: List[Tuple[Any, bool]] = []
        if proxy_pt is not None:
            proxy_attempts.append((proxy_pt, False))
        proxy_attempts.append((None, False))
        if proxy_pt is not None:
            proxy_attempts.append((proxy_pt, True))
        for geom, use_custom_z in proxy_attempts:
            j = _try_in_scope(design.rootComponent, comp_proxy, ref_proxy, geom, use_custom_z=use_custom_z)
            if j is not None:
                return j

    err_msg = f"Planar joint failed for {designator or comp_occ.name}: {last_err or 'unknown error'}"
    _last_constraint_errors.append(err_msg)
    if len(_last_constraint_errors) <= 5:
        _log(err_msg)
    return None


def _clear_managed_constraints(
    design: Any,
    host_comp: Optional[Any],
    top_board_occ: Optional[Any] = None,
) -> None:
    """Remove only JlcEda-managed As-Built Joints, Rigid Groups, and Anchor occurrence."""
    scopes = []
    if host_comp is not None:
        scopes.append((host_comp, top_board_occ))
    if design is not None and design.rootComponent is not host_comp:
        scopes.append((design.rootComponent, None))

    for comp, ctx_top in scopes:
        ab_joints = getattr(comp, "asBuiltJoints", None)
        if ab_joints is not None:
            to_del = []
            for i in range(ab_joints.count):
                j = ab_joints.item(i)
                try:
                    nm = getattr(j, "name", "") or ""
                    if _get_attr(j, "managed_joint") == "1" or nm.startswith(PLANAR_JOINT_PREFIX):
                        to_del.append(j)
                except Exception:
                    pass
            for j in reversed(to_del):
                try:
                    j.deleteMe()
                except Exception:
                    pass

        rgs = getattr(comp, "rigidGroups", None)
        if rgs is not None:
            to_del_rg = []
            for i in range(rgs.count):
                rg = rgs.item(i)
                try:
                    tl_name = ""
                    try:
                        tl_name = rg.timelineObject.name
                    except Exception:
                        tl_name = getattr(rg, "name", "") or ""
                    if _get_attr(rg, "managed_rigid") == "1" or tl_name.startswith(RIGID_GROUP_PREFIX):
                        to_del_rg.append(rg)
                except Exception:
                    pass
            for rg in reversed(to_del_rg):
                try:
                    rg.deleteMe()
                except Exception:
                    pass

        occs = getattr(comp, "occurrences", None)
        if occs is not None:
            anchors = []
            for i in range(occs.count):
                occ = occs.item(i)
                try:
                    if not getattr(occ, "isValid", True):
                        continue
                    short = occ.name.split(":")[0].strip()
                    if short == ANCHOR_COMP_NAME or _get_attr(occ, "anchor") == "1":
                        anchors.append(occ)
                        continue
                    if _get_attr(occ, "managed_ground") == "1":
                        _safe_set_grounded(occ, False, ctx_top)
                        _del_attr(occ, "managed_ground")
                except Exception:
                    pass
            for anc in anchors:
                try:
                    _safe_set_grounded(anc, False, ctx_top)
                    anc.deleteMe()
                except Exception:
                    pass


def _delete_managed_joint_for_designator(design: Any, designator: str) -> bool:
    if not design or not designator:
        return False
    hosts = _resolve_constraint_hosts(design)
    scopes = [h[1] for h in hosts]
    if design.rootComponent not in scopes:
        scopes.append(design.rootComponent)
    target_name = f"{PLANAR_JOINT_PREFIX}{designator}"
    deleted = False
    for comp in scopes:
        ab_joints = getattr(comp, "asBuiltJoints", None)
        if ab_joints is None:
            continue
        for i in range(ab_joints.count - 1, -1, -1):
            j = ab_joints.item(i)
            try:
                if _get_attr(j, "designator") == designator or getattr(j, "name", "") == target_name:
                    j.deleteMe()
                    deleted = True
            except Exception:
                pass
    return deleted


def _recreate_managed_planar_joint_for_designator(design: Any, designator: str) -> None:
    if not design or not designator or _constraint_mode() != "planar" or not _is_parametric(design):
        return
    bid = _designator_to_board_id.get(designator)
    ctx = _board_contexts.get(bid) if bid else None
    if not ctx:
        return
    host_comp = ctx.get("host_comp")
    top_occ = ctx.get("top_occ")
    raw_comp = ctx.get("raw_comp_occs", {}).get(designator)
    raw_ref = ctx.get("raw_anchor_occ") or ctx.get("raw_substrate_occ")
    if host_comp is None or raw_comp is None or raw_ref is None:
        return
    try:
        if not getattr(raw_comp, "isValid", True) or not getattr(raw_ref, "isValid", True):
            return
        _create_planar_as_built_joint(design, host_comp, top_occ, raw_comp, raw_ref, designator)
    except Exception as exc:
        _log(f"Recreate planar joint failed for {designator}: {exc}")


def _lock_fixed_board_subassemblies(fixed_occs: Sequence[Any], parametric: bool) -> int:
    """Lock all nested child occurrences inside fixed PCB layer containers (TopCopper, BottomCopper,
    TopSilkscreen, BottomSilkscreen, Stiffeners, etc.) relative to their own parent container so
    individual traces / silkscreen glyphs can NEVER be dragged off the PCB in ANY mode.

    Note: In Fusion 360, setting raw_sub_occ.isGrounded = True grounds a sub-occurrence to its
    immediate parent component (e.g. TopCopper), NOT to world — so TopCopper itself still moves
    freely with Board in 'board_move' mode while its traces stay 100% glued to TopCopper!
    """
    locked_layers = 0
    for f_occ in fixed_occs:
        try:
            if f_occ is None or not getattr(f_occ, "isValid", True):
                continue
            f_comp = getattr(f_occ, "component", None)
            sub_occs_coll = getattr(f_comp, "occurrences", None) if f_comp is not None else None
            if f_comp is None or sub_occs_coll is None or sub_occs_coll.count == 0:
                continue

            sub_list: List[Any] = []
            for si in range(sub_occs_coll.count):
                s = sub_occs_coll.item(si)
                if s is not None and getattr(s, "isValid", True):
                    sub_list.append(s)
            if not sub_list:
                continue

            rg_exists = False
            rgs = getattr(f_comp, "rigidGroups", None)
            if parametric and rgs is not None:
                for ri in range(rgs.count):
                    try:
                        if _get_attr(rgs.item(ri), "managed_layer_rigid") == "1":
                            rg_exists = True
                            break
                    except Exception:
                        pass

            rg_created = rg_exists
            if parametric and not rg_exists and len(sub_list) >= 2 and rgs is not None:
                try:
                    for s in sub_list:
                        try:
                            if getattr(s, "isGrounded", False):
                                s.isGrounded = False
                        except Exception:
                            pass
                    if FUSION_AVAILABLE:
                        scoll = adsk.core.ObjectCollection.create()
                        for s in sub_list:
                            scoll.add(s)
                    else:
                        scoll = list(sub_list)
                    rg = rgs.add(scoll, True)
                    if rg is not None:
                        _set_attr(rg, "managed_layer_rigid", "1")
                        rg_created = True
                except Exception as exc:
                    _log(f"Internal layer RigidGroup skipped for {getattr(f_occ, 'name', '?')}: {exc}")

            # Ground to parent layer container: with RigidGroup grounding sub_list[0] anchors the whole group;
            # without RigidGroup (Direct mode or 1 child) ground every sub-occurrence to its layer container.
            ground_targets = [sub_list[0]] if rg_created else sub_list
            for s in ground_targets:
                try:
                    s.isGrounded = True
                except Exception:
                    pass
            locked_layers += 1
        except Exception:
            pass
    return locked_layers


def _apply_constraints_to_single_host(
    design: Any,
    board_id: str,
    host_comp: Any,
    top_board_occ: Optional[Any],
    active_mode: str,
    desig_list: List[str],
    host_occ: Optional[Any] = None,
) -> Dict[str, Any]:
    proxy_ctx = host_occ if host_occ is not None else top_board_occ
    _clear_managed_constraints(design, host_comp, proxy_ctx)

    grounded_count = 0
    rigid_group_count = 0
    planar_joint_count = 0
    should_ground = _ground_board()

    if top_board_occ is not None:
        if _safe_set_grounded(top_board_occ, should_ground) and should_ground:
            grounded_count += 1
    if proxy_ctx is not None and proxy_ctx is not top_board_occ:
        _safe_set_grounded(proxy_ctx, should_ground)

    children: List[Any] = []
    for i in range(host_comp.occurrences.count):
        occ = host_comp.occurrences.item(i)
        try:
            if getattr(occ, "isValid", True):
                children.append(occ)
        except Exception:
            pass

    comp_occs: List[Tuple[Any, str]] = []
    fixed_occs: List[Any] = []
    for occ in children:
        short = occ.name.split(":")[0].strip()
        role, matched_desig = classify_occurrence_role(short, desig_list)
        if role == "anchor":
            continue
        if role == "component":
            comp_occs.append((occ, matched_desig))
        else:
            fixed_occs.append(occ)

    substrate_occ = _find_primary_substrate_occ(fixed_occs)

    if active_mode == "none":
        if not should_ground:
            for occ in children:
                _safe_set_grounded(occ, False, proxy_ctx)
        _record_board_context(
            board_id, top_board_occ, host_comp, substrate_occ, None, fixed_occs, comp_occs, host_occ=proxy_ctx, design=design
        )
        return {
            "planarJoints": 0,
            "componentCount": len(comp_occs),
            "fixedBoardParts": len(fixed_occs),
            "rigidGroups": 0,
            "grounded": grounded_count,
        }

    parametric = _is_parametric(design)

    # Always lock internal sub-occurrences of copper/silkscreen/stiffener layers to their parent container
    # so no trace or silkscreen glyph can EVER detach from its layer in either mode!
    _lock_fixed_board_subassemblies(fixed_occs, parametric)

    if active_mode == "rigid":
        # When groundBoard is False (Whole PCB Move mode): unground every child & top assembly
        # and lock all board parts + components into a single RigidGroup so the user can freely
        # drag/rotate the entire PCB OR add Fusion geometric constraints/joints to an enclosure while
        # keeping all component board-relative positions 100% invariant (Blender parent-child feel).
        anchor_occ = _ensure_anchor_occurrence(host_comp, proxy_ctx) if should_ground else None
        rigid_targets: List[Any] = []
        if anchor_occ is not None:
            rigid_targets.append(anchor_occ)
            if should_ground:
                grounded_count += 1
        for occ in children:
            _safe_set_grounded(occ, False, proxy_ctx)
        rigid_targets.extend(children)

        if parametric and len(rigid_targets) >= 2 and getattr(host_comp, "rigidGroups", None) is not None:
            try:
                if FUSION_AVAILABLE:
                    occ_coll = adsk.core.ObjectCollection.create()
                    for o in rigid_targets:
                        occ_coll.add(o)
                else:
                    occ_coll = list(rigid_targets)
                rg = host_comp.rigidGroups.add(occ_coll, True)
                if rg is not None:
                    rigid_group_count += 1
                    _set_attr(rg, "managed_rigid", "1")
                    try:
                        rg.timelineObject.name = f"{RIGID_GROUP_PREFIX}_{board_id}"
                    except Exception:
                        try:
                            rg.name = f"{RIGID_GROUP_PREFIX}_{board_id}"
                        except Exception:
                            pass
            except Exception as exc:
                _record_error("rigid_group_create", exc)

        if rigid_group_count == 0 and should_ground:
            for occ in children:
                if _safe_set_grounded(occ, True, proxy_ctx):
                    _set_attr(occ, "managed_ground", "1")
                    grounded_count += 1

        _record_board_context(
            board_id, top_board_occ, host_comp, substrate_occ, anchor_occ, fixed_occs, comp_occs, host_occ=proxy_ctx, design=design
        )
        return {
            "planarJoints": 0,
            "componentCount": len(comp_occs),
            "fixedBoardParts": len(fixed_occs),
            "rigidGroups": rigid_group_count,
            "grounded": grounded_count,
        }

    # active_mode == "planar" -> Fast O(1) Component Position Editing mode:
    # 1) First unground all fixed_occs (Board/TopCopper/BottomCopper/TopSilkscreen/BottomSilkscreen/Vias)
    #    so Fusion's RigidGroup.add(..., includeChildren=True) NEVER conflicts with pre-grounded states;
    # 2) Bind all fixed_occs + their nested children rigidly to Board in ONE RigidGroup;
    # 3) Ground Board & fixed_occs so PCB + copper + silkscreen are 100% immovable;
    # 4) Unground all electronic components for instant free editing with continuous PCB-plane snap!
    for f_occ in fixed_occs:
        _safe_set_grounded(f_occ, False, proxy_ctx)

    if parametric and len(fixed_occs) >= 2 and getattr(host_comp, "rigidGroups", None) is not None:
        try:
            if FUSION_AVAILABLE:
                coll = adsk.core.ObjectCollection.create()
                for o in fixed_occs:
                    coll.add(o)
            else:
                coll = list(fixed_occs)
            rg = host_comp.rigidGroups.add(coll, True)
            if rg is not None:
                rigid_group_count += 1
                _set_attr(rg, "managed_rigid", "1")
                try:
                    rg.timelineObject.name = f"{RIGID_GROUP_PREFIX}_Board_{board_id}"
                except Exception:
                    try:
                        rg.name = f"{RIGID_GROUP_PREFIX}_Board_{board_id}"
                    except Exception:
                        pass
        except Exception as exc:
            _log(f"Fixed board RigidGroup skipped: {exc}")

    for f_occ in fixed_occs:
        if _safe_set_grounded(f_occ, should_ground, proxy_ctx) and should_ground:
            _set_attr(f_occ, "managed_ground", "1")
            grounded_count += 1

    for comp_occ, _desig in comp_occs:
        _safe_set_grounded(comp_occ, False, proxy_ctx)

    _record_board_context(
        board_id, top_board_occ, host_comp, substrate_occ, None, fixed_occs, comp_occs, host_occ=proxy_ctx, design=design
    )
    return {
        "planarJoints": 0,
        "componentCount": len(comp_occs),
        "fixedBoardParts": len(fixed_occs),
        "rigidGroups": rigid_group_count,
        "grounded": grounded_count,
    }


def _apply_board_constraints(
    design: Optional[Any] = None,
    mode: Optional[str] = None,
    component_designators: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Apply geometric constraints (planar / rigid / none) across all imported board(s)
    with zero-drift relative pose preservation across mode switches.
    """
    global _last_constraint_summary
    if design is None:
        design = _get_design()
    if not design:
        return {"ok": False, "mode": mode or _constraint_mode(), "summary": "未找到活动的 Fusion 设计"}

    active_mode = (mode or _constraint_mode()).lower()
    if active_mode not in ("planar", "rigid", "none"):
        active_mode = "planar"
    _opts["constraintMode"] = active_mode

    desig_list = list(component_designators) if component_designators else list(_known_component_designators)
    if not desig_list and designator_map:
        desig_list = list(designator_map.keys())

    # 1. Commit any pending board/component drags WITHOUT deleting prior Position snapshots so
    #    deleting/rebuilding RigidGroups NEVER causes Fusion's Parametric solver to snap parts back!
    _commit_pending_snapshot_no_delete(design, CAPTURE_NAME)

    # 2. Capture exact board-relative matrices of every component & fixed part BEFORE modifying constraints
    pre_rel_comp: Dict[str, Dict[str, Matrix4]] = {}
    pre_rel_fixed: Dict[str, Dict[str, Matrix4]] = {}
    for bid, old_ctx in list(_board_contexts.items()):
        try:
            bw = _get_board_ref_world(old_ctx)
            inv_bw = mat_inv_rigid(bw)
            c_map: Dict[str, Matrix4] = {}
            for d, o in (old_ctx.get("comp_occs") or {}).items():
                live_o = _occ_objs.get(d) or o
                if live_o is not None and getattr(live_o, "isValid", True):
                    c_map[d] = mat_mul(inv_bw, _m2l(live_o.transform2))
            if c_map:
                pre_rel_comp[bid] = c_map
            f_map: Dict[str, Matrix4] = {}
            sub_o = old_ctx.get("substrate_occ")
            for f_o in old_ctx.get("fixed_occs") or []:
                if f_o is not None and f_o is not sub_o and getattr(f_o, "isValid", True):
                    key = getattr(f_o, "fullPathName", f_o.name)
                    f_map[key] = mat_mul(inv_bw, _m2l(f_o.transform2))
            if f_map:
                pre_rel_fixed[bid] = f_map
        except Exception:
            pass

    _board_contexts.clear()
    _designator_to_board_id.clear()
    _last_constraint_errors.clear()

    hosts = _resolve_constraint_hosts(design)
    total_planar = 0
    total_comps = 0
    total_fixed = 0
    total_rgs = 0
    total_grounded = 0

    for board_id, host_comp, top_occ, host_occ in hosts:
        stats = _apply_constraints_to_single_host(
            design, board_id, host_comp, top_occ, active_mode, desig_list, host_occ=host_occ
        )
        total_planar += stats["planarJoints"]
        total_comps += stats["componentCount"]
        total_fixed += stats["fixedBoardParts"]
        total_rgs += stats["rigidGroups"]
        total_grounded += stats["grounded"]

    # 3. Zero-drift post-switch verification: if Fusion shifted ANY component OR fixed layer
    #    (TopCopper/BottomCopper/TopSilkscreen/BottomSilkscreen) relative to Board when
    #    removing/adding RigidGroup, immediately restore its exact pre-switch board-relative pose!
    restored_after_switch = 0
    for bid, ctx in list(_board_contexts.items()):
        expected_comps = pre_rel_comp.get(bid) or {}
        expected_fixed = pre_rel_fixed.get(bid) or {}
        if not expected_comps and not expected_fixed:
            continue
        post_bw = _get_board_ref_world(ctx)
        inv_post = mat_inv_rigid(post_bw)
        host_ctx = ctx.get("host_occ") or ctx.get("top_occ")
        sub_o = ctx.get("substrate_occ")

        for f_o in ctx.get("fixed_occs") or []:
            if f_o is None or f_o is sub_o:
                continue
            try:
                if not getattr(f_o, "isValid", True):
                    continue
                fkey = getattr(f_o, "fullPathName", f_o.name)
                exp_f_local = expected_fixed.get(fkey)
                if exp_f_local is None:
                    continue
                cur_f_local = mat_mul(inv_post, _m2l(f_o.transform2))
                if matrices_differ(cur_f_local, exp_f_local, pos_tol_cm=1e-4, rot_tol=1e-4):
                    was_g = bool(_safe_get_grounded(f_o, host_ctx))
                    if was_g:
                        _safe_set_grounded(f_o, False, host_ctx)
                    f_o.transform2 = _l2m(mat_mul(post_bw, exp_f_local))
                    if was_g:
                        _safe_set_grounded(f_o, True, host_ctx)
                    ctx["saved_fixed_locals"][fkey] = (f_o, exp_f_local)
                    restored_after_switch += 1
                else:
                    ctx["saved_fixed_locals"][fkey] = (f_o, cur_f_local)
            except Exception:
                pass

        for desig, expected_local in expected_comps.items():
            occ = _occ_objs.get(desig) or (ctx.get("comp_occs") or {}).get(desig)
            if occ is None:
                continue
            try:
                if not getattr(occ, "isValid", True):
                    continue
                cur_local = mat_mul(inv_post, _m2l(occ.transform2))
                if matrices_differ(cur_local, expected_local, pos_tol_cm=1e-3, rot_tol=1e-4):
                    occ.transform2 = _l2m(mat_mul(post_bw, expected_local))
                    ctx["saved_comp_locals"][desig] = expected_local
                    restored_after_switch += 1
                else:
                    ctx["saved_comp_locals"][desig] = cur_local
                lx, ly, _lz, lrot = extract_local_pose(ctx["saved_comp_locals"][desig])
                if desig in _last_positions:
                    _last_positions[desig] = (lx * 10.0, ly * 10.0, lrot)
            except Exception:
                pass
        ctx["last_board_world"] = post_bw

    if restored_after_switch > 0:
        _commit_pending_snapshot_no_delete(design, CAPTURE_NAME)
        _log(f"[MODE SWITCH GUARD] Restored exact board-relative pose for {restored_after_switch} component(s)")

    # Keep lightweight local plane/parent-child guard active whenever boards exist (even without bidi sync!)
    if _board_contexts and FUSION_AVAILABLE:
        _start_plane_guard_timer()

    board_tag = f"{len(hosts)} 块板，" if len(hosts) > 1 else ""
    ok_flag = True
    if active_mode == "none":
        summary = f"自由模式（{board_tag}无约束）"
    elif active_mode == "rigid":
        if not _ground_board():
            summary = (
                f"PCB 整体移动（{board_tag}其余 {total_comps + total_fixed} 个部件已刚性固定在 Board 上，Board 可自由移动与加约束）"
                if total_rgs > 0 or not _is_parametric(design)
                else f"PCB 整体移动（{board_tag}Board 可自由拖动与添加约束）"
            )
        else:
            summary = (
                f"整板刚性组锁定（{board_tag}{total_rgs} 组 / {total_comps + total_fixed} 个子部件已锁定）"
                if total_rgs > 0
                else f"整板固定锁定（{board_tag}{total_grounded} 个部件已固定）"
            )
    else:
        summary = (
            f"器件位置编辑（{board_tag}Board 基板已锁定，{total_comps} 个元器件可极速拖拽编辑并自动贴合板面）"
        )

    _last_constraint_summary = summary
    _log(f"Constraints applied: {summary}")
    result = {
        "ok": ok_flag,
        "mode": active_mode,
        "groundBoard": _ground_board(),
        "interactionMode": get_interaction_mode(),
        "boardCount": len(hosts),
        "planarJoints": total_planar,
        "componentCount": total_comps,
        "fixedBoardParts": total_fixed,
        "rigidGroups": total_rgs,
        "grounded": total_grounded,
        "summary": summary,
    }
    _notify_palette_state_changed()
    return result


def get_interaction_mode() -> str:
    """Return high-level UI interaction mode: 'board_move' (default) | 'component_move'."""
    cm = _constraint_mode()
    if cm == "planar":
        return "component_move"
    return "board_move"


def set_interaction_mode(mode_name: str, notify_client: bool = True) -> Dict[str, Any]:
    """Fast O(1) switch between Whole-PCB Move ('board_move') and Component Position Edit ('component_move')."""
    norm = str(mode_name or "").strip().lower()
    if norm in ("component_move", "edit_components", "planar"):
        _opts["constraintMode"] = "planar"
        _opts["groundBoard"] = True
        target_mode = "component_move"
    elif norm in ("free", "none"):
        _opts["constraintMode"] = "none"
        _opts["groundBoard"] = False
        target_mode = "component_move"
    else:
        _opts["constraintMode"] = "rigid"
        _opts["groundBoard"] = False
        target_mode = "board_move"

    res = _apply_board_constraints(None, _constraint_mode(), _known_component_designators)
    _refresh_board_context_snapshots()
    _snapshot_positions()

    app = _get_app()
    if app and getattr(app, "activeViewport", None):
        try:
            app.activeViewport.refresh()
        except Exception:
            pass

    if notify_client and _active_client is not None:
        _push_to_client(
            {
                "type": "interaction_mode_changed",
                "interactionMode": target_mode,
                **res,
            }
        )
    _notify_palette_state_changed()
    return res


def _place_board(
    initial: bool = True,
    override_world: Optional[Matrix4] = None,
    target_occs: Optional[Sequence[Any]] = None,
) -> None:
    m, axis = compute_placement_matrix(
        _up_axis(),
        _optf("rotX"),
        _optf("rotY"),
        _optf("rotZ"),
        _optf("offsetX"),
        _optf("offsetY"),
        _optf("offsetZ"),
        fusion_y_up_pref=_fusion_y_up_preference(),
    )
    placement_json = json.dumps(m)
    occs_to_place = list(target_occs) if target_occs is not None else list(_board_occs)
    for b in occs_to_place:
        try:
            if not b or not b.isValid:
                continue
            cur_world = _m2l(b.transform2)
            if override_world is not None:
                target_world = override_world
            else:
                old_raw = None if initial else _get_attr(b, "placement")
                if not initial and old_raw == placement_json:
                    continue
                old_mat = json.loads(old_raw) if old_raw else None
                target_world = compute_reapplied_world(cur_world, old_mat, m)

            needs_move = matrices_differ(cur_world, target_world)
            if needs_move:
                grounded = bool(_safe_get_grounded(b))
                if grounded:
                    _safe_set_grounded(b, False)

                b.transform2 = _l2m(target_world)
                design = _get_design()
                if design and _is_parametric(design):
                    made, removed = _capture_preserving(
                        design, [], occs_to_place, PLACEMENT_CAPTURE_NAME, True
                    )
                    _log(f"Placement captured: {made} ({removed} old replaced)")

                if (initial and _ground_board()) or grounded:
                    _safe_set_grounded(b, True)
            elif initial and _ground_board():
                _safe_set_grounded(b, True)

            if not _get_attr(b, "board"):
                _set_attr(b, "board", "1")
            _set_attr(b, "placement", placement_json)
            _log(
                f"Board placed ({axis}-up, rot {_optf('rotX')}/{_optf('rotY')}/{_optf('rotZ')} deg, "
                f"offset {_optf('offsetX')}/{_optf('offsetY')}/{_optf('offsetZ')} mm, moved={needs_move}): {b.name}"
            )
        except Exception:
            _log("Board placement failed: " + traceback.format_exc())


def _reapply_placement_and_constraints(reapply_constraints: bool = False) -> Dict[str, Any]:
    _find_boards()
    if _board_occs:
        _place_board(initial=False)
    if reapply_constraints:
        return _apply_board_constraints()
    _refresh_board_context_snapshots()
    return {"ok": True, "mode": _constraint_mode(), "summary": _last_constraint_summary}


def _maybe_capture(force: bool = False) -> None:
    if _capture_mode() == "off":
        return
    if not force:
        delay = _capture_delay()
        if delay <= 0 or time.time() - _last_move_time < delay - 0.05:
            return
    design = _get_design()
    try:
        if design and _is_parametric(design) and design.snapshots.hasPendingSnapshot:
            made, removed = _capture_preserving(
                design, [], list(_occ_objs.values()), CAPTURE_NAME, _single_capture()
            )
            _log(f"Positions captured: {made} ({removed} old replaced)")
    except Exception:
        _log("Capture failed: " + traceback.format_exc())


def _force_capture() -> None:
    _maybe_capture(force=True)


def _schedule_capture() -> None:
    global _last_move_time
    delay = _capture_delay()
    if delay <= 0:
        return
    _last_move_time = time.time()
    t = threading.Timer(delay, lambda: _call_main_fire(_maybe_capture))
    t.daemon = True
    t.start()


def _resolve_occ(designator: str) -> Optional[Any]:
    occ = _occ_objs.get(designator)
    try:
        if occ is not None and occ.isValid:
            return occ
    except Exception:
        pass
    occ_name = designator_map.get(designator)
    design = _get_design()
    if not occ_name or not design:
        return None
    occ = design.rootComponent.allOccurrences.itemByName(occ_name)
    if occ and occ.isValid:
        _occ_objs[designator] = occ
        return occ
    return None


# ==================== STEP Import (Single, Multi-Board & Staged .f3d Fast Relay) ====================
def _should_use_staged_f3d_relay(
    design: Any,
    use_outline_filter: bool,
    selected_count: int,
    total_count: int,
    do_split: bool,
) -> bool:
    """Use Direct-mode temporary document + native .f3d archive relay for Parametric active designs.

    Fusion 360's STEP translator exhibits severe O(N^2) slowdown (e.g. 15s -> 836s) when calling
    importToTarget2(STEP) directly into a Parametric design that already contains many occurrences
    or when pruning/splitting boards inside a Parametric timeline.
    """
    if design is None or not _is_parametric(design):
        return False
    root_cnt = 0
    all_cnt = 0
    try:
        root_cnt = int(design.rootComponent.occurrences.count)
    except Exception:
        pass
    try:
        all_cnt = int(design.rootComponent.allOccurrences.count)
    except Exception:
        pass
    needs_prune = bool(use_outline_filter and total_count > 0 and selected_count < total_count)
    return all_cnt >= 10 or root_cnt >= 3 or needs_prune or bool(do_split)


def _import_options_into_target(
    im: Any,
    design: Any,
    import_opts: Any,
    use_temp_spacer: bool = True,
) -> List[Any]:
    try:
        import_opts.isViewFit = False
    except Exception:
        pass
    spacer = None
    if use_temp_spacer and design.rootComponent.occurrences.count == 0:
        try:
            spacer = design.rootComponent.occurrences.addNewComponent(adsk.core.Matrix3D.create())
            spacer.component.name = "JlcEda_TempSpacer"
        except Exception as exc:
            # Fusion 360 "Part Design" documents disallow creating multiple sub-components directly;
            # skip spacer and proceed cleanly with import.
            _log(f"Temp spacer skipped (likely Part Design document): {exc}")
            spacer = None
    try:
        try:
            imported = im.importToTarget2(import_opts, design.rootComponent)
        except AttributeError:
            before = {
                design.rootComponent.occurrences.item(i).entityToken
                for i in range(design.rootComponent.occurrences.count)
            }
            im.importToTarget(import_opts, design.rootComponent)
            imported = [
                o for o in design.rootComponent.occurrences if o.entityToken not in before
            ]
    finally:
        if spacer is not None:
            try:
                spacer.deleteMe()
            except Exception:
                _log("Spacer cleanup failed: " + traceback.format_exc()[:200])

    return (
        [imported.item(i) for i in range(imported.count)]
        if hasattr(imported, "item") and isinstance(getattr(imported, "count", None), int)
        else list(imported or [])
    )


def _import_single_step_into_target(
    im: Any,
    design: Any,
    filepath: str,
) -> List[Any]:
    step_opts = im.createSTEPImportOptions(filepath)
    return _import_options_into_target(im, design, step_opts, use_temp_spacer=True)


def _import_archive_into_target(
    im: Any,
    design: Any,
    archive_path: str,
) -> List[Any]:
    f3d_opts = im.createFusionArchiveImportOptions(archive_path)
    return _import_options_into_target(im, design, f3d_opts, use_temp_spacer=False)


def _stage_step_to_f3d_via_new_doc(
    app: Any,
    im: Any,
    filepath: str,
    keep_ids: Sequence[str],
    all_regions: Sequence[Dict[str, Any]],
    component_poses: Sequence[Dict[str, Any]],
    board_label: str = "EasyEDA_PCB",
) -> Tuple[str, Dict[str, float]]:
    """Translate STEP in a blank Direct-mode document, prune unwanted boards at O(1) speed,
    export as native Fusion .f3d archive, and close the temporary document silently.
    """
    global _import_stage_label
    stats: Dict[str, float] = {
        "stepNewDocSec": 0.0,
        "directPruneSec": 0.0,
        "exportF3dSec": 0.0,
        "closeStageSec": 0.0,
        "f3dBytes": 0.0,
    }
    stage_doc = None
    clean_file_stem = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", str(board_label or "EasyEDA_PCB")).strip("_") or "EasyEDA_PCB"
    stage_dir = os.path.join(_TEMP_DIR, f"jlceda_stage_{uuid.uuid4().hex[:10]}")
    os.makedirs(stage_dir, exist_ok=True)
    f3d_path = os.path.join(stage_dir, f"{clean_file_stem}.f3d")
    try:
        _import_stage_label = "Fusion 空白文档极速解析 STEP"
        _log(f"[IMPORT STAGE] START staged_relay: importToNewDocument(STEP) board='{board_label}'")
        t0 = time.time()
        step_opts = im.createSTEPImportOptions(filepath)
        try:
            step_opts.isViewFit = False
        except Exception:
            pass
        stage_doc = im.importToNewDocument(step_opts)
        stats["stepNewDocSec"] = time.time() - t0
        _log(f"[IMPORT STAGE] DONE  staged_relay: importToNewDocument(STEP): {stats['stepNewDocSec']:.3f}s")

        if stage_doc is None:
            raise RuntimeError("importToNewDocument returned None during staged relay")

        stage_design = None
        try:
            prod = stage_doc.products.itemByProductType("DesignProductType")
            stage_design = adsk.fusion.Design.cast(prod) if FUSION_AVAILABLE else prod
        except Exception:
            stage_design = None
        if stage_design is None:
            stage_design = (
                adsk.fusion.Design.cast(app.activeProduct)
                if FUSION_AVAILABLE
                else getattr(app, "activeProduct", None)
            )
        if stage_design is None:
            raise RuntimeError("Stage document Design unavailable")

        # Ensure Direct modeling mode inside the temporary doc so pruning has zero timeline overhead
        if FUSION_AVAILABLE:
            try:
                if stage_design.designType != adsk.fusion.DesignTypes.DirectDesignType:
                    stage_design.designType = adsk.fusion.DesignTypes.DirectDesignType
            except Exception:
                pass

        if keep_ids and len(keep_ids) < len(all_regions):
            _import_stage_label = "Fusion 无时间线极速裁剪板框"
            _log(f"[IMPORT STAGE] START staged_relay: Direct-mode _prune_board_to_regions keep={list(keep_ids)}")
            tp = time.time()
            root_occs = stage_design.rootComponent.occurrences
            if root_occs.count == 1:
                top_o = root_occs.item(0)
                host_c = (
                    top_o.component
                    if (top_o.component and top_o.component.occurrences.count > 0)
                    else stage_design.rootComponent
                )
                _prune_board_to_regions(host_c, top_o, keep_ids, all_regions, component_poses, design=stage_design)
            else:
                _prune_board_to_regions(
                    stage_design.rootComponent, None, keep_ids, all_regions, component_poses, design=stage_design
                )
            stats["directPruneSec"] = time.time() - tp
            _log(f"[IMPORT STAGE] DONE  staged_relay: Direct-mode _prune_board_to_regions: {stats['directPruneSec']:.3f}s")

        # Name the staged root component cleanly so the inserted assembly is easy to identify
        try:
            clean_label = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", str(board_label or "EasyEDA_PCB")).strip("_")
            if clean_label:
                stage_design.rootComponent.name = clean_label
        except Exception:
            pass

        _import_stage_label = "Fusion 生成原生 .f3d 归档"
        _log(f"[IMPORT STAGE] START staged_relay: exportFusionArchive -> {os.path.basename(f3d_path)}")
        te = time.time()
        export_mgr = stage_design.exportManager
        f3d_opts = export_mgr.createFusionArchiveExportOptions(f3d_path, stage_design.rootComponent)
        exp_ok = export_mgr.execute(f3d_opts)
        stats["exportF3dSec"] = time.time() - te
        if not exp_ok or not os.path.isfile(f3d_path) or os.path.getsize(f3d_path) == 0:
            raise RuntimeError(f"FusionArchive export failed (ok={exp_ok}, path={f3d_path})")
        stats["f3dBytes"] = float(os.path.getsize(f3d_path))
        _log(
            f"[IMPORT STAGE] DONE  staged_relay: exportFusionArchive: {stats['exportF3dSec']:.3f}s "
            f"({stats['f3dBytes'] / 1048576.0:.2f} MB)"
        )
        return f3d_path, stats
    except Exception:
        try:
            if os.path.exists(f3d_path):
                os.remove(f3d_path)
            if os.path.isdir(stage_dir):
                os.rmdir(stage_dir)
        except Exception:
            pass
        raise
    finally:
        if stage_doc is not None:
            tc0 = time.time()
            try:
                stage_doc.close(False)
            except Exception as close_exc:
                _log(f"[IMPORT STAGE] WARN close temporary stage_doc failed: {close_exc}")
            stats["closeStageSec"] = time.time() - tc0
            _log(f"[IMPORT STAGE] DONE  staged_relay: close stage_doc: {stats['closeStageSec']:.3f}s")


def _import_step(
    filepath: str,
    component_designators: Optional[List[str]] = None,
    board_regions: Optional[List[Dict[str, Any]]] = None,
    component_poses: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    global _imported_design, _imported_doc_name, _board_occs, _known_component_designators, _import_stage_label
    t_total_start = time.time()
    t_import_s = 0.0
    t_prune_s = 0.0
    t_place_s = 0.0
    t_constraint_s = 0.0
    t_relay_export_s = 0.0
    t_relay_insert_s = 0.0
    import_strategy = "direct_step"
    _import_stage_label = "Fusion 360 准备导入 STEP"
    app = _get_app()
    if not app:
        return False, "Fusion Application unavailable", {}

    if component_designators:
        _known_component_designators = [str(d).strip() for d in component_designators if str(d).strip()]

    all_regions = list(board_regions or [])
    selected_regions = [r for r in all_regions if r.get("selected", True)]
    use_outline_filter = _export_by_outline() and len(all_regions) > 0 and len(selected_regions) > 0
    do_split = use_outline_filter and _split_multi_boards() and len(selected_regions) > 1

    size_bytes = os.path.getsize(filepath)
    size_mb = size_bytes / 1e6
    _log(
        f"[IMPORT START] file={os.path.basename(filepath)} ({size_bytes} bytes / {size_mb:.2f} MB), "
        f"importMode={_opts.get('importMode')}, constraintMode={_constraint_mode()}, groundBoard={_ground_board()}, "
        f"outlineFilter={use_outline_filter}, selectedBoards={len(selected_regions)}/{len(all_regions)}, "
        f"split={do_split}, replaceExisting={_replace_existing()}, designators={len(_known_component_designators)}"
    )
    im = app.importManager
    active_design = (
        (adsk.fusion.Design.cast(app.activeProduct) if FUSION_AVAILABLE else getattr(app, "activeProduct", None))
        if _import_active()
        else None
    )
    new_doc = active_design is None

    old_boards_to_delete: List[Any] = []
    preserved_worlds: Dict[str, Matrix4] = {}

    try:
        if not new_doc and active_design is not None:
            design = active_design
            target_doc = app.activeDocument
            active_doc_name = target_doc.name if target_doc else "-"
            active_mode = "Parametric" if _is_parametric(design) else "Direct"
            existing_root_cnt = design.rootComponent.occurrences.count
            existing_all_cnt = design.rootComponent.allOccurrences.count
            _log(
                f"[IMPORT TARGET] active design '{active_doc_name}' (designType={active_mode}, "
                f"existingRootOccs={existing_root_cnt}, existingAllOccs={existing_all_cnt})"
            )

            if _replace_existing():
                _find_boards()
                for b in _board_occs:
                    try:
                        if b and b.isValid:
                            bid = _get_attr(b, "board") or "default"
                            preserved_worlds[bid] = _m2l(b.transform2)
                            old_boards_to_delete.append(b)
                    except Exception:
                        pass

            created_boards: List[Any] = []
            base_board_label = re.sub(r"^jlceda_mcad_[a-zA-Z0-9]+_", "", os.path.splitext(os.path.basename(filepath))[0]) or "EasyEDA_PCB"
            use_relay = _should_use_staged_f3d_relay(
                design,
                use_outline_filter,
                len(selected_regions),
                len(all_regions),
                do_split,
            )

            relay_succeeded = False
            if use_relay and target_doc is not None:
                import_strategy = "staged_f3d_relay"
                _log(
                    f"[IMPORT STRATEGY] staged_f3d_relay ENABLED "
                    f"(Parametric active design: rootOccs={existing_root_cnt}, allOccs={existing_all_cnt}, "
                    f"outlineFilter={use_outline_filter}, split={do_split})"
                )
                relay_tasks: List[Tuple[str, List[str], str]] = []
                if do_split:
                    for reg in selected_regions:
                        rid = str(reg.get("id", "board"))
                        relay_tasks.append((rid, [rid], f"{base_board_label}_{rid}"))
                else:
                    keep_ids = [str(r["id"]) for r in selected_regions] if use_outline_filter else []
                    first_bid = keep_ids[0] if len(keep_ids) == 1 else "board-1"
                    relay_tasks.append((first_bid, keep_ids, base_board_label))

                staged_files: List[Tuple[str, str]] = []
                try:
                    for idx_t, (bid, k_ids, b_label) in enumerate(relay_tasks, start=1):
                        if len(relay_tasks) > 1:
                            _import_stage_label = f"Fusion 极速中转板框 ({idx_t}/{len(relay_tasks)})"
                        f3d_file, st = _stage_step_to_f3d_via_new_doc(
                            app, im, filepath, k_ids, all_regions, component_poses or [], board_label=b_label
                        )
                        t_import_s += st["stepNewDocSec"]
                        t_prune_s += st["directPruneSec"]
                        t_relay_export_s += st["exportF3dSec"]
                        staged_files.append((bid, f3d_file))

                    # Reactivate user's target document & insert native .f3d archive(s)
                    try:
                        target_doc.activate()
                    except Exception:
                        pass
                    try:
                        prod = target_doc.products.itemByProductType("DesignProductType")
                        refreshed = adsk.fusion.Design.cast(prod) if FUSION_AVAILABLE else prod
                        if refreshed is not None:
                            design = refreshed
                    except Exception:
                        pass

                    for idx_f, (bid, f3d_file) in enumerate(staged_files, start=1):
                        _import_stage_label = (
                            f"Fusion 极速插回原生 .f3d ({idx_f}/{len(staged_files)})"
                            if len(staged_files) > 1
                            else "Fusion 极速插回原生 .f3d 到当前装配"
                        )
                        _log(f"[IMPORT STAGE] START staged_relay: importToTarget2(.f3d -> '{active_doc_name}') bid={bid}")
                        ti0 = time.time()
                        occs = _import_archive_into_target(im, design, f3d_file)
                        dt_ins = time.time() - ti0
                        t_relay_insert_s += dt_ins
                        _log(
                            f"[IMPORT STAGE] DONE  staged_relay: importToTarget2(.f3d): {dt_ins:.3f}s "
                            f"(createdTopOccs={len(occs)}, allOccsNow={design.rootComponent.allOccurrences.count})"
                        )
                        for top_occ in occs:
                            _set_attr(top_occ, "board", bid)
                            override_w = (
                                preserved_worlds.get(bid)
                                or preserved_worlds.get("1")
                                or preserved_worlds.get("default")
                            )
                            _import_stage_label = "Fusion 放置板框定位"
                            tl = time.time()
                            _place_board(initial=True, override_world=override_w, target_occs=[top_occ])
                            dt_l = time.time() - tl
                            t_place_s += dt_l
                            _log(f"[IMPORT STAGE] DONE  _place_board: {dt_l:.3f}s")
                            created_boards.append(top_occ)
                    relay_succeeded = len(created_boards) > 0
                except Exception as relay_exc:
                    err_lower = str(relay_exc).lower()
                    if "零件设计文档" in str(relay_exc) or "part design" in err_lower or "single component" in err_lower:
                        _log(f"Active document is Part Design mode during .f3d insert, auto-falling back to new document: {relay_exc}")
                        new_doc = True
                        relay_succeeded = True  # handled via new_doc fallback
                    else:
                        _record_error("staged_f3d_relay_fallback", relay_exc)
                        _log("[IMPORT STRATEGY] staged_f3d_relay failed -> reactivating target doc and falling back to direct STEP import")
                        try:
                            target_doc.activate()
                        except Exception:
                            pass
                        created_boards.clear()
                        import_strategy = "direct_step_fallback"
                finally:
                    for _, f3d_file in staged_files:
                        try:
                            if os.path.exists(f3d_file):
                                os.remove(f3d_file)
                            parent_dir = os.path.dirname(f3d_file)
                            if parent_dir and os.path.basename(parent_dir).startswith("jlceda_stage_"):
                                os.rmdir(parent_dir)
                        except Exception:
                            pass

            if not new_doc and not relay_succeeded:
                try:
                    if do_split:
                        for idx_r, reg in enumerate(selected_regions):
                            rid = str(reg.get("id", "board"))
                            _import_stage_label = f"Fusion 导入 STEP ({idx_r + 1}/{len(selected_regions)})"
                            t0 = time.time()
                            occs = _import_single_step_into_target(im, design, filepath)
                            t_import_s += time.time() - t0
                            for top_occ in occs:
                                try:
                                    if top_occ.component:
                                        top_occ.component.name = f"{top_occ.component.name}_{rid}"
                                except Exception:
                                    pass
                                _set_attr(top_occ, "board", rid)
                                host_c = top_occ.component if (top_occ.component and top_occ.component.occurrences.count > 0) else design.rootComponent
                                _import_stage_label = f"Fusion 批量裁剪板框 {rid}"
                                tp = time.time()
                                _prune_board_to_regions(host_c, top_occ, [rid], all_regions, component_poses or [], design=design)
                                t_prune_s += time.time() - tp
                                _import_stage_label = "Fusion 放置板框定位"
                                tl = time.time()
                                _place_board(initial=True, override_world=preserved_worlds.get(rid), target_occs=[top_occ])
                                t_place_s += time.time() - tl
                                created_boards.append(top_occ)
                    else:
                        _import_stage_label = "Fusion 导入 STEP 几何"
                        _log("[IMPORT STAGE] START importToTarget2 (single STEP)")
                        t0 = time.time()
                        occs = _import_single_step_into_target(im, design, filepath)
                        dt_imp = time.time() - t0
                        t_import_s += dt_imp
                        _log(f"[IMPORT STAGE] DONE  importToTarget2: {dt_imp:.3f}s (createdTopOccs={len(occs)}, allOccsNow={design.rootComponent.allOccurrences.count})")
                        keep_ids = [str(r["id"]) for r in selected_regions] if use_outline_filter else []
                        first_bid = keep_ids[0] if len(keep_ids) == 1 else "board-1"
                        for top_occ in occs:
                            _set_attr(top_occ, "board", first_bid)
                            if use_outline_filter and len(keep_ids) < len(all_regions):
                                host_c = top_occ.component if (top_occ.component and top_occ.component.occurrences.count > 0) else design.rootComponent
                                _import_stage_label = "Fusion 批量裁剪未选板框"
                                _log(f"[IMPORT STAGE] START _prune_board_to_regions keep={keep_ids}")
                                tp = time.time()
                                _prune_board_to_regions(host_c, top_occ, keep_ids, all_regions, component_poses or [], design=design)
                                dt_p = time.time() - tp
                                t_prune_s += dt_p
                                _log(f"[IMPORT STAGE] DONE  _prune_board_to_regions: {dt_p:.3f}s")
                            override_w = preserved_worlds.get(first_bid) or preserved_worlds.get("1") or preserved_worlds.get("default")
                            _import_stage_label = "Fusion 放置板框定位"
                            tl = time.time()
                            _place_board(initial=True, override_world=override_w, target_occs=[top_occ])
                            dt_l = time.time() - tl
                            t_place_s += dt_l
                            _log(f"[IMPORT STAGE] DONE  _place_board: {dt_l:.3f}s")
                            created_boards.append(top_occ)
                except Exception as active_exc:
                    err_lower = str(active_exc).lower()
                    if "零件设计文档" in str(active_exc) or "part design" in err_lower or "single component" in err_lower:
                        _log(f"Active document is Part Design mode, auto-falling back to new document: {active_exc}")
                        new_doc = True
                    else:
                        raise

            if not new_doc:
                _board_occs = created_boards
                for old_b in old_boards_to_delete:
                    try:
                        if old_b and old_b.isValid:
                            _safe_set_grounded(old_b, False)
                            old_b.deleteMe()
                    except Exception:
                        _log("Previous board cleanup failed: " + traceback.format_exc()[:200])

        if new_doc or active_design is None:
            import_strategy = "new_doc_direct_step"
            _log("[IMPORT TARGET] new Fusion document (importToNewDocument)")
            _import_stage_label = "Fusion 新建文档并导入 STEP"
            t0 = time.time()
            step_opts = im.createSTEPImportOptions(filepath)
            try:
                step_opts.isViewFit = False
            except Exception:
                pass
            doc = im.importToNewDocument(step_opts)
            dt_new = time.time() - t0
            t_import_s += dt_new
            _log(f"[IMPORT STAGE] DONE  importToNewDocument: {dt_new:.3f}s")
            design = (
                adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType"))
                if doc
                else None
            )
            if not design:
                design = adsk.fusion.Design.cast(app.activeProduct)
            _board_occs = []
            if design:
                # Explicitly switch newly created document to DirectDesignType BEFORE pruning!
                # Fusion's importToNewDocument inherits user's Parametric preference by default;
                # pruning in Direct mode is ~100x faster AND prevents BaseFeature cascade deletion
                # from wiping out the kept board's PCB substrate BRepBody!
                needs_new_doc_prune = bool(
                    do_split or (use_outline_filter and len(selected_regions) < len(all_regions))
                )
                if needs_new_doc_prune and FUSION_AVAILABLE:
                    try:
                        if design.designType != adsk.fusion.DesignTypes.DirectDesignType:
                            design.designType = adsk.fusion.DesignTypes.DirectDesignType
                            _log("[IMPORT STAGE] Switched new document to DirectDesignType before board pruning")
                    except Exception as dt_exc:
                        _log(f"[IMPORT STAGE] DirectDesignType switch skipped (will use RemoveFeature): {dt_exc}")

                root_occs = design.rootComponent.occurrences
                if do_split:
                    first_occs = [root_occs.item(i) for i in range(root_occs.count)]
                    first_rid = str(selected_regions[0]["id"])
                    for o in first_occs:
                        _set_attr(o, "board", first_rid)
                        host_c = o.component if (o.component and o.component.occurrences.count > 0) else design.rootComponent
                        _import_stage_label = f"Fusion 裁剪板框 {first_rid}"
                        tp = time.time()
                        _prune_board_to_regions(host_c, o, [first_rid], all_regions, component_poses or [], design=design)
                        t_prune_s += time.time() - tp
                        tl = time.time()
                        _place_board(initial=True, target_occs=[o])
                        t_place_s += time.time() - tl
                        _board_occs.append(o)
                    for idx_r, reg in enumerate(selected_regions[1:], start=2):
                        rid = str(reg["id"])
                        _import_stage_label = f"Fusion 导入 STEP ({idx_r}/{len(selected_regions)})"
                        t_ex = time.time()
                        extra_occs = _import_single_step_into_target(im, design, filepath)
                        t_import_s += time.time() - t_ex
                        for o in extra_occs:
                            try:
                                if o.component:
                                    o.component.name = f"{o.component.name}_{rid}"
                            except Exception:
                                pass
                            _set_attr(o, "board", rid)
                            host_c = o.component if (o.component and o.component.occurrences.count > 0) else design.rootComponent
                            _import_stage_label = f"Fusion 裁剪板框 {rid}"
                            tp = time.time()
                            _prune_board_to_regions(host_c, o, [rid], all_regions, component_poses or [], design=design)
                            t_prune_s += time.time() - tp
                            tl = time.time()
                            _place_board(initial=True, target_occs=[o])
                            t_place_s += time.time() - tl
                            _board_occs.append(o)
                else:
                    if root_occs.count == 1:
                        top_o = root_occs.item(0)
                        keep_ids = [str(r["id"]) for r in selected_regions] if use_outline_filter else []
                        _set_attr(top_o, "board", keep_ids[0] if len(keep_ids) == 1 else "board-1")
                        if use_outline_filter and len(keep_ids) < len(all_regions):
                            host_c = top_o.component if (top_o.component and top_o.component.occurrences.count > 0) else design.rootComponent
                            _import_stage_label = "Fusion 批量裁剪未选板框"
                            tp = time.time()
                            _prune_board_to_regions(host_c, top_o, keep_ids, all_regions, component_poses or [], design=design)
                            t_prune_s += time.time() - tp
                        _board_occs = [top_o]
                        tl = time.time()
                        _place_board(initial=True, target_occs=[top_o])
                        t_place_s += time.time() - tl
                    elif use_outline_filter and len(selected_regions) < len(all_regions):
                        keep_ids = [str(r["id"]) for r in selected_regions]
                        _import_stage_label = "Fusion 批量裁剪未选板框"
                        tp = time.time()
                        _prune_board_to_regions(design.rootComponent, None, keep_ids, all_regions, component_poses or [], design=design)
                        t_prune_s += time.time() - tp

                # Enable Parametric timeline only AFTER fast Direct-mode pruning completes
                if _constraint_mode() == "none":
                    try:
                        if design.designType != adsk.fusion.DesignTypes.DirectDesignType:
                            design.designType = adsk.fusion.DesignTypes.DirectDesignType
                    except Exception:
                        pass
                else:
                    try:
                        if design.designType != adsk.fusion.DesignTypes.ParametricDesignType:
                            design.designType = adsk.fusion.DesignTypes.ParametricDesignType
                    except Exception:
                        pass
    except Exception as exc:
        err = traceback.format_exc()
        _record_error("import_step", exc, f"filepath={filepath}")
        _last_import_report.clear()
        _last_import_report.update(
            {
                "time": _now_ms_str(),
                "ok": False,
                "filepath": filepath,
                "error": str(exc),
                "traceback": err[:3000],
            }
        )
        return False, err.splitlines()[-1] if err else "Import exception", {}

    if not design:
        return False, "No active Fusion design after import", {}

    _imported_design = design
    try:
        _imported_doc_name = app.activeDocument.name if app.activeDocument else ""
    except Exception:
        _imported_doc_name = ""

    _import_stage_label = "Fusion 建立整板刚性组"
    _log(f"[IMPORT STAGE] START _apply_board_constraints mode={_constraint_mode()} groundBoard={_ground_board()}")
    tc = time.time()
    constraint_result = _apply_board_constraints(design, _constraint_mode(), _known_component_designators)
    t_constraint_s = time.time() - tc
    _log(f"[IMPORT STAGE] DONE  _apply_board_constraints: {t_constraint_s:.3f}s ({constraint_result.get('summary', '')})")
    _import_stage_label = ""

    try:
        if app.activeViewport:
            app.activeViewport.refresh()
    except Exception:
        pass

    occ_count = design.rootComponent.allOccurrences.count
    total_s = time.time() - t_total_start
    timings = {
        "strategy": import_strategy,
        "importSec": round(t_import_s, 2),
        "pruneSec": round(t_prune_s, 2),
        "relayExportF3dSec": round(t_relay_export_s, 2),
        "relayInsertF3dSec": round(t_relay_insert_s, 2),
        "placeSec": round(t_place_s, 2),
        "constraintSec": round(t_constraint_s, 2),
        "totalSec": round(total_s, 2),
    }
    summary_suffix = f" | {constraint_result.get('summary', '')}" if constraint_result.get("summary") else ""
    _last_import_report.clear()
    _last_import_report.update(
        {
            "time": _now_ms_str(),
            "ok": occ_count > 0,
            "strategy": import_strategy,
            "filepath": filepath,
            "document": _imported_doc_name,
            "designType": "Parametric" if _is_parametric(design) else "Direct",
            "occCount": occ_count,
            "boardCount": len(_board_occs),
            "requestedBoardRegions": len(board_regions or []),
            "timings": timings,
            "constraints": constraint_result,
        }
    )
    _log(
        f"[IMPORT SUMMARY] strategy={import_strategy} | total={total_s:.3f}s | stepImport={t_import_s:.3f}s | "
        f"prune={t_prune_s:.3f}s | f3dExport={t_relay_export_s:.3f}s | f3dInsert={t_relay_insert_s:.3f}s | "
        f"place={t_place_s:.3f}s | constraint={t_constraint_s:.3f}s | occs={occ_count} | "
        f"doc='{_imported_doc_name}' | designType={'Parametric' if _is_parametric(design) else 'Direct'}{summary_suffix}"
    )
    return occ_count > 0, f"{_imported_doc_name} ({occ_count} occs, {total_s:.1f}s){summary_suffix}", constraint_result


# ==================== Bidirectional Mapping & Operations ====================
def _ensure_board_contexts_initialized(design: Any) -> None:
    if _board_contexts:
        return
    hosts = _resolve_constraint_hosts(design)
    for bid, host_comp, top_occ, host_occ in hosts:
        children = []
        for i in range(host_comp.occurrences.count):
            o = host_comp.occurrences.item(i)
            if getattr(o, "isValid", True):
                children.append(o)
        comp_occs: List[Tuple[Any, str]] = []
        fixed_occs: List[Any] = []
        anchor_occ = None
        for o in children:
            short = o.name.split(":")[0].strip()
            role, matched_d = classify_occurrence_role(short, _known_component_designators or None)
            if role == "anchor":
                anchor_occ = o
            elif role == "component":
                comp_occs.append((o, matched_d))
            else:
                fixed_occs.append(o)
        sub_occ = _find_primary_substrate_occ(fixed_occs)
        _record_board_context(
            bid, top_occ, host_comp, sub_occ, anchor_occ, fixed_occs, comp_occs, host_occ=host_occ, design=design
        )


def _do_build_mapping(components: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    global _imported_doc_name, _known_component_designators
    design = _get_design()
    if not design:
        return []
    app = _get_app()
    if app and app.activeDocument:
        _imported_doc_name = app.activeDocument.name

    _known_component_designators = [
        str(c.get("designator", "")).strip() for c in components if str(c.get("designator", "")).strip()
    ]

    _find_boards()
    _ensure_board_contexts_initialized(design)

    designator_map.clear()
    name_to_designator.clear()
    _initial_offsets.clear()
    _occ_objs.clear()
    _last_positions.clear()

    mapping: List[Dict[str, str]] = []
    # Prefer direct board-child occurrences (as root proxies) over deep sub-part occurrences
    # so nested footprint meshes can never shadow or steal a component designator!
    direct_items: List[Tuple[Any, str]] = []
    direct_paths = set()
    for ctx in _board_contexts.values():
        hc = ctx.get("host_comp")
        host_o = ctx.get("host_occ") or ctx.get("top_occ")
        if hc is None or getattr(hc, "occurrences", None) is None:
            continue
        for i in range(hc.occurrences.count):
            raw_o = hc.occurrences.item(i)
            try:
                if not getattr(raw_o, "isValid", True):
                    continue
                proxy_o = _as_root_proxy(raw_o, host_o, design)
                short = proxy_o.name.split(":")[0].strip()
                if short and short != ANCHOR_COMP_NAME:
                    fp = getattr(proxy_o, "fullPathName", proxy_o.name)
                    if fp not in direct_paths:
                        direct_paths.add(fp)
                        direct_items.append((proxy_o, short))
            except Exception:
                pass

    all_occs = design.rootComponent.allOccurrences
    fallback_items: List[Tuple[Any, str]] = []
    for i in range(all_occs.count):
        o = all_occs.item(i)
        if _in_board(o):
            short = o.name.split(":")[0].strip()
            fp = getattr(o, "fullPathName", o.name)
            if short and short != ANCHOR_COMP_NAME and fp not in direct_paths:
                fallback_items.append((o, short))

    occ_items: List[Tuple[Any, str]] = direct_items + fallback_items

    def _exact_prefix_match(short_name: str, designator: str) -> bool:
        return short_name.split("~")[0].strip() == designator

    used_full_paths = set()
    for comp_data in components:
        designator = str(comp_data.get("designator", "")).strip()
        if not designator:
            continue
        matched_occ = None
        matched_short = ""
        # Pass 1: exact "<Designator>~..." prefix among direct board children
        for o, short_name in direct_items:
            fp = getattr(o, "fullPathName", o.name)
            if fp in used_full_paths:
                continue
            if _exact_prefix_match(short_name, designator):
                matched_occ = o
                matched_short = short_name
                used_full_paths.add(fp)
                break
        # Pass 2: general match across direct board children
        if matched_occ is None:
            for o, short_name in direct_items:
                fp = getattr(o, "fullPathName", o.name)
                if fp in used_full_paths:
                    continue
                if match_designator(short_name, designator):
                    matched_occ = o
                    matched_short = short_name
                    used_full_paths.add(fp)
                    break
        # Pass 3: fallback to allOccurrences inside tracked board(s)
        if matched_occ is None:
            for o, short_name in fallback_items:
                fp = getattr(o, "fullPathName", o.name)
                if fp in used_full_paths:
                    continue
                if _exact_prefix_match(short_name, designator) or match_designator(short_name, designator):
                    matched_occ = o
                    matched_short = short_name
                    used_full_paths.add(fp)
                    break
        if matched_occ is not None:
            bid = _board_id_for_occ(matched_occ)
            _designator_to_board_id[designator] = bid
            designator_map[designator] = matched_occ.name
            _occ_objs[designator] = matched_occ
            name_to_designator[matched_short] = designator
            mapping.append({"designator": designator, "fusion360Name": matched_short})

            fx, fy, fz, frot = _get_occ_transform(matched_occ, designator)
            eda_x = float(comp_data.get("x", 0.0))
            eda_y = float(comp_data.get("y", 0.0))
            eda_rot = float(comp_data.get("rotation", 0.0))
            _initial_offsets[designator] = (eda_x, eda_y, eda_rot, fx, fy, fz, frot)
            _last_positions[designator] = (fx * 10.0, fy * 10.0, frot)

    _refresh_board_context_snapshots()
    matched_set = {m["designator"] for m in mapping}
    unmapped = [d for d in _known_component_designators if d not in matched_set]
    _last_mapping_report.clear()
    _last_mapping_report.update(
        {
            "time": _now_ms_str(),
            "inputCount": len(components),
            "matchedCount": len(mapping),
            "boardCount": len(_board_contexts),
            "unmappedCount": len(unmapped),
            "unmappedDesignators": unmapped[:60],
            "candidateOccCount": len(occ_items),
            "candidateOccSample": [short_name for _, short_name in occ_items[:80]],
        }
    )
    _log(f"Mapping built: {len(mapping)} / {len(components)} components matched across {len(_board_contexts)} board(s)")
    return mapping


def _do_position_update(designator: str, x_mm: float, y_mm: float, rotation: float) -> None:
    _sync_board_rigid_carry()
    occ = _resolve_occ(designator)
    if not occ:
        return
    offset = _initial_offsets.get(designator)
    if offset:
        new_fx, new_fy, new_fz, new_rot = eda_to_fusion_local(x_mm, y_mm, rotation, offset)
    else:
        _, _, new_fz, _ = _get_occ_transform(occ, designator)
        new_fx = x_mm / 10.0
        new_fy = y_mm / 10.0
        new_rot = rotation
    try:
        cur_fx, cur_fy, _cur_fz, cur_rot = _get_occ_transform(occ, designator)
        if (
            abs(new_fx - cur_fx) * 10.0 < 0.03
            and abs(new_fy - cur_fy) * 10.0 < 0.03
            and abs(angle_diff_deg(new_rot, cur_rot)) < 0.2
        ):
            return
        _set_occ_transform(occ, new_fx, new_fy, new_fz, new_rot, designator)
        updated_local = _occ_local_mat(occ, designator)
        rx, ry, _rz, rrot = extract_local_pose(updated_local)
        # If a managed RigidGroup (whole-board mode) or legacy joint resisted transform2,
        # temporarily release the board's single managed RigidGroup, apply exact pose, and re-bind in O(1).
        err_xy = math.hypot((rx - new_fx) * 10.0, (ry - new_fy) * 10.0)
        err_rot = abs(angle_diff_deg(rrot, new_rot))
        if err_xy > 0.08 or err_rot > 0.5:
            design = _get_design()
            if design:
                bid_cur = _designator_to_board_id.get(designator)
                ctx_cur = _board_contexts.get(bid_cur) if bid_cur else None
                if get_interaction_mode() == "board_move" and ctx_cur and ctx_cur.get("host_comp") is not None:
                    _clear_managed_constraints(design, ctx_cur.get("host_comp"), ctx_cur.get("top_occ"))
                    _set_occ_transform(occ, new_fx, new_fy, new_fz, new_rot, designator)
                    _apply_constraints_to_single_host(
                        design,
                        bid_cur or "board-1",
                        ctx_cur["host_comp"],
                        ctx_cur.get("top_occ"),
                        "rigid",
                        _known_component_designators,
                    )
                    updated_local = _occ_local_mat(occ, designator)
                    rx, ry, _rz, rrot = extract_local_pose(updated_local)
                elif _delete_managed_joint_for_designator(design, designator):
                    _set_occ_transform(occ, new_fx, new_fy, new_fz, new_rot, designator)
                    updated_local = _occ_local_mat(occ, designator)
                    rx, ry, _rz, rrot = extract_local_pose(updated_local)
        _last_positions[designator] = (rx * 10.0, ry * 10.0, rrot)
        _log(
            f"EDA -> Fusion move {designator}: eda=({x_mm:.2f}, {y_mm:.2f}mm, {rotation:.1f}deg) "
            f"-> local=({rx * 10.0:.2f}, {ry * 10.0:.2f}mm, {rrot:.1f}deg)"
        )
        # Keep board-relative snapshot up-to-date for subsequent Board moves
        bid = _designator_to_board_id.get(designator)
        if bid and bid in _board_contexts:
            _board_contexts[bid]["saved_comp_locals"][designator] = updated_local
        app = _get_app()
        if app and getattr(app, "activeViewport", None):
            try:
                app.activeViewport.refresh()
            except Exception:
                pass
        _schedule_capture()
    except Exception as exc:
        _record_error(f"position_update:{designator}", exc)


def _snapshot_positions() -> None:
    _refresh_board_context_snapshots()
    for designator in list(designator_map.keys()):
        try:
            occ = _resolve_occ(designator)
            if occ:
                fx, fy, _fz, frot = _get_occ_transform(occ, designator)
                _last_positions[designator] = (fx * 10.0, fy * 10.0, frot)
        except Exception:
            pass


def _do_cross_probe(designator: str) -> None:
    occ_name = designator_map.get(designator)
    occ = _resolve_occ(designator)
    if not occ:
        return
    app = _get_app()
    if not app:
        return

    try:
        x, y, z = _get_world_xyz(occ)
        vp = app.activeViewport
        if vp:
            camera = vp.camera
            target = camera.target
            eye = camera.eye
            dx, dy, dz = x - target.x, y - target.y, z - target.z
            camera.target = adsk.core.Point3D.create(x, y, z)
            camera.eye = adsk.core.Point3D.create(eye.x + dx, eye.y + dy, eye.z + dz)
            camera.isSmoothTransition = True
            vp.camera = camera
    except Exception:
        pass

    try:
        sel = app.userInterface.activeSelections
        sel.clear()
        sel.add(occ)
        _last_selected.clear()
        _last_selected.add(occ.name)
    except Exception:
        try:
            comp = occ.component
            if comp and occ_name:
                orig_opacity = comp.opacity
                comp.opacity = 0.35

                def _restore() -> None:
                    _call_main_fire(_restore_opacity, occ_name, orig_opacity)

                t = threading.Timer(1.2, _restore)
                t.daemon = True
                t.start()
        except Exception:
            pass


def _restore_opacity(occ_name: str, orig_opacity: float) -> None:
    design = _get_design()
    if not design:
        return
    try:
        occ = design.rootComponent.allOccurrences.itemByName(occ_name)
        if occ and occ.component:
            occ.component.opacity = orig_opacity
    except Exception:
        pass


def _do_delete_object(designator: str) -> None:
    occ = _resolve_occ(designator)
    occ_name = designator_map.pop(designator, None)
    _occ_objs.pop(designator, None)
    _initial_offsets.pop(designator, None)
    _last_positions.pop(designator, None)
    bid = _designator_to_board_id.pop(designator, None)
    if bid and bid in _board_contexts:
        _board_contexts[bid]["saved_comp_locals"].pop(designator, None)
        _board_contexts[bid]["comp_occs"].pop(designator, None)
        if designator in _board_contexts[bid]["designators"]:
            _board_contexts[bid]["designators"].remove(designator)
    if not occ_name:
        return
    short_name = occ_name.split(":")[0].strip()
    name_to_designator.pop(short_name, None)

    design = _get_design()
    if not design or not occ:
        return

    _delete_managed_joint_for_designator(design, designator)

    deleted_body = False
    try:
        bodies = occ.component.bRepBodies if occ.component else None
        if bodies:
            for i in range(bodies.count):
                body = bodies.item(i)
                if match_designator(body.name, designator):
                    body.deleteMe()
                    deleted_body = True
                    _log(f"Deleted body '{body.name}' for {designator}")
                    break
    except Exception:
        _log(f"Body delete check error for {designator}: " + traceback.format_exc()[:200])

    if not deleted_body:
        try:
            comp = occ.component
            if comp:
                all_occs = design.rootComponent.allOccurrences
                ref_count = sum(
                    1 for i in range(all_occs.count) if all_occs.item(i).component == comp
                )
                if ref_count <= 1:
                    occ.deleteMe()
                    _log(f"Deleted occurrence '{occ_name}' for {designator}")
                else:
                    _log(f"Skipped deleting shared component '{occ_name}' ({ref_count} refs)")
            else:
                occ.deleteMe()
        except Exception:
            _log(f"Occurrence delete failed for {designator}: " + traceback.format_exc()[:200])


# ==================== Fusion -> EDA Polling ====================
def _is_fusion_busy() -> bool:
    try:
        app = _get_app()
        if not app:
            return False
        cmd = app.userInterface.activeCommand
        return cmd not in ("SelectCommand", "")
    except Exception:
        return False


def _extract_selected_occurrence_name(entity: Any) -> str:
    try:
        if FUSION_AVAILABLE:
            occ = adsk.fusion.Occurrence.cast(entity)
            if occ and occ.isValid:
                return occ.name
            ctx = getattr(entity, "assemblyContext", None)
            if ctx and getattr(ctx, "isValid", False):
                return ctx.name
    except Exception:
        pass
    return str(getattr(entity, "name", "") or "")


def _check_document_changed() -> bool:
    global monitor_enabled
    app = _get_app()
    if not app or not _imported_doc_name:
        return False
    try:
        cur_name = app.activeDocument.name if app.activeDocument else ""
        if cur_name and cur_name != _imported_doc_name:
            _log(f"Active document changed: '{_imported_doc_name}' -> '{cur_name}'")
            monitor_enabled = False
            _stop_poll_timer()
            _push_to_client({"type": "document_changed", "document": cur_name})
            return True
    except Exception:
        pass
    return False


def _check_selection() -> List[Dict[str, Any]]:
    global _last_selected
    results: List[Dict[str, Any]] = []
    if not monitor_enabled or _is_fusion_busy():
        return results
    app = _get_app()
    if not app or not _get_design():
        return results
    try:
        current = set()
        sel = app.userInterface.activeSelections
        for i in range(sel.count):
            item = sel.item(i)
            if item and item.entity:
                nm = _extract_selected_occurrence_name(item.entity)
                if nm:
                    current.add(nm)
        new_sel = current - _last_selected
        for nm in new_sel:
            short = nm.split(":")[0].strip()
            des = name_to_designator.get(short)
            if des:
                occ = _resolve_occ(des)
                eda_x, eda_y, eda_rot = 0.0, 0.0, 0.0
                if occ:
                    try:
                        fx, fy, _fz, frot = _get_occ_transform(occ, des)
                        eda_x, eda_y, eda_rot = fusion_local_to_eda(
                            fx, fy, frot, _initial_offsets.get(des)
                        )
                    except Exception:
                        pass
                results.append(
                    {
                        "type": "cross_probe_from_fusion360",
                        "designator": des,
                        "x": eda_x,
                        "y": eda_y,
                        "rotation": eda_rot,
                    }
                )
        _last_selected = current
    except Exception as exc:
        _log(f"Selection check error: {exc}")
    return results


def _do_poll_positions() -> List[Dict[str, Any]]:
    if not monitor_enabled or not designator_map or _is_fusion_busy():
        return []
    if not _get_design():
        return []

    # FIRST: If the user moved a Board model (or top PCB assembly), rigidly carry all its
    # components so their board-relative poses stay invariant and emit ZERO false EDA moves!
    if _sync_board_rigid_carry():
        return []

    # Always keep fixed PCB layers (copper/silkscreen/vias) strictly locked to Board
    _enforce_fixed_board_parts_locked()

    # In 'board_move' (Whole-PCB Move) mode, components are rigidly fixed to the Board like
    # Blender parent-child objects; never emit spurious individual component moves to EDA!
    if get_interaction_mode() == "board_move":
        return []

    updates: List[Dict[str, Any]] = []
    deleted_designators: List[str] = []

    for designator, occ_name in list(designator_map.items()):
        try:
            occ = _resolve_occ(designator)
            if not occ:
                _log(f"Detected deletion in Fusion: {designator} ({occ_name})")
                deleted_designators.append(designator)
                updates.append({"type": "delete_from_fusion360", "designator": designator})
                continue

            b_world = _board_mat(designator)
            cur_local = mat_mul(mat_inv_rigid(b_world), _m2l(occ.transform2))
            # Zero-timeline PCB-plane snap in 'component_move' mode: keeps dragged components
            # locked smoothly onto the PCB plane at ANY board rotation/tilt!
            init_off = _initial_offsets.get(designator)
            if get_interaction_mode() == "component_move":
                bid_snap = _designator_to_board_id.get(designator)
                ref_local = (
                    _board_contexts[bid_snap]["saved_comp_locals"].get(designator)
                    if bid_snap and bid_snap in _board_contexts
                    else None
                ) or cur_local
                target_z = init_off[5] if init_off is not None else float(ref_local[2][3])
                _snapped, cur_local = _snap_component_to_board_plane(
                    occ, b_world, ref_local, cur_local=cur_local, orig_fz=target_z
                )
            fx, fy, _fz, frot = extract_local_pose(cur_local)
            fx_mm = fx * 10.0
            fy_mm = fy * 10.0
            last = _last_positions.get(designator)
            changed = (
                last is None
                or abs(fx_mm - last[0]) > 0.1
                or abs(fy_mm - last[1]) > 0.1
                or abs(angle_diff_deg(frot, last[2])) > 0.5
            )
            if changed:
                eda_x, eda_y, eda_rot = fusion_local_to_eda(
                    fx, fy, frot, _initial_offsets.get(designator)
                )
                _log(f"Fusion move {designator}: eda=({eda_x:.2f}, {eda_y:.2f})mm rot={eda_rot:.1f}deg")
                updates.append(
                    {
                        "type": "position_update_from_fusion360",
                        "designator": designator,
                        "x": eda_x,
                        "y": eda_y,
                        "rotation": eda_rot,
                    }
                )
                _last_positions[designator] = (fx_mm, fy_mm, frot)
                bid = _designator_to_board_id.get(designator)
                if bid and bid in _board_contexts:
                    _board_contexts[bid]["saved_comp_locals"][designator] = cur_local
        except Exception as exc:
            _log(f"Poll error on {designator}: {exc}")

    for des in deleted_designators:
        occ_name = designator_map.pop(des, None)
        if occ_name:
            name_to_designator.pop(occ_name.split(":")[0].strip(), None)
        _occ_objs.pop(des, None)
        _initial_offsets.pop(des, None)
        _last_positions.pop(des, None)
        bid = _designator_to_board_id.pop(des, None)
        if bid and bid in _board_contexts:
            _board_contexts[bid]["saved_comp_locals"].pop(des, None)
            _board_contexts[bid]["comp_occs"].pop(des, None)

    return updates


def _do_poll_and_push() -> None:
    if not monitor_enabled or not designator_map:
        return
    if _check_document_changed():
        return
    updates = _check_selection()
    updates.extend(_do_poll_positions())
    for u in updates:
        _push_to_client(u)


def _start_poll_timer() -> None:
    global _poll_active
    if _poll_active:
        return
    _poll_active = True
    _schedule_next_poll()


def _stop_poll_timer() -> None:
    global _poll_active
    _poll_active = False


def _schedule_next_poll() -> None:
    if not _poll_active or not monitor_enabled:
        return

    def _fire() -> None:
        if _poll_active and monitor_enabled:
            _call_main_fire(_do_poll_and_push)
            _schedule_next_poll()

    t = threading.Timer(_poll_interval_s, _fire)
    t.daemon = True
    t.start()


def _do_plane_guard_tick() -> None:
    """Lightweight standalone constraint guard when bidirectional sync is OFF.

    Ensures both Blender-style Board->Component rigid following AND PCB-plane component snapping
    work seamlessly during direct mouse drags even without bidirectional sync enabled!
    """
    if monitor_enabled or _importing or _carry_in_progress or not _board_contexts or _is_fusion_busy():
        return
    design = _get_design()
    if not design:
        return
    moved = _sync_board_rigid_carry()
    if not moved:
        _enforce_fixed_board_parts_locked(design)
        if get_interaction_mode() == "component_move":
            _enforce_component_plane_constraint(design)


def _start_plane_guard_timer() -> None:
    global _plane_guard_active
    if _plane_guard_active:
        return
    _plane_guard_active = True
    _schedule_next_plane_guard()


def _stop_plane_guard_timer() -> None:
    global _plane_guard_active
    _plane_guard_active = False


def _schedule_next_plane_guard() -> None:
    if not _plane_guard_active:
        return

    def _fire() -> None:
        if _plane_guard_active:
            if not monitor_enabled and _board_contexts and not _importing:
                _call_main_fire(_do_plane_guard_tick)
            _schedule_next_plane_guard()

    t = threading.Timer(_plane_guard_interval_s, _fire)
    t.daemon = True
    t.start()


# ==================== WebSocket Protocol Handler ====================
async def _send_to_client(data: Dict[str, Any]) -> None:
    if _active_client is not None:
        try:
            await _active_client.send(json.dumps(data))
        except Exception:
            pass


async def _process_upload(session_id: str) -> None:
    global _importing
    _importing = True
    try:
        await _process_upload_inner(session_id)
    finally:
        _importing = False


async def _process_upload_inner(session_id: str) -> None:
    session = _upload_sessions.pop(session_id, None)
    if not session:
        return
    t_upload_end = time.perf_counter()
    started_perf = float(session.get("startedAtPerf", t_upload_end))
    upload_elapsed_s = max(0.0001, t_upload_end - started_perf)
    total_chunks = int(session["totalChunks"])
    total_decoded = int(session.get("totalBytesDecoded", 0))
    avg_kbps = (total_decoded / 1024.0) / upload_elapsed_s
    avg_mbps = (total_decoded / (1024.0 * 1024.0)) / upload_elapsed_s
    slow_chunks = session.get("slowChunks") or []
    slow_desc = (
        ", ".join(f"#{c['index']}({c['totalMs']:.0f}ms/gap={c['gapMs']:.0f}ms)" for c in slow_chunks[:5])
        if slow_chunks
        else "none"
    )
    _log(
        f"[UPLOAD SUMMARY] session={session_id} | chunks={total_chunks} | bytes={total_decoded} "
        f"({total_decoded / 1024.0:.1f} KB) | elapsed={upload_elapsed_s:.3f}s | "
        f"avgSpeed={avg_kbps:.1f} KB/s ({avg_mbps:.2f} MB/s) | "
        f"sumFrameRead={session.get('sumFrameReadMs', 0.0):.1f}ms | "
        f"sumUnmask={session.get('sumUnmaskMs', 0.0):.1f}ms | "
        f"sumJson={session.get('sumJsonMs', 0.0):.1f}ms | "
        f"sumB64={session.get('sumB64Ms', 0.0):.1f}ms | "
        f"sumAck={session.get('sumAckMs', 0.0):.1f}ms | slowChunks=[{slow_desc}]"
    )
    await _send_to_client({"type": "upload_complete", "sessionId": session_id})

    chunks = session["chunks"]
    missing = [i for i in range(total_chunks) if i not in chunks]
    if missing:
        _log(f"[UPLOAD ERROR] session={session_id} missing chunks: {missing[:10]}")
        await _send_to_client(
            {"type": "error", "message": f"Missing upload chunks: {missing[:10]}"}
        )
        return

    raw_name = os.path.basename(str(session.get("filename", "pcbModel.step")))
    safe_name = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in raw_name)
    if not safe_name.lower().endswith((".step", ".stp")):
        safe_name += ".step"
    filepath = os.path.join(_TEMP_DIR, f"jlceda_mcad_{session_id}_{safe_name}")

    total_written = 0
    t_write0 = time.perf_counter()
    try:
        with open(filepath, "wb") as fh:
            for i in range(total_chunks):
                chunk_bytes = chunks.pop(i)
                if isinstance(chunk_bytes, str):
                    chunk_bytes = base64.b64decode(chunk_bytes)
                fh.write(chunk_bytes)
                total_written += len(chunk_bytes)
        chunks.clear()
    except Exception as exc:
        _record_error("write_temp_step", exc, f"filepath={filepath}")
        await _send_to_client({"type": "error", "message": f"Failed to write temp STEP: {exc}"})
        return
    write_ms = (time.perf_counter() - t_write0) * 1000.0
    _log(f"[TEMP STEP WRITTEN] path={filepath} | bytes={total_written} ({total_written / 1024.0:.1f} KB) | writeMs={write_ms:.1f}ms")

    await _send_to_client({"type": "import_started", "sessionId": session_id})

    designators = session.get("componentDesignators") or []
    board_regions = session.get("boardRegions") or []
    component_poses = session.get("componentPoses") or []
    selected_count = len([r for r in board_regions if r.get("selected", True)])

    if not FUSION_AVAILABLE:
        await _send_to_client(
            {
                "type": "import_complete",
                "sessionId": session_id,
                "details": (
                    f"standalone_saved ({total_written} bytes, constraint={_constraint_mode()}, "
                    f"boards={selected_count}/{len(board_regions)})"
                ),
                "savedPath": filepath,
                "constraints": {
                    "ok": True,
                    "mode": _constraint_mode(),
                    "componentDesignators": len(designators),
                    "selectedBoards": selected_count,
                    "totalBoards": len(board_regions),
                    "summary": f"standalone ({_constraint_mode()})",
                },
            }
        )
        return

    last_hb_logged = {"sec": 0}

    async def _progress_tick(elapsed_ms: float) -> None:
        sec = int(elapsed_ms / 1000.0)
        stage_now = _import_stage_label or "Fusion 360 导入中"
        if sec - last_hb_logged["sec"] >= 15:
            last_hb_logged["sec"] = sec
            _log(f"[IMPORT HEARTBEAT] session={session_id} elapsed={sec}s stage='{stage_now}'")
        await _send_to_client(
            {
                "type": "import_progress",
                "sessionId": session_id,
                "elapsed_ms": int(elapsed_ms),
                "stage": stage_now,
            }
        )

    result = await _call_main_await(
        _import_step,
        filepath,
        designators,
        board_regions,
        component_poses,
        timeout=900.0,
        on_tick=_progress_tick,
        tick_interval=3.0,
    )
    ok = bool(result[0]) if isinstance(result, tuple) else bool(result)
    details = str(result[1]) if isinstance(result, tuple) and len(result) > 1 else safe_name
    constraints = result[2] if isinstance(result, tuple) and len(result) > 2 else {}

    if ok:
        await _send_to_client(
            {
                "type": "import_complete",
                "sessionId": session_id,
                "details": details,
                "constraints": constraints,
            }
        )
        try:
            os.remove(filepath)
        except Exception:
            pass
    else:
        await _send_to_client(
            {
                "type": "error",
                "message": f"STEP import failed ({details}). Temp file kept at {filepath}",
            }
        )


async def _handle_message(raw_message: str) -> None:
    global monitor_enabled, _known_component_designators
    try:
        t_json0 = time.perf_counter()
        message = json.loads(raw_message)
        json_ms = (time.perf_counter() - t_json0) * 1000.0
        msg_type = str(message.get("type", ""))
        prev_constraint = _constraint_mode()
        prev_ground = _ground_board()

        if isinstance(message.get("componentDesignators"), list):
            _known_component_designators = [
                str(d).strip() for d in message["componentDesignators"] if str(d).strip()
            ]

        if isinstance(message.get("options"), dict):
            _opts.update(message["options"])
            _log(f"Options updated: {_opts}")
            if msg_type == "set_options":
                constraints_changed = (
                    _constraint_mode() != prev_constraint or _ground_board() != prev_ground
                )
                c_res = await _call_main_await(
                    _reapply_placement_and_constraints, constraints_changed, timeout=30.0
                )
                await _send_to_client(
                    {
                        "type": "options_applied",
                        "options": dict(_opts),
                        "constraints": c_res or {},
                    }
                )
                return

        if msg_type == "apply_constraints":
            c_res = await _call_main_await(
                _apply_board_constraints, None, _constraint_mode(), _known_component_designators, timeout=60.0
            )
            await _send_to_client(
                {
                    "type": "constraints_applied",
                    **(c_res if isinstance(c_res, dict) else {"ok": False, "summary": "约束应用失败"}),
                }
            )
        elif msg_type == "get_logs":
            req_id = str(message.get("requestId", ""))
            max_lines = int(message.get("maxLines", 800) or 800)
            log_data = read_recent_logs(max_lines)
            diag: Dict[str, Any] = {}
            try:
                res = (
                    await _call_main_await(collect_diagnostics_snapshot, timeout=5.0)
                    if FUSION_AVAILABLE
                    else collect_diagnostics_snapshot()
                )
                if isinstance(res, dict):
                    diag = res
                else:
                    diag = {"error": "Main-thread diagnostics collection returned empty/timed out"}
            except Exception as exc:
                _record_error("get_logs_diag", exc)
                diag = {"error": str(exc)}
            info = diag.get("fusionHost", {}) if isinstance(diag.get("fusionHost"), dict) else {}
            await _send_to_client(
                {
                    "type": "fusion_logs",
                    "requestId": req_id,
                    **log_data,
                    "stats": {
                        "version": ADDIN_VERSION,
                        "host": _host,
                        "port": _port,
                        "boardCount": len(_board_contexts) or len(_board_occs),
                        "mappedCount": len(designator_map),
                        "monitorEnabled": monitor_enabled,
                        "constraintMode": _constraint_mode(),
                        "constraintSummary": _last_constraint_summary,
                        **info,
                    },
                    "diagnostics": diag,
                }
            )
        elif msg_type == "ping":
            info = await _call_main_await(_get_fusion_info, timeout=3.0) or _get_fusion_info()
            await _send_to_client(
                {
                    "type": "pong",
                    "version": ADDIN_VERSION,
                    "mappedCount": len(designator_map),
                    "boardCount": len(_board_contexts) or len(_board_occs),
                    "monitorEnabled": monitor_enabled,
                    "constraintMode": _constraint_mode(),
                    **info,
                }
            )
        elif msg_type == "file_upload_start":
            session_id = str(message["sessionId"])
            if _importing:
                _log(f"[UPLOAD REJECT] session={session_id} rejected because another import is active")
                await _send_to_client(
                    {"type": "error", "message": "Another STEP import is already running in Fusion 360"}
                )
                return
            _upload_sessions.clear()
            now_perf = time.perf_counter()
            total_sz = int(message.get("totalSize", 0))
            total_ck = int(message.get("totalChunks", 0))
            b_regions = message.get("boardRegions") if isinstance(message.get("boardRegions"), list) else []
            sel_b_cnt = len([r for r in b_regions if isinstance(r, dict) and r.get("selected", True)])
            _upload_sessions[session_id] = {
                "filename": message.get("filename", "pcbModel.step"),
                "totalSize": total_sz,
                "totalChunks": total_ck,
                "componentDesignators": list(_known_component_designators),
                "boardRegions": b_regions,
                "componentPoses": message.get("componentPoses") if isinstance(message.get("componentPoses"), list) else [],
                "chunks": {},
                "startedAtPerf": now_perf,
                "lastChunkPerf": now_perf,
                "totalBytesDecoded": 0,
                "sumFrameReadMs": 0.0,
                "sumUnmaskMs": 0.0,
                "sumJsonMs": 0.0,
                "sumB64Ms": 0.0,
                "sumAckMs": 0.0,
                "slowChunks": [],
            }
            _log(
                f"[UPLOAD START] session={session_id} | file={message.get('filename', 'pcbModel.step')} | "
                f"totalSize={total_sz} bytes ({total_sz / 1024.0:.1f} KB / {total_sz / 1048576.0:.2f} MB) | "
                f"totalChunks={total_ck} | designators={len(_known_component_designators)} | "
                f"boards={sel_b_cnt}/{len(b_regions)} | opts={json.dumps(_opts, ensure_ascii=False)}"
            )
            await _send_to_client({"type": "upload_started", "sessionId": session_id})
        elif msg_type == "file_upload_chunk":
            session_id = str(message["sessionId"])
            session = _upload_sessions.get(session_id)
            if not session:
                return
            idx = int(message["index"])
            now_perf = time.perf_counter()
            gap_ms = (now_perf - float(session.get("lastChunkPerf", now_perf))) * 1000.0
            session["lastChunkPerf"] = now_perf
            frame_stats = (
                dict(_active_client.last_frame_stats)
                if _active_client is not None and hasattr(_active_client, "last_frame_stats")
                else {"read_ms": 0.0, "unmask_ms": 0.0, "raw_bytes": 0.0}
            )
            # Decode immediately to raw bytes to cut peak RAM usage during large STEP uploads
            t_b64_0 = time.perf_counter()
            decoded_bytes = base64.b64decode(str(message["data"]))
            b64_ms = (time.perf_counter() - t_b64_0) * 1000.0
            session["chunks"][idx] = decoded_bytes
            session["totalBytesDecoded"] = int(session.get("totalBytesDecoded", 0)) + len(decoded_bytes)
            session["sumFrameReadMs"] = float(session.get("sumFrameReadMs", 0.0)) + frame_stats["read_ms"]
            session["sumUnmaskMs"] = float(session.get("sumUnmaskMs", 0.0)) + frame_stats["unmask_ms"]
            session["sumJsonMs"] = float(session.get("sumJsonMs", 0.0)) + json_ms
            session["sumB64Ms"] = float(session.get("sumB64Ms", 0.0)) + b64_ms
            received = len(session["chunks"])
            total = int(session["totalChunks"])
            t_ack0 = time.perf_counter()
            await _send_to_client(
                {
                    "type": "chunk_received",
                    "sessionId": session_id,
                    "index": idx,
                    "received": received,
                    "total": total,
                }
            )
            ack_ms = (time.perf_counter() - t_ack0) * 1000.0
            session["sumAckMs"] = float(session.get("sumAckMs", 0.0)) + ack_ms
            proc_ms = frame_stats["read_ms"] + frame_stats["unmask_ms"] + json_ms + b64_ms + ack_ms
            is_slow = proc_ms >= 150.0 or gap_ms >= 500.0
            if is_slow and len(session["slowChunks"]) < 20:
                session["slowChunks"].append({"index": idx + 1, "totalMs": proc_ms, "gapMs": gap_ms})
            if received == 1 or received == total or received % 5 == 0 or is_slow:
                elapsed_s = max(0.0001, time.perf_counter() - float(session.get("startedAtPerf", now_perf)))
                cum_kbps = (session["totalBytesDecoded"] / 1024.0) / elapsed_s
                slow_tag = " [SLOW]" if is_slow else ""
                _log(
                    f"[CHUNK {received}/{total}]{slow_tag} idx={idx} raw={len(decoded_bytes)}B "
                    f"gap={gap_ms:.1f}ms frameRead={frame_stats['read_ms']:.1f}ms "
                    f"unmask={frame_stats['unmask_ms']:.1f}ms json={json_ms:.1f}ms "
                    f"b64={b64_ms:.1f}ms ack={ack_ms:.1f}ms cumSpeed={cum_kbps:.1f}KB/s"
                )
            if received == total:
                await _process_upload(session_id)
        elif msg_type == "build_mapping":
            components = message.get("components", [])
            mapping = await _call_main_await(_do_build_mapping, components, timeout=30.0)
            await _send_to_client(
                {
                    "type": "mapping_result",
                    "mapping": mapping or [],
                    "total": len(components),
                }
            )
            _notify_palette_state_changed()
        elif msg_type == "enable_monitor":
            monitor_enabled = True
            _last_positions.clear()
            await _call_main_await(_snapshot_positions, timeout=10.0)
            _start_poll_timer()
            _log("Bidirectional monitor enabled (board rigid-carry active)")
            await _send_to_client({"type": "monitor_status", "enabled": True})
            _notify_palette_state_changed()
        elif msg_type == "disable_monitor":
            monitor_enabled = False
            _stop_poll_timer()
            _call_main_fire(_force_capture)
            _last_positions.clear()
            _log("Bidirectional monitor disabled")
            await _send_to_client({"type": "monitor_status", "enabled": False})
            _notify_palette_state_changed()
        elif msg_type == "set_interaction_mode":
            req_mode = str(message.get("mode", "component_move"))
            c_res = await _call_main_await(set_interaction_mode, req_mode, False, timeout=60.0)
            await _send_to_client(
                {
                    "type": "constraints_applied",
                    **(c_res if isinstance(c_res, dict) else {"ok": False, "summary": "切换移动模式失败"}),
                }
            )
        elif msg_type == "position_update":
            _call_main_fire(
                _do_position_update,
                str(message["designator"]),
                float(message["x"]),
                float(message["y"]),
                float(message.get("rotation", 0.0)),
            )
        elif msg_type == "cross_probe":
            _call_main_fire(_do_cross_probe, str(message["designator"]))
        elif msg_type == "delete_object":
            _call_main_fire(_do_delete_object, str(message["designator"]))
        else:
            _log(f"Ignored unknown message type: {msg_type}")
    except json.JSONDecodeError as exc:
        _record_error("ws_json_decode", exc)
    except Exception as exc:
        _record_error("ws_handle_message", exc)
        await _send_to_client({"type": "error", "message": traceback.format_exc()})


async def _handle_client(websocket: _WebSocketConnection) -> None:
    global _active_client, monitor_enabled
    prev = _active_client
    _active_client = websocket
    if prev is not None and prev is not websocket:
        try:
            await prev.close()
        except Exception:
            pass
    _log(f"Client connected: {websocket.remote_address}")
    info = await _call_main_await(_get_fusion_info, timeout=3.0) or _get_fusion_info()
    await _send_to_client(
        {
            "type": "connection_confirmed",
            "version": ADDIN_VERSION,
            "host": _host,
            "port": _port,
            "constraintMode": _constraint_mode(),
            "groundBoard": _ground_board(),
            "interactionMode": get_interaction_mode(),
            **info,
        }
    )
    _notify_palette_state_changed()
    try:
        async for raw_message in websocket:
            if isinstance(raw_message, str):
                await _handle_message(raw_message)
    except Exception as exc:
        _log(f"Client connection closed with error: {exc}")
    finally:
        if _active_client is websocket:
            monitor_enabled = False
            _stop_poll_timer()
            _active_client = None
            _call_main_fire(_force_capture)
        _notify_palette_state_changed()
        _log("Client disconnected")


# ==================== Server Thread Lifecycle ====================
def _start_ws_thread() -> None:
    global _ws_loop
    _ws_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_ws_loop)
    try:
        _ws_loop.run_until_complete(_ws_serve(_handle_client, _host, _port))
    except (KeyboardInterrupt, asyncio.CancelledError):
        _log("WebSocket server stopped")
    except BaseException:
        if not _ws_stopping:
            _log("WebSocket server error: " + traceback.format_exc())
    finally:
        try:
            pending = asyncio.all_tasks(_ws_loop)
            for t in pending:
                t.cancel()
            if pending:
                _ws_loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            _ws_loop.close()
        except Exception:
            pass
        _ws_loop = None


def _start_server() -> None:
    global _ws_thread, _ws_stopping
    _stop_server()
    _ws_stopping = False
    _ws_thread = threading.Thread(target=_start_ws_thread, daemon=True, name="jlceda-mcad-ws")
    _ws_thread.start()


def _stop_server() -> None:
    global _ws_thread, _ws_server, _active_client, monitor_enabled, _ws_stopping
    _ws_stopping = True
    monitor_enabled = False
    _stop_poll_timer()
    loop = _ws_loop
    if loop is not None and loop.is_running():
        def _shutdown() -> None:
            try:
                if _active_client is not None:
                    _active_client._closed = True
                    _active_client._writer.close()
            except Exception:
                pass
            try:
                if _ws_server is not None:
                    _ws_server.close()
            except Exception:
                pass
            for task in asyncio.all_tasks(loop):
                task.cancel()

        try:
            loop.call_soon_threadsafe(_shutdown)
        except Exception:
            pass
    if _ws_thread is not None:
        _ws_thread.join(timeout=3.0)
        _ws_thread = None
    _ws_server = None
    _active_client = None


# ==================== Embedded Official JLCEDA Logo Icon Resources (Self-Contained) ====================
_EMBEDDED_ICON_PNGS_B64: Dict[str, str] = {
    "16x16.png": "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAACyklEQVR4nFxTXUgUURT+7uzMrG6rbq21VtSGmIKGiuJDYT9Q0lO9BD0FJSRRhBIRFAY9JUgUPfXjS0Y9CLYvSURQUWppERHW2o/lX7obm665q7uzszv3dGd2V63DwDn33vOd+c6fDCHvRwNel6oeYTapUiLYASZuCabmQkvC4kgLESU40VBE1+/XFG+YYP6foRJXrvLc5XRuylFsFowo42ye0l8GnL7VEilEY/HJmZi2W3YqSvNqAVYz4HcjhEicYXuZoKIKJpEgmL4I7i62GJlB7KoszJzNSc5PSxJYpV2ATXk4CPR+BGbnOdq7DXyeFAmoq2DztUD2NQN/pjLMAFVWQBxVbCo031fkzqv3TxAWNIa6rWSVIKEDFzt17KuR0FAjg319CnmgA4mDVwCnByTZMDMf6zfrAz0FdPUCFV7CRIjwPWAGI7QfV/H6U0o4cvDSvUgV74S9qwn2q7UgJpkFhWzyUURKW9YRLt3jKHAQQnMch3eJ2MSQoxDc+cxyNnacgPzyOmhjtYAxqyZypjVobGA4c9sMwFBfLiEY5ojFCRfqBoA337J9QGr/eXBPlXUyWyxn+zu3ALQ1KgjOGvB6bJYziwSg3D2L/8XwbEPyUKdly9n+XvMl8UPk3nlOwVLno4G0PtoNFJambd8pSIEhpIcNYsgEhZRBmJ4hrF/D8Pgtz07c8i+nPwBj/cCzNmD8lYXNvlsMmLi41SIjHAVu9hgocjPUljCsjGGJvvDvWbxLnHEmiQg2iWFtAcPJAzYMDhtovZOCnsw4jvYB/h5g+NEy1hxxJmQ8EO5w5TmazPGkFfMeDBNyxSi7xx5AHnmC7IKR6oRWfQxaYTkii9oN9mX6d5lDUV7kO+xFqqKAc1F9wYhn+KdzZUs5mzppGGKZtF/RuLHHKqU/OFuRJ9laBaicEeXQihyzxvJGMk3EH44l6XKF1+3/CwAA//+bEh0yAAAABklEQVQDAHr5RjSPYn//AAAAAElFTkSuQmCC",
    "32x32.png": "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",
    "64x64.png": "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",
    "16x16-dark.png": "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAACs0lEQVR4nFxTWUgVYRT+zsw/c3MpKculTREzyFLReglboHqsl6CnwIIkilAiejLoKUGi6KnFl4x6EMyXJCJodSmJHsLSKDNT8ipu1y3vMjP/6Z+Ze6+3DjP8yznfd9ZfQEkwFC4wSZ4k4jICBQBStwx3lWrV1E7CF2aOMqjPZu3RxrVpIzQ5Hyk2dPkq3TS3CF3zYMxxY/fkf3Gwf2tbDiK2PWpJ7YAmNFmXocB6HPxxkPH6MxCJ+RFgYQI0PeR6TpLoQkfAEFsFORc0YpS5YFee9AKdCjwzL9HU5uDrqErAzIDeXg/RXgfM/Y5Hpkg0HXBQTqHFcNfq9EB1/whjKULYs409x9EYcKUlhsOVGo5UCtC3FxDvmxE9dh3IzAUrgmVLdnuuYzbQ2gmUFjBGJhk/gi4Zo+mMiXdfbEyriGTJIdhF+xBorUXgRhWYVMqSIdx4DAEU5jCuPpTISmdMhiRO7FfcTFhlMLLXkFcDZ+9ZiLe3wJsqFIy8GlFoIdyVkW5Wu0QX71koyiPsKgSmlNflMKOmqAeY/o5kXzQBmVsOe/NuLEdi3SLRotAS0HjawPiMg4Jc3TOmhSCMB5fwvzi5O2Edb/H2ItGam+0WhlTuLZcNJDu/GPTXmjZgfYm/bz8PLdjnt1iJ13zbYYxNM/LXEZ59kImJW3E59gkY7gZeNgK/ejxsQu9FQOribr3A7CJwp8NBXjahqpiQyuFJbOnfs9JrDEmaYtA1woYswrmjOnoHHDTctxGz4oY/u4D+DmDg6QrWJyeamvvTnGaIWnc8OWXex2cZaSYhe/gxxOBzJB4Ym5mIVJyClaMKaTu3aWohsp3gvAkIkafrOqQaDlIRyeTs+2+CU86uLmbZE44jDnqlHF+MlprSaVCKHcp4VTJ1ubJJKUdE/QOSjWv52YH+vwAAAP//vMMkwAAAAAZJREFUAwB4G0X+35HL1wAAAABJRU5ErkJggg==",
    "32x32-dark.png": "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",
    "64x64-dark.png": "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAQAElEQVR4nNRbCZQV1Zn+blW997qbXukFuhtsOmyCaCAIqAhG4m40Z9yIRgfBOOMx8SRxORlPZnLmzCTxHJ2cyXgSZxIVRxFhUOMyGlwgaiKGVVCWESQ0CNgNTS/09vq9V1V3/lv1qt6t7fVrGidnfs7jvrp166/778t9rWAEwDlX8BeGke6BFbrwyJGeaq7xSfGEdiVMc4bB+QSFKTGTm+VRz/BCEJsYEdAeejjMDFNYC13uHsyYa2M62z9uXHlHIc8PyQDiMDvW2f8kfbssEdNqVVWJxzQVqsJA38V9MMbsETbR1pj94rmfHeGuD85Dvu9cSvgQglfcy+gGDJNDN81BXTePk2DWN9aULxsRA0509d2eMfkjFaVFNUUxjd4t7yIw5GGi+81DhcDHsmPgdhjeyPtBvIIhvf2pE5oWu29MVfEziIBIBrSd6F1ZVBS7sawkHmPyZj0SCkredOcdgUZI3ofPI3mZJPc+ojXKh0++3zuQShm6+fzYmtLbCmZAW2f/xoqS+NxEXGU5TvtYz2TJekGmyfNA9rt9dWqS5wF8uesofGnd4APJ9Mb6mrIL/KgDHrSto3dVxajEnLhFfFaSLrUsOzDXNj17ACTbtUfrBsttziXedRI5fGASadxLPHdfaEs2xwpnXzy7T3g1hoa4prKS4vi81hN9y/My4HhX/7KiuHZDIqYoroSczWc9kauW8EmKObRmifEQ6VN7CZ8Xr8RL5sMr4eOSR5TxcY/HlNDThxy3osWUW1q7epb6t+1ITjnW2dddWzWq7P+zzZuB6OHF192b7KmvLq2ktdyjAce6+p8jb1+Ws02f5FlQ8ra2MZ/Ne9XbJm4IyUOWPPPZcOGS55ImsQh8o4ri5a0dvU87dGviP5Hk0HBBQoS6MAkOEef3HWX4cxvH0RMMx7s5EnGgvNhEXSXDxefQ95JTj/MoQPKh+Hwa5azXNCFz5eJDh7qrmpoquywGKHFMS8TUukJt3rHRXYeA599nONBqz1nruG0W9mjitxuAa+YB3zhfgaYMYfOGDm0V5S6xEhizvwVz4oKCJI8wyfs0wGUaLCbU8iJlOt3dYDNAUxeqipIYjs2/ttkm3jRNuNFBEJ29NrPUJVMca/4AbN5r4O8Wa6gcFW3zrG0PlK0rreeUPz0OVDdbjDDm3g6zekK0zWN4PkQjWnUVCwUDLCdIoW91eWnxYvL+OdYxRMb593YCy98WzLDZLsbmMcA4MqTRZRwn+4HWLtKQg6aFwzRtRJWjgEfv1lAU9yF0dp8ehPLHX0Ld8QLY4S2eJebkryFzwy/B6ybDH+d9lyH3Hc2xIaPrSCYzq+try262GNB6omdrdcWo2VG5vYy0g0qP+59UoBu2pEsSHLcuYpg/Pejt27qBp98ysPVT7jLhhgUKbv6qGmnz7th1GOq2VVC3rwE7ut3eA5lG5usPwVjwHfs61OaRN3qIlUJJe/uTmxtqy+cxO/z1766tKjlT5mgo0I1n3wXe+tB+UWkRx4M3MYyv9Tkon2gEE17daFqbID+LyY2MNIbha7NUNI1hHkn5yLHH4/sQe+U+KHt+l9WGi5FZ/ATM0U1eIcnCgi/6+PB29w5+3FBTOsvSgM9P9LTUVZVOyGfzqYyweeDNbbmQdM+1DHOmDB3nqS7Bd3+VsSIEN+3tcNPGM2sS8L3r4pZ5DOXt1e2rEXvhHnIsZF/xUUjfthLG9KuHtHmZeGe+u6f/YGNdRbObB+SL80JlfvGKLXkHybgaYO6UwuI8Vc/426tUD/E8y9yt+0w8+EQKvUkM6e2NWd/E4IN7YMy8kfxFP+JPL4ZyeKtHYWRvz93wIuGV6HTu5jQA4bb06iaGFzbYN8V1VRlw33VAU20wHg8V5ykykoPk2EJRYeV6Hf2DNMEZpo5n+PldRQXHee3Fe6Bt+Heyw1oM/mAzzMpxBUneGbtIA8bJGuCXvM0a4rpphzyH+Grq//z45izxyCKNyvD8cV7cpjc2jGaUF2h4+M44EjE7lO05ZOLjAzoKjfOZv/oFzKbzgL52JH5zNVhmUJI8j5a8lDEK8DDAk/RkN795H8dgBq4D+/EtQE25z+bh2CDzEM3g44K8Cfo3YayCa85Xs+/jeH2TAbmqYyH4XPVlKlLLfgte0QB2bA/iK25xzVHbsgKJ5deB9RzL+ZQsPkjbdRngt3lZm0V669jsxHqK86VD27xXk5jXqYN5NjX/LM0NkbtadC+TfA45gK+0jpjwMtlDAuru/4ay/Xkrm4y/+B26fpX8w5aA5CET7DCASZM5W7PH7v6sRtAmpzY6746QvLS3VJpC5noDA4NeyQPeer6+2n6vYMJg2pWCR1LMo1HZ+eRJxNfcCeXIVujz7bwg9vuHoRwkZ5VJ2jgbZwUk7wctJyn41M4mUuQ7Tlormo6MeCYkP0CbfWOLgc/aQURy1FYIaSqYdgbDxk9MPLFWt8KeeGbJJRqi6vmimOJKJpWWPabX5v371Path7rpKetjnHmlxTTl8x3QNj5pr62bBrOiMVTy3M8AV4t9cVRMVJeb1hOCCR8dYLhpAXnwT0EEGujqc3J/W4JvbDVRQbl+Z0+Oaa9s0HHlHNViUFic37Fft94t5r9Ur3rMz7X5kDivU/zXmuZBObQJ6idrSfyUSGT6oe153Xqvfubl0vty4KBzwPUBUfX8mErmVncHWjnaT1Jm97YgnrvIzexzggmdPbn5uMpxw0KNymEEJC+IT2U4nlybtubFnSvnagFv7/chbogkux/87nvIXPoj+yYRb60b7LG1ddoVAeIBeBygqwEAwuMu/ftyM0hNGQZStqR/ssog1bYlPqVRwe2XaWisVrB2q042n5UmrVs4g2HJ5XFUlwkGMew+aFjm5Ei+rdPE7zbp2H/UsNaPp7C6aHYsYPOh1amzT0VD5op/hDH5EiRW3gp28mhWrDEYzQuyGhP0IbIGaDJrcpLPeXnRzLj+Qo4V67NJTCd3Q9O1FMLOarIj6Tcv0vDanzLoJLOIkeTvvT5hoRIWsuxfknYazLmr7u5IzxZTdfiTZcX0HCKjiDfD87LJnHghkvdvR+KZW6B+ug7G1EuJsjjAERJFXBfjZ4BX8nKcv3quQi0zYeNOVccQpl1iysrxVVvSCuE7dNxwiXc0jSPnmGZMUHD/TUUUDZS8Nj9khldchdRdb4C1bIRZPy23J9mnMAl/mAbkOBaM88suV3BGrYmn3mIUrmwJvrQhQ0lRzGp9vbnNQGevTdyUccyNJk11KprHUsus1VsIjSpmWEomcs35MesdQ9o8hsjtsyOfMM8rFSZJHkEVsFhxlGqB2spRE4bs3jK7H/DgcgPt3Tnv7xlp3UN3JEiyDEB0Dw/upu1NsGO7oB76gLpCu8D0ZKjk841mURXMhpnQmy8CL2uQfIhX8s76k70DVi1ga4AJFNq3H0194wduVPHA46ZHnZ1x0UzVJR6I7uG56klJi/bBo9B2rkGoXRUIlif68zrENj6G9IX3UZj8hvV2V+A+X+KA5jw9nL79pAaGlT+M4/XNBlpaDSTTjMwAuOgczUqEoiQf1rePvfYDqEc243QBywwg8c4/g1HPIDN7aXgUgd8HSBoQKvnsYtlGS4qAGxdQ4iI8XjB4oZC+vbrrxdNKvAzxLb+GPnERFUtNAR/CpUxAcf4fKrf3cEFWZ09u7yCXOB2BT4zqgXfwhYGRgUb45ZKdyQRkwdWAKJt3HhGfw3T4ccZY2ZYAT/6Qx+Y96LMvZ+2fhG9+ymXAzMXeuRRleO37wtd3tAB73whMK+174alBvBmBxACXMeE2L+YfWpXBug8NnP0lBT9bFre6wQWf1YXgs3g00BlO0ARqdIw/Nzg/aVH4+j/+W+g0S3Z6HLsYnR6ny6TcakTafJoaIu/sMKy5nQdMLH0khZ0t3BOX89o8IuL86YL9v4+44TNLBHuCLgPy2fzHLaaVxztw4iTH9x9L46k3dehmuM0jxOZZbk/gIwh5Hug8aH9CgckvhJPBhmqA3+ZdCdG46RNb+sLzizXOyc6z63R8n9rd/SkeHefh1yi4PuS0QKT0kZOqpJl+DchVgwjaqPPQlr22+OefpeJtSnlFj3DOmQq2UOPjfz4z8SG1ti+coaCQ83lvTh8B4iTo7Ou9c+KobM23MSyIzBwRZIDDBH8ufoxK38+O2Zu9ghobrR3cOvMTJztzpmrYSsz5ymQlNM6H4ZNz++ERI9rJ5wTn6UAVph7xEPe097ikmUEG+IzV4di+w7b0RckqKrfrF6oWA15638Bj30vguvkq5FpBJl7WgPCqbhigUtH09Ye9c9QSx3O35XkoZ/Py/mTwRQH4JAVMo3r/vOkKFl+s0QkPx8KzVVxAvb8MuYUfLU+jbxCRcV7WgPB6foRAPcB8kE/yDuQYIHtna8/2wzV0EPLTpXHceokKx9v//bfimNigWHX+P61IWy0xj8QdfPDjC09GThnEsVgeYFIGmp0oQAPg7duHxfm4xvHTOzRqmDJ8SEffy6lBWojNy/iGrQGiHfX5R97PkW35H/EJA45GSGsCPUHwoTM8gaWGen2CCfc8msHqd3WcHOC4+1qN+ocIePuoTs6wgHJ7vPbDYT0ie/uchiLYFbYWeySf22y+en5ivYJ/uC1m5QVrqTRe+kgaOw7wPDYv4T1NaUA+kHnsvt3nCBXanKKorMex0UD6KGV4LKSqO38awxP3xjGdnKXIEB/4dRq/elW3Wt5Bm/eb1xcMUrTx5iU0ip/ZE+0abdKk4/GM6N4qSn7JR8X5MVXAv94dw3+9o+MZOjN4eYOB9VQ4nTtVwbxpKuZOpWO84pzk/clIAPo77MRHhuN7MWxwzA851yS+iMMcOo9KC9rtkyHGWnTDmB1XNBR6Pu+P84zGmxdplBwx/Ow5A4fbORVQpvVRGKw22aXnqrhstuLiNceeDaVtZ3DjBz+wPyMEY8wM1+blTpfoXzKOg2KN7QNMttmwf/KFkf4Ob1KDit/cG8ND347j0tkqSd4+Ofq4hePnz+s41J5rkRvVU/BFglEzNWfzORVA9lxik7iyNGDQMP6gGYwOvWIVw6nno7y9+GuS2ZM5fTTohort+zne+8i0+i7ja5jLxcxXlkDbvw4sdRKnG/SG2dQh/irCepyGYfQYivmuzQ7YP5VVi7CtsrykyXral6sEUpfAfUdzwhfwAIIcsOO7UfzyXVYz83SBUTcdA9f+B8xYCdwNSAlAfzL5WbrP/HJzc1W364rIEf5nWUnREk1VENa3l+NooXE++LdCCDJVTHMd2vYV0I5ssnwC0wcxXDCLKulEaCbSk6+ym6EhkhdCIl9Hx/D64421ZX8D+NKxzzt6T1SVFVdHSt6BgOSDcR6IlnwhGhWFL6ygCaCJfC/HQDLdRsTXO3O+3wipd/UNpPvkOD+83N4b55k/74Qcj7Pc575QC6dU5r7kDJB/vmNvODrOQ8LnEJ9K6f2M8bvl/XgYUF9d8kLGMFanFCpboAAAAUlJREFU0wY/tdw+vP6Gl8uOM85uLYgvrIcXWtVFxHnZ5h0NNah3p5vmsw015S/5thOEto6+jUWJ2LxETEX+en5omw/zIXJc9jwnm1Poe3PER+Hz27zAp+smNXYz7zfWli/w0xr6Z6djq0vPS6YzK/oHqR+ct54PSh7MazYBS/bF5ci+fT7Jy2/34XNUyyF+MK2nMunMM2HERzJAQP3o0r82TPOO7t5kJ5nF8Gxe0qvTYfPw2Lwfb7jNC28/kEy10xHu0oa68iVRdDIUACJE0tJFMU0doypKXCG2qYoKRcltJjxcICKCOBKXJ0/B22evRW4v0lvBDLLzlGnw4zT9Jnn7OzEEFMQAAeJvbFicTYppylX01AyTm83Wj3GyfzwdNIr/K1B6yLOnRW7PGdtlwHjd6OP7RZJTyNMFMyAMRDkpKir8BWGke/hfAAAA//8SZ57kAAAABklEQVQDAG/QrEgiG4NMAAAAAElFTkSuQmCC",
}


def _ensure_icon_resource_folder() -> str:
    """Return a cache-busted resource folder containing the official JLCEDA Logo PNG icons."""
    global _icon_resource_folder
    candidates: List[str] = []
    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(base_dir, "resources", ICON_FOLDER_NAME))
        # Clean up legacy toolbar icon folders if present so Fusion never loads stale assets
        for legacy_name in ("toolbar_icon", "jlceda_logo_v064", "jlceda_fusion_logo_v0611", "jlceda_fusion_logo_v0612"):
            legacy_dir = os.path.join(base_dir, "resources", legacy_name)
            if os.path.isdir(legacy_dir):
                try:
                    for fn in os.listdir(legacy_dir):
                        try:
                            os.remove(os.path.join(legacy_dir, fn))
                        except Exception:
                            pass
                    os.rmdir(legacy_dir)
                except Exception:
                    pass
    except Exception:
        pass
    candidates.append(os.path.join(_TEMP_DIR, f"jlceda_fusion360_{ICON_FOLDER_NAME}"))

    decoded = {fname: base64.b64decode(b64_str) for fname, b64_str in _EMBEDDED_ICON_PNGS_B64.items()}
    for folder in candidates:
        try:
            os.makedirs(folder, exist_ok=True)
            for fname, expected_bytes in decoded.items():
                target = os.path.join(folder, fname)
                need_write = True
                if os.path.isfile(target) and os.path.getsize(target) == len(expected_bytes):
                    try:
                        with open(target, "rb") as rf:
                            if rf.read() == expected_bytes:
                                need_write = False
                    except Exception:
                        need_write = True
                if need_write:
                    with open(target, "wb") as fh:
                        fh.write(expected_bytes)
            _icon_resource_folder = folder
            return folder
        except Exception:
            continue
    return ""


# ==================== Fusion 360 Floating Control Palette & Toolbar UI ====================
def get_palette_state() -> Dict[str, Any]:
    """Build real-time JSON state snapshot for the Fusion 360 control palette."""
    info = _get_fusion_info()
    return {
        "version": ADDIN_VERSION,
        "connected": _active_client is not None,
        "wsEndpoint": f"ws://{_host}:{_port}",
        "host": _host,
        "port": _port,
        "monitorEnabled": bool(monitor_enabled),
        "mappedCount": len(designator_map),
        "boardCount": len(_board_contexts) or len(_board_occs),
        "constraintMode": _constraint_mode(),
        "groundBoard": _ground_board(),
        "interactionMode": get_interaction_mode(),
        "constraintSummary": _last_constraint_summary or _constraint_mode(),
        "activeDocument": info.get("activeDocument", ""),
        "designType": info.get("designType", ""),
        "fusionVersion": info.get("fusionVersion", ""),
        "toolbarTargets": list(_registered_toolbar_targets),
        "logFile": _LOG_FILE,
    }


def build_fusion_palette_html() -> str:
    """Return clean light-gray HTML UI with restrained orange accents using the 6-color Fusion palette."""
    ver = ADDIN_VERSION
    return f"""<!doctype html>
<html lang="zh-Hans">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>嘉立创EDA机电协同 v{ver}</title>
<style>
  :root {{
    --bg-base: #F5F5F5;
    --bg-border: #D9D9D9;
    --text-gray: #808080;
    --accent-orange: #FF6B00;
    --accent-peach: #FFC9A3;
    --accent-amber: #FF9448;
    --radius: 8px;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    background: var(--bg-base);
    color: var(--text-gray);
    font: 500 12px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    user-select: none;
  }}
  .wrap {{
    padding: 12px 12px 26px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .card {{
    background: var(--bg-base);
    border: 1px solid var(--bg-border);
    border-radius: var(--radius);
    padding: 11px 12px;
  }}
  .head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding-bottom: 9px;
    margin-bottom: 9px;
    border-bottom: 1px solid var(--bg-border);
  }}
  .title-group {{
    display: flex;
    align-items: center;
    gap: 7px;
    min-width: 0;
  }}
  .brand-logo {{
    width: 22px;
    height: 22px;
    flex: 0 0 22px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
  }}
  .title {{
    font-size: 13px;
    font-weight: 700;
    color: var(--text-gray);
    white-space: nowrap;
  }}
  .ver-badge {{
    font-size: 10px;
    font-weight: 700;
    padding: 1px 6px;
    border-radius: 4px;
    background: var(--bg-border);
    color: var(--text-gray);
    flex-shrink: 0;
  }}
  .status-pill {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    background: var(--bg-base);
    border: 1px solid var(--bg-border);
    color: var(--text-gray);
    flex-shrink: 0;
  }}
  .status-pill.online {{
    border-color: var(--accent-peach);
    color: var(--accent-orange);
  }}
  .dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--bg-border);
  }}
  .status-pill.online .dot {{
    background: var(--accent-orange);
  }}
  .meta {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 5px 10px;
    font-size: 11px;
    color: var(--text-gray);
  }}
  .meta-item {{
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .meta-item.full {{
    grid-column: 1 / -1;
    padding-top: 4px;
    border-top: 1px solid var(--bg-border);
  }}
  .meta b {{
    color: var(--text-gray);
    font-weight: 700;
  }}
  .meta b.online-val {{
    color: var(--accent-orange);
  }}
  .section-title {{
    font-size: 12px;
    font-weight: 700;
    color: var(--text-gray);
    margin: 0 0 8px 0;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}
  .section-hint {{
    font-size: 10px;
    font-weight: 600;
    color: var(--text-gray);
    padding: 1px 6px;
    border-radius: 4px;
    border: 1px solid var(--bg-border);
  }}
  .mode-stack {{
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .mode-btn {{
    width: 100%;
    text-align: left;
    padding: 10px 11px;
    border-radius: 7px;
    border: 1px solid var(--bg-border);
    background: var(--bg-base);
    color: var(--text-gray);
    cursor: pointer;
    transition: border-color 0.12s ease, box-shadow 0.12s ease;
  }}
  .mode-btn:hover {{
    border-color: var(--accent-amber);
    box-shadow: 0 0 0 1px var(--accent-peach);
  }}
  .mode-btn.active {{
    border: 1px solid var(--accent-amber);
    border-left: 3px solid var(--accent-orange);
    box-shadow: 0 0 0 1px var(--accent-peach);
  }}
  .mode-top {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 4px;
  }}
  .mode-name {{
    font-size: 12px;
    font-weight: 700;
    color: var(--text-gray);
  }}
  .mode-btn.active .mode-name {{
    color: var(--accent-orange);
  }}
  .mode-tag {{
    font-size: 10px;
    font-weight: 600;
    padding: 1px 7px;
    border-radius: 999px;
    background: var(--bg-base);
    border: 1px solid var(--bg-border);
    color: var(--text-gray);
    flex-shrink: 0;
  }}
  .mode-btn.active .mode-tag {{
    background: var(--accent-orange);
    border-color: var(--accent-orange);
    color: var(--bg-base);
  }}
  .mode-desc {{
    font-size: 11px;
    color: var(--text-gray);
    line-height: 1.45;
  }}
  .summary-box {{
    margin-top: 8px;
    padding: 6px 9px;
    border-radius: 6px;
    background: var(--bg-base);
    border: 1px solid var(--bg-border);
    border-left: 2px solid var(--accent-amber);
    font-size: 11px;
    color: var(--text-gray);
    word-break: break-word;
  }}
  .row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
  }}
  input[type="number"] {{
    width: 82px;
    padding: 4px 7px;
    border-radius: 5px;
    border: 1px solid var(--bg-border);
    background: var(--bg-base);
    color: var(--text-gray);
    font-size: 12px;
    font-weight: 700;
    outline: none;
  }}
  input[type="number"]:focus {{
    border-color: var(--accent-amber);
    box-shadow: 0 0 0 2px var(--accent-peach);
  }}
  .btn {{
    padding: 5px 11px;
    border-radius: 5px;
    border: 1px solid var(--bg-border);
    background: var(--bg-base);
    color: var(--text-gray);
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
    transition: border-color 0.12s ease, background-color 0.12s ease, color 0.12s ease;
  }}
  .btn:hover {{
    border-color: var(--accent-amber);
    color: var(--accent-orange);
  }}
  .btn.primary {{
    background: var(--accent-orange);
    border-color: var(--accent-orange);
    color: var(--bg-base);
    font-weight: 700;
  }}
  .btn.primary:hover {{
    background: var(--accent-amber);
    border-color: var(--accent-amber);
    color: var(--bg-base);
  }}
  .feedback {{
    font-size: 11px;
    font-weight: 600;
    color: var(--accent-orange);
    min-height: 16px;
  }}
  .tip-bar {{
    margin-top: 8px;
    padding-top: 7px;
    border-top: 1px solid var(--bg-border);
    font-size: 10.5px;
    color: var(--text-gray);
  }}
  .creator-watermark {{
    position: fixed;
    right: 12px;
    bottom: 5px;
    font-size: 10px;
    font-weight: 600;
    letter-spacing: 0.5px;
    color: rgba(128, 128, 128, 0.45);
    pointer-events: none;
    user-select: none;
    z-index: 9999;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="head">
      <div class="title-group">
        <span class="brand-logo" aria-hidden="true">
          <svg width="24" height="24" viewBox="0 0 1024 1024" fill="none">
            <rect x="24" y="24" width="976" height="976" rx="220" fill="#F8FAFD" stroke="#CBD5E1" stroke-width="24"/>
            <path d="M590 198 A326 326 0 0 1 838 424" stroke="#FF6B00" stroke-width="44" stroke-linecap="round"/>
            <polyline points="764,376 842,434 868,342" stroke="#FF6B00" stroke-width="44" stroke-linecap="round" stroke-linejoin="round"/>
            <path d="M434 826 A326 326 0 0 1 186 600" stroke="#3B6FF5" stroke-width="44" stroke-linecap="round"/>
            <polyline points="260,648 182,590 156,682" stroke="#3B6FF5" stroke-width="44" stroke-linecap="round" stroke-linejoin="round"/>
            <g transform="translate(96,126) scale(1.02)">
              <path d="M118 330 A104 104 0 0 1 114 146 A124 124 0 0 1 344 136 A96 96 0 0 1 384 322 L318 322" stroke="#3B6FF5" stroke-width="52" stroke-linecap="round" stroke-linejoin="round"/>
              <line x1="176" y1="316" x2="292" y2="248" stroke="#3B6FF5" stroke-width="52"/>
              <circle cx="176" cy="316" r="76" fill="#3B6FF5"/>
              <circle cx="176" cy="316" r="32" fill="#FFFFFF"/>
            </g>
            <g transform="translate(496,484)">
              <rect x="0" y="0" width="396" height="396" rx="90" fill="#FF6B00"/>
              <path d="M106 84 L188 84 L188 312 L106 312 Z" fill="#FFFFFF"/>
              <path d="M106 84 L300 84 L278 156 L106 156 Z" fill="#FFFFFF"/>
              <path d="M188 184 L274 184 L256 246 L188 246 Z" fill="#FFF2E6"/>
            </g>
          </svg>
        </span>
        <span class="title">嘉立创EDA机电协同</span>
        <span class="ver-badge" id="verTag">v{ver}</span>
      </div>
      <span class="status-pill" id="connPill"><span class="dot"></span><span id="connText">等待连接</span></span>
    </div>
    <div class="meta">
      <div class="meta-item">监听地址：<b id="metaEp">ws://127.0.0.1:8767</b></div>
      <div class="meta-item">双向同步：<b id="metaBidi">待机</b></div>
      <div class="meta-item">元件映射：<b id="metaMapped">0 个 / 0 板</b></div>
      <div class="meta-item">建模模式：<b id="metaDesignType">-</b></div>
      <div class="meta-item full">活动文档：<b id="metaDoc">-</b></div>
    </div>
  </div>

  <div class="card">
    <div class="section-title">
      <span>PCB 协同操作模式</span>
      <span class="section-hint">极速切换</span>
    </div>
    <div class="mode-stack">
      <button class="mode-btn" id="btnBoardMove" onclick="switchMode('board_move')">
        <div class="mode-top">
          <span class="mode-name">PCB 整体移动</span>
          <span class="mode-tag" id="tagBoardMove">点击切换</span>
        </div>
        <div class="mode-desc">Board 模型可自由拖动、旋转并添加外壳联接/对齐约束；除 Board 外所有元器件、丝印、过孔全部刚性固定在 Board 上，相对位置恒定不变。</div>
      </button>

      <button class="mode-btn" id="btnCompMove" onclick="switchMode('component_move')">
        <div class="mode-top">
          <span class="mode-name">器件位置编辑</span>
          <span class="mode-tag" id="tagCompMove">点击切换</span>
        </div>
        <div class="mode-desc">锁定 Board 基板不动，极速释放元器件自由拖拽编辑位置（自动贴合 PCB 板面防止飘离），并与嘉立创EDA 实时双向同步。</div>
      </button>
    </div>
    <div class="summary-box" id="constraintSummary">等待导入 PCB 或切换模式...</div>
  </div>

  <div class="card">
    <div class="row" style="margin-bottom:8px;">
      <div style="display:flex;align-items:center;gap:6px;">
        <span style="color:var(--text-gray);font-size:11px;font-weight:600;">WebSocket 端口</span>
        <input type="number" id="portInput" min="1024" max="65535" value="8767" />
        <button class="btn" onclick="applyPort()">应用端口</button>
      </div>
      <button class="btn" onclick="sendAction('refresh', {{}})">刷新状态</button>
    </div>
    <div class="row">
      <button class="btn primary" onclick="sendAction('export_logs', {{}})">导出 Fusion 诊断日志 (.log)</button>
      <span class="feedback" id="feedbackText"></span>
    </div>
    <div class="tip-bar">可随时点击顶部工具栏「嘉立创EDA机电协同」图标打开或隐藏本面板</div>
  </div>
</div>
<div class="creator-watermark" aria-hidden="true">Created by JAHSEHKYLE</div>

<script>
  function renderState(s) {{
    if (!s || typeof s !== 'object') return;
    if (s.version) document.getElementById('verTag').textContent = 'v' + s.version;
    var pill = document.getElementById('connPill');
    pill.className = 'status-pill' + (s.connected ? ' online' : '');
    document.getElementById('connText').textContent = s.connected ? '已连接 · 嘉立创EDA' : '等待嘉立创EDA连接';
    document.getElementById('metaEp').textContent = s.wsEndpoint || 'ws://127.0.0.1:8767';
    var bidiEl = document.getElementById('metaBidi');
    bidiEl.textContent = s.monitorEnabled ? '同步中' : '待机';
    bidiEl.className = s.monitorEnabled ? 'online-val' : '';
    document.getElementById('metaMapped').textContent = (s.mappedCount || 0) + ' 个 / ' + (s.boardCount || 0) + ' 板';
    document.getElementById('metaDesignType').textContent = s.designType || '-';
    document.getElementById('metaDoc').textContent = s.activeDocument || '-';
    if (s.port) document.getElementById('portInput').value = s.port;
    document.getElementById('constraintSummary').textContent = s.constraintSummary || s.constraintMode || '-';

    var m = s.interactionMode || 'board_move';
    var map = [
      ['board_move', 'btnBoardMove', 'tagBoardMove'],
      ['component_move', 'btnCompMove', 'tagCompMove']
    ];
    for (var i = 0; i < map.length; i++) {{
      var active = (m === map[i][0]);
      document.getElementById(map[i][1]).className = 'mode-btn' + (active ? ' active' : '');
      document.getElementById(map[i][2]).textContent = active ? '当前模式' : '点击切换';
    }}
  }}

  function setFeedback(text) {{
    document.getElementById('feedbackText').textContent = text || '';
  }}

  function sendAction(action, payload) {{
    try {{
      if (window.adsk && typeof window.adsk.fusionSendData === 'function') {{
        window.adsk.fusionSendData(action, JSON.stringify(payload || {{}})).then(function(resp) {{
          if (resp) {{
            try {{
              var parsed = JSON.parse(resp);
              if (parsed.state) renderState(parsed.state);
              if (parsed.message) setFeedback(parsed.message);
            }} catch (e) {{}}
          }}
        }});
      }}
    }} catch (e) {{
      setFeedback('通信异常: ' + e);
    }}
  }}

  function switchMode(mode) {{
    setFeedback('正在切换模式...');
    sendAction('set_mode', {{ mode: mode }});
  }}

  function applyPort() {{
    var p = parseInt(document.getElementById('portInput').value, 10);
    if (!p || p < 1024 || p > 65535) {{
      setFeedback('端口范围 1024-65535');
      return;
    }}
    setFeedback('正在应用端口 ' + p + '...');
    sendAction('set_port', {{ port: p }});
  }}

  window.fusionJavaScriptHandler = {{
    handle: function(action, data) {{
      try {{
        if (action === 'state') {{
          renderState(JSON.parse(data));
        }} else if (action === 'feedback') {{
          setFeedback(String(data || ''));
        }}
      }} catch (e) {{}}
      return 'OK';
    }}
  }};

  window.addEventListener('DOMContentLoaded', function() {{
    sendAction('ready', {{}});
  }});
</script>
</body>
</html>
"""


def _ensure_palette_html_file() -> str:
    global _palette_html_path
    path = os.path.join(_TEMP_DIR, f"jlceda_fusion360_palette_v{ADDIN_VERSION}.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(build_fusion_palette_html())
    _palette_html_path = path
    return path


def _push_palette_state_main() -> None:
    if not FUSION_AVAILABLE or not _palette_ready:
        return
    try:
        app = _get_app()
        if not app:
            return
        pal = app.userInterface.palettes.itemById(PALETTE_ID)
        if pal and pal.isVisible:
            pal.sendInfoToHTML("state", json.dumps(get_palette_state(), ensure_ascii=False))
    except Exception:
        pass


def _notify_palette_state_changed() -> None:
    if not FUSION_AVAILABLE or not _palette_ready:
        return
    _call_main_fire(_push_palette_state_main)


if FUSION_AVAILABLE:
    class _PaletteHTMLHandler(adsk.core.HTMLEventHandler):
        def notify(self, args: Any) -> None:
            global _palette_ready, _port
            try:
                html_args = adsk.core.HTMLEventArgs.cast(args)
                action = str(html_args.action or "")
                raw_data = str(html_args.data or "{}")
                try:
                    payload = json.loads(raw_data) if raw_data else {}
                except Exception:
                    payload = {}

                msg = ""
                if action == "ready":
                    _palette_ready = True
                elif action == "set_mode":
                    mode_name = str(payload.get("mode", "component_move"))
                    res = set_interaction_mode(mode_name, notify_client=True)
                    msg = "已切换模式" if res.get("ok") else str(res.get("summary", "切换失败"))
                elif action == "set_port":
                    new_port = int(payload.get("port", _port))
                    if 1024 <= new_port <= 65535 and new_port != _port:
                        _port = new_port
                        _save_server_config(_host, _port)
                        _start_server()
                        _log(f"WebSocket port updated via palette to {_port}, server restarted")
                        msg = f"端口已切换为 {_port}"
                    else:
                        msg = f"当前端口 {_port}"
                elif action == "export_logs":
                    app = _get_app()
                    if app:
                        dlg = app.userInterface.createFileDialog()
                        dlg.isMultiSelectEnabled = False
                        dlg.title = "导出 Fusion 360 机电协同诊断日志"
                        dlg.filter = "Log Files (*.log);;Text Files (*.txt)"
                        dlg.initialFilename = f"jlceda-fusion360-addin-{time.strftime('%Y%m%d-%H%M%S')}.log"
                        if dlg.showSave() == adsk.core.DialogResults.DialogOK and dlg.filename:
                            ok, out = export_logs_to_path(dlg.filename)
                            msg = "日志已导出" if ok else f"导出失败: {out}"
                elif action == "refresh":
                    msg = "状态已刷新"

                html_args.returnData = json.dumps(
                    {"ok": True, "message": msg, "state": get_palette_state()},
                    ensure_ascii=False,
                )
            except Exception as exc:
                _record_error("palette_html_event", exc)

    class _PaletteCloseHandler(adsk.core.UserInterfaceGeneralEventHandler):
        def notify(self, args: Any) -> None:
            try:
                app = _get_app()
                if app:
                    pal = app.userInterface.palettes.itemById(PALETTE_ID)
                    if pal:
                        pal.isVisible = False
            except Exception:
                pass

    class _StatusCommandExecuteHandler(adsk.core.CommandEventHandler):
        """Fallback native Fusion command dialog execute handler (used only if HTML Palette fails)."""
        def notify(self, args: Any) -> None:
            global _port
            try:
                inputs = args.command.commandInputs
                port_input = adsk.core.IntegerSpinnerCommandInput.cast(inputs.itemById("wsPort"))
                if port_input and port_input.value != _port:
                    _port = int(port_input.value)
                    _save_server_config(_host, _port)
                    _start_server()
                    _log(f"WebSocket port updated to {_port}, server restarted")

                mode_dd = adsk.core.DropDownCommandInput.cast(inputs.itemById("interactionMode"))
                if mode_dd and mode_dd.selectedItem:
                    idx_map = {0: "board_move", 1: "component_move", 2: "free"}
                    selected_mode = idx_map.get(mode_dd.selectedItem.index, "component_move")
                    set_interaction_mode(selected_mode, notify_client=True)

                export_cb = adsk.core.BoolValueCommandInput.cast(inputs.itemById("exportLogNow"))
                if export_cb and export_cb.value:
                    app = _get_app()
                    if app:
                        dlg = app.userInterface.createFileDialog()
                        dlg.isMultiSelectEnabled = False
                        dlg.title = "导出 Fusion 360 机电协同诊断日志"
                        dlg.filter = "Log Files (*.log);;Text Files (*.txt)"
                        dlg.initialFilename = f"jlceda-fusion360-addin-{time.strftime('%Y%m%d-%H%M%S')}.log"
                        if dlg.showSave() == adsk.core.DialogResults.DialogOK and dlg.filename:
                            ok, msg = export_logs_to_path(dlg.filename)
                            if ok:
                                _log(f"Exported Fusion diagnostic log to {msg}")
                            else:
                                _log(f"Failed to export Fusion log: {msg}")
            except Exception:
                _log("Status command execute error: " + traceback.format_exc()[:200])

    class _PaletteToggleExecuteHandler(adsk.core.CommandEventHandler):
        """Official zero-input execute handler that toggles/shows the Fusion 360 HTML Palette."""
        def notify(self, args: Any) -> None:
            try:
                _open_fusion_palette(toggle=True)
            except Exception as exc:
                _record_error("palette_toggle_execute", exc)

    class _StatusCommandCreatedHandler(adsk.core.CommandCreatedEventHandler):
        def notify(self, args: Any) -> None:
            # Official Autodesk pattern: bind zero-input execute handler so clicking the toolbar
            # button immediately toggles the non-blocking dark HTML Palette (no blank dialog).
            try:
                cmd = args.command
                on_exec = _PaletteToggleExecuteHandler()
                cmd.execute.add(on_exec)
                _handlers.append(on_exec)
                return
            except Exception:
                pass
            # Fallback: native Fusion modal dialog with exact version, connection status & mode switch
            try:
                cmd = args.command
                on_exec = _StatusCommandExecuteHandler()
                cmd.execute.add(on_exec)
                _handlers.append(on_exec)

                inputs = cmd.commandInputs
                client_state = "已连接 (嘉立创EDA)" if _active_client is not None else "等待嘉立创 EDA 连接"
                bidi_state = "运行中" if monitor_enabled else "未启用"
                summary = (
                    f"<b>版本</b>: v{ADDIN_VERSION}<br>"
                    f"<b>监听地址</b>: ws://{_host}:{_port}<br>"
                    f"<b>连接状态</b>: {client_state}<br>"
                    f"<b>双向交互</b>: {bidi_state}（已映射 {len(designator_map)} 个元件，{len(_board_contexts)} 块板）<br>"
                    f"<b>移动/约束</b>: {_last_constraint_summary or _constraint_mode()}<br>"
                    f"<b>日志文件</b>: {_LOG_FILE}<br>"
                    f"<div style=\"text-align:right;color:rgba(128,128,128,0.55);font-size:10px;margin-top:6px;\">Created by JAHSEHKYLE</div>"
                )
                inputs.addTextBoxCommandInput("statusInfo", "当前状态", summary, 7, True)
                inputs.addIntegerSpinnerCommandInput("wsPort", "WebSocket 端口", 1024, 65535, 1, _port)

                dd = inputs.addDropDownCommandInput(
                    "interactionMode",
                    "PCB 协同操作模式",
                    adsk.core.DropDownStyles.TextListDropDownStyle,
                )
                cur = get_interaction_mode()
                dd.listItems.add("PCB 整体移动（Board 自由移动/加约束，其余零件固定在 Board 上）", cur == "board_move")
                dd.listItems.add("器件位置编辑（锁定基板，极速拖拽编辑元器件）", cur == "component_move")
                inputs.addBoolValueInput("exportLogNow", "确定时导出 Fusion 诊断日志", True, "", False)
            except Exception:
                _log("Status command created error: " + traceback.format_exc()[:200])


def compute_palette_bottom_right_pos(
    vp_left: float,
    vp_top: float,
    vp_width: float,
    vp_height: float,
    pal_width: int = PALETTE_WIDTH,
    pal_height: int = PALETTE_HEIGHT,
    margin_right: int = PALETTE_MARGIN_RIGHT,
    margin_bottom: int = PALETTE_MARGIN_BOTTOM,
) -> Tuple[int, int]:
    """Compute floating screen (x, y) placing the palette cleanly at the workspace bottom-right corner."""
    if vp_width <= 0 or vp_height <= 0:
        return max(0, int(margin_right)), max(0, int(margin_bottom))
    x = int(round(vp_left + vp_width - pal_width - margin_right))
    y = int(round(vp_top + vp_height - pal_height - margin_bottom))
    return max(int(round(vp_left)), x), max(int(round(vp_top)), y)


def _get_work_area_rect() -> Optional[Tuple[int, int, int, int]]:
    """Return Windows primary monitor work area (left, top, width, height) excluding taskbar."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        rect = wt.RECT()
        # SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            if w > 0 and h > 0:
                return int(rect.left), int(rect.top), w, h
    except Exception:
        pass
    return None


def _position_palette_bottom_right(pal: Any, app: Any) -> Optional[Tuple[int, int]]:
    """Position the floating Fusion 360 HTML Palette at the bottom-right corner of the workspace."""
    if pal is None:
        return None
    try:
        if FUSION_AVAILABLE:
            pal.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
    except Exception:
        pass

    pal_w = PALETTE_WIDTH
    pal_h = PALETTE_HEIGHT
    try:
        pw = int(getattr(pal, "width", 0) or 0)
        ph = int(getattr(pal, "height", 0) or 0)
        if pw >= 150:
            pal_w = pw
        if ph >= 150:
            pal_h = ph
    except Exception:
        pass

    vp_rect: Optional[Tuple[float, float, float, float]] = None
    try:
        vp = getattr(app, "activeViewport", None) if app is not None else None
        if vp is not None:
            raw_w = float(getattr(vp, "width", 0) or 0)
            raw_h = float(getattr(vp, "height", 0) or 0)
            if raw_w > 0 and raw_h > 0:
                if FUSION_AVAILABLE and hasattr(vp, "viewToScreen"):
                    ul = vp.viewToScreen(adsk.core.Point2D.create(0, 0))
                    lr = vp.viewToScreen(adsk.core.Point2D.create(raw_w, raw_h))
                    if ul is not None:
                        scr_w = (float(lr.x) - float(ul.x)) if (lr is not None and float(lr.x) > float(ul.x) + 50) else raw_w
                        scr_h = (float(lr.y) - float(ul.y)) if (lr is not None and float(lr.y) > float(ul.y) + 50) else raw_h
                        vp_rect = (float(ul.x), float(ul.y), scr_w, scr_h)
                elif hasattr(vp, "viewToScreen"):
                    ul = vp.viewToScreen((0, 0))
                    lr = vp.viewToScreen((raw_w, raw_h))
                    if ul is not None:
                        scr_w = (float(lr.x) - float(ul.x)) if (lr is not None and float(lr.x) > float(ul.x) + 50) else raw_w
                        scr_h = (float(lr.y) - float(ul.y)) if (lr is not None and float(lr.y) > float(ul.y) + 50) else raw_h
                        vp_rect = (float(ul.x), float(ul.y), scr_w, scr_h)
    except Exception:
        vp_rect = None

    if vp_rect is None:
        wa = _get_work_area_rect()
        if wa is not None:
            vp_rect = (float(wa[0]), float(wa[1]), float(wa[2]), float(wa[3]))

    if vp_rect is None:
        return None

    pos_x, pos_y = compute_palette_bottom_right_pos(
        vp_rect[0], vp_rect[1], vp_rect[2], vp_rect[3], pal_w, pal_h
    )
    try:
        pal.setPosition(pos_x, pos_y)
        return pos_x, pos_y
    except Exception:
        return None


def _open_fusion_palette(toggle: bool = False) -> bool:
    """Create or show/toggle the Fusion 360 orange & light-gray floating control palette."""
    global _palette_ready, _palette_html_handler, _palette_close_handler
    if not FUSION_AVAILABLE:
        return False
    try:
        app = _get_app()
        if not app:
            return False
        palettes = app.userInterface.palettes
        for legacy_pid in LEGACY_PALETTE_IDS:
            old_pal = palettes.itemById(legacy_pid)
            if old_pal:
                try:
                    old_pal.deleteMe()
                except Exception:
                    pass
        pal = palettes.itemById(PALETTE_ID)
        if pal is None:
            html_path = _ensure_palette_html_file().replace("\\", "/")
            html_url = f"file:///{html_path}" if not html_path.startswith("/") else f"file://{html_path}"
            _palette_ready = False
            try:
                pal = palettes.add(
                    PALETTE_ID,
                    f"嘉立创EDA机电协同 v{ADDIN_VERSION}",
                    html_url,
                    True,
                    True,
                    True,
                    PALETTE_WIDTH,
                    PALETTE_HEIGHT,
                    True,
                )
            except TypeError:
                pal = palettes.add(
                    PALETTE_ID,
                    f"嘉立创EDA机电协同 v{ADDIN_VERSION}",
                    html_url,
                    True,
                    True,
                    True,
                    PALETTE_WIDTH,
                    PALETTE_HEIGHT,
                )
            pos = _position_palette_bottom_right(pal, app)
            if pos is not None:
                _log(f"Fusion palette created at workspace bottom-right: ({pos[0]}, {pos[1]})")
            _palette_html_handler = _PaletteHTMLHandler()
            pal.incomingFromHTML.add(_palette_html_handler)
            _handlers.append(_palette_html_handler)

            _palette_close_handler = _PaletteCloseHandler()
            pal.closed.add(_palette_close_handler)
            _handlers.append(_palette_close_handler)
            return True

        if toggle and pal.isVisible:
            pal.isVisible = False
        else:
            pal.isVisible = True
            pos = _position_palette_bottom_right(pal, app)
            if pos is not None:
                _log(f"Fusion palette positioned at workspace bottom-right: ({pos[0]}, {pos[1]})")
            _push_palette_state_main()
        return True
    except Exception as exc:
        _record_error("open_fusion_palette", exc)
        return False


def _destroy_fusion_palette() -> None:
    global _palette_ready, _palette_html_handler, _palette_close_handler
    _palette_ready = False
    if not FUSION_AVAILABLE:
        return
    try:
        app = _get_app()
        if app:
            for pid in (PALETTE_ID,) + LEGACY_PALETTE_IDS:
                pal = app.userInterface.palettes.itemById(pid)
                if pal:
                    if pid == PALETTE_ID and _palette_html_handler is not None:
                        try:
                            pal.incomingFromHTML.remove(_palette_html_handler)
                        except Exception:
                            pass
                    if pid == PALETTE_ID and _palette_close_handler is not None:
                        try:
                            pal.closed.remove(_palette_close_handler)
                        except Exception:
                            pass
                    pal.deleteMe()
    except Exception:
        pass
    _palette_html_handler = None
    _palette_close_handler = None


def _cleanup_toolbar_controls(ui: Any) -> None:
    """Remove current and legacy command controls/definitions across top toolbars and ribbon panels."""
    all_cmd_ids = (CMD_DEF_ID,) + LEGACY_CMD_DEF_IDS
    for ctrl in list(_added_controls):
        try:
            ctrl.deleteMe()
        except Exception:
            pass
    _added_controls.clear()
    _registered_toolbar_targets.clear()

    try:
        toolbars = getattr(ui, "toolbars", None)
        if toolbars is not None:
            for tb_id in LEGACY_TOP_TOOLBARS_TO_CLEAN:
                tb = toolbars.itemById(tb_id)
                if tb is not None:
                    for cid in all_cmd_ids:
                        existing = tb.controls.itemById(cid)
                        if existing:
                            try:
                                existing.deleteMe()
                            except Exception:
                                pass
    except Exception:
        pass

    try:
        panels = getattr(ui, "allToolbarPanels", None)
        if panels is not None:
            for panel_id in PREFERRED_PANELS:
                panel = panels.itemById(panel_id)
                if panel is not None:
                    for cid in all_cmd_ids:
                        existing = panel.controls.itemById(cid)
                        if existing:
                            try:
                                existing.deleteMe()
                            except Exception:
                                pass
    except Exception:
        pass

    try:
        cmd_defs = getattr(ui, "commandDefinitions", None)
        if cmd_defs is not None:
            for cid in all_cmd_ids:
                cd = cmd_defs.itemById(cid)
                if cd:
                    try:
                        cd.deleteMe()
                    except Exception:
                        pass
    except Exception:
        pass


def _register_toolbar_ui(ui_override: Optional[Any] = None) -> List[str]:
    """Register the custom orange PCB icon button into Fusion 360's top toolbar (QAT) and workspace panels."""
    if ui_override is None:
        if not FUSION_AVAILABLE:
            return []
        app = _get_app()
        if not app:
            return []
        ui = app.userInterface
    else:
        ui = ui_override

    try:
        _cleanup_toolbar_controls(ui)
        icon_folder = _ensure_icon_resource_folder()

        cmd_def = ui.commandDefinitions.addButtonDefinition(CMD_DEF_ID, CMD_NAME, CMD_DESC, icon_folder)
        try:
            cmd_def.tooltip = CMD_DESC
            clip_path = os.path.join(icon_folder, "64x64.png") if icon_folder else ""
            if clip_path and os.path.isfile(clip_path):
                cmd_def.toolClipFilename = clip_path
        except Exception:
            pass

        if FUSION_AVAILABLE:
            on_created = _StatusCommandCreatedHandler()
            cmd_def.commandCreated.add(on_created)
            _handlers.append(on_created)

        # Place the official JLCEDA Logo button ONLY on workspace ribbon panels (InsertPanel & SolidScriptsAddinsPanel).
        # Do NOT add to the top-left QAT undo/redo bar (legacy QAT entries are actively cleaned up above).
        panels = getattr(ui, "allToolbarPanels", None)
        if panels is not None:
            for panel_id in PREFERRED_PANELS:
                try:
                    panel = panels.itemById(panel_id)
                    if panel is None:
                        continue
                    ctrl = panel.controls.addCommand(cmd_def)
                    try:
                        ctrl.isPromotedByDefault = True
                    except Exception:
                        pass
                    try:
                        ctrl.isPromoted = True
                    except Exception:
                        pass
                    _added_controls.append(ctrl)
                    _registered_toolbar_targets.append(f"panel:{panel_id}")
                except Exception as p_exc:
                    _log(f"Ribbon panel '{panel_id}' registration skipped: {p_exc}")

        _log(f"Toolbar icon registered ({icon_folder or 'default'}) -> {_registered_toolbar_targets}")
    except Exception:
        _log("Toolbar UI registration skipped: " + traceback.format_exc()[:240])
    return list(_registered_toolbar_targets)


def _unregister_toolbar_ui(ui_override: Optional[Any] = None) -> None:
    if ui_override is None:
        if not FUSION_AVAILABLE:
            return
        app = _get_app()
        if not app:
            return
        ui = app.userInterface
    else:
        ui = ui_override
    try:
        _cleanup_toolbar_controls(ui)
    except Exception:
        pass


# ==================== Fusion 360 Add-In Entry Points ====================
def run(context: Any) -> None:
    global _host, _port, _cmd_terminated_handler
    _host, _port = _load_server_config()
    app = _get_app()
    if app:
        handler = _TaskEventHandler()
        evt = app.registerCustomEvent(_custom_event_id)
        evt.add(handler)
        _handlers.append(handler)
        _log(f"CustomEvent registered: {_custom_event_id}")

        # Instant board-move detection via commandTerminated
        try:
            _cmd_terminated_handler = _CommandTerminatedHandler()
            app.userInterface.commandTerminated.add(_cmd_terminated_handler)
        except Exception:
            _log("commandTerminated registration skipped: " + traceback.format_exc()[:200])

        # Register top toolbar icon only; palette stays hidden until the user clicks the toolbar icon
        targets = _register_toolbar_ui()
        _log(f"On-demand palette enabled (click toolbar icon to open/hide); targets={targets}")
    else:
        _log("WARNING: Fusion Application unavailable")
    _start_server()
    _log(f"JlcEdaFusionMcad Add-In v{ADDIN_VERSION} started on ws://{_host}:{_port}")


def stop(context: Any) -> None:
    global _imported_design, _imported_doc_name, _last_constraint_summary, _cmd_terminated_handler
    _log("JlcEdaFusionMcad Add-In stopping...")
    _stop_plane_guard_timer()
    _stop_server()
    _destroy_fusion_palette()
    _unregister_toolbar_ui()
    if FUSION_AVAILABLE:
        try:
            app = _get_app()
            if app:
                if _cmd_terminated_handler is not None:
                    try:
                        app.userInterface.commandTerminated.remove(_cmd_terminated_handler)
                    except Exception:
                        pass
                    _cmd_terminated_handler = None
                evt = app.registerCustomEvent(_custom_event_id)
                for h in _handlers:
                    try:
                        evt.remove(h)
                    except Exception:
                        pass
                app.unregisterCustomEvent(_custom_event_id)
        except Exception:
            pass
    _handlers.clear()
    _imported_design = None
    _imported_doc_name = ""
    _last_constraint_summary = ""
    _board_occs.clear()
    _board_contexts.clear()
    _designator_to_board_id.clear()
    _occ_objs.clear()
    designator_map.clear()
    name_to_designator.clear()
    _initial_offsets.clear()
    _last_positions.clear()
    _last_selected.clear()
    _upload_sessions.clear()
    _known_component_designators.clear()
    _log("JlcEdaFusionMcad Add-In stopped")


if __name__ == "__main__":
    _host, _port = _load_server_config()
    print(f"[JlcEdaMcad] Standalone WebSocket server mode on ws://{_host}:{_port}")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _ws_loop = loop
    try:
        loop.run_until_complete(_ws_serve(_handle_client, _host, _port))
    except KeyboardInterrupt:
        print("[JlcEdaMcad] Stopped")
    finally:
        loop.close()
