# -*- coding: utf-8 -*-
"""Comprehensive unit + live RFC 6455 WebSocket E2E tests for jlceda-fusion360-mcad v1.0.0."""
from __future__ import annotations

import asyncio
import atexit
import base64
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ADDIN_PATH = (
    Path(__file__).resolve().parent.parent
    / "fusion360-addin"
    / "JlcEdaFusionMcad"
    / "JlcEdaFusionMcad.py"
)

spec = importlib.util.spec_from_file_location("jlc_eda_fusion_mcad", ADDIN_PATH)
assert spec is not None and spec.loader is not None
addin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(addin)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _ws_encode_client_frame(opcode: int, payload: bytes, mask_key: bytes = b"\x37\xfa\x21\x3d") -> bytes:
    frame = bytearray()
    frame.append(0x80 | opcode)
    length = len(payload)
    if length < 126:
        frame.append(0x80 | length)
    elif length < 65536:
        frame.append(0x80 | 126)
        frame.extend(struct.pack("!H", length))
    else:
        frame.append(0x80 | 127)
        frame.extend(struct.pack("!Q", length))
    frame.extend(mask_key)
    if length:
        rep = (mask_key * (length // 4 + 1))[:length]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(rep, "big")).to_bytes(length, "big")
        frame.extend(masked)
    return bytes(frame)


async def _ws_read_server_frame(reader: asyncio.StreamReader) -> Tuple[int, bytes]:
    hdr = await reader.readexactly(2)
    opcode = hdr[0] & 0x0F
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    payload = await reader.readexactly(length)
    return opcode, payload


# ==================== Mock Fusion Objects ====================
class _FakePt:
    def __init__(self, x: float, y: float, z: float) -> None:
        self.x = x
        self.y = y
        self.z = z


class _FakeBBox:
    def __init__(self, min_pt: Tuple[float, float, float], max_pt: Tuple[float, float, float]) -> None:
        self.minPoint = _FakePt(*min_pt)
        self.maxPoint = _FakePt(*max_pt)


class _FakeBRepBody:
    def __init__(self, name: str, center_cm: Tuple[float, float, float], container: List[Any]) -> None:
        self.name = name
        self.isValid = True
        self.deleted = False
        self._container = container
        cx, cy, cz = center_cm
        self.boundingBox = _FakeBBox((cx - 0.5, cy - 0.5, cz - 0.1), (cx + 0.5, cy + 0.5, cz + 0.1))

    def deleteMe(self) -> None:
        self.deleted = True
        self.isValid = False
        if self in self._container:
            self._container.remove(self)


class _FakeAttr:
    def __init__(self, store: Dict[Tuple[str, str], str], group: str, name: str) -> None:
        self._store = store
        self._key = (group, name)

    @property
    def value(self) -> str:
        return self._store[self._key]

    def deleteMe(self) -> None:
        self._store.pop(self._key, None)


class _FakeAttributes:
    def __init__(self) -> None:
        self._store: Dict[Tuple[str, str], str] = {}

    def add(self, group: str, name: str, value: str) -> _FakeAttr:
        self._store[(group, name)] = value
        return _FakeAttr(self._store, group, name)

    def itemByName(self, group: str, name: str) -> Optional[_FakeAttr]:
        if (group, name) in self._store:
            return _FakeAttr(self._store, group, name)
        return None


class _FakeMat:
    def __init__(self, mat: List[List[float]]) -> None:
        self._m = [row[:] for row in mat]

    def getCell(self, i: int, j: int) -> float:
        return self._m[i][j]

    def setCell(self, i: int, j: int, val: float) -> None:
        self._m[i][j] = val

    def copy(self) -> "_FakeMat":
        return _FakeMat(self._m)


class _FakeTimelineObject:
    def __init__(self, name: str = "") -> None:
        self.name = name


class _FakeAsBuiltJointInput:
    def __init__(self, occ1: Any, occ2: Any, geom: Any) -> None:
        self.occ1 = occ1
        self.occ2 = occ2
        self.geom = geom
        self.motion: Optional[str] = None
        self.normal_dir: Any = None

    def setAsPlanarJointMotion(self, normal_dir: Any, *_args: Any) -> bool:
        self.motion = "planar"
        self.normal_dir = normal_dir
        return True


class _FakeAsBuiltJoint:
    def __init__(self, container: List[Any], j_input: _FakeAsBuiltJointInput) -> None:
        self._container = container
        self.occ1 = j_input.occ1
        self.occ2 = j_input.occ2
        self.geom = j_input.geom
        self.motion = j_input.motion
        self.name = ""
        self.isLightBulbOn = True
        self.attributes = _FakeAttributes()
        self.deleted = False

    def deleteMe(self) -> None:
        self.deleted = True
        if self in self._container:
            self._container.remove(self)


class _FakeAsBuiltJoints:
    def __init__(self) -> None:
        self.items: List[_FakeAsBuiltJoint] = []

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, idx: int) -> _FakeAsBuiltJoint:
        return self.items[idx]

    def createInput(self, occ1: Any, occ2: Any, geom: Any) -> _FakeAsBuiltJointInput:
        return _FakeAsBuiltJointInput(occ1, occ2, geom)

    def add(self, j_input: _FakeAsBuiltJointInput) -> _FakeAsBuiltJoint:
        j = _FakeAsBuiltJoint(self.items, j_input)
        self.items.append(j)
        return j


class _FakeRigidGroup:
    def __init__(self, container: List[Any], occs: List[Any], include_children: bool) -> None:
        self._container = container
        self.occurrences = list(occs)
        self.include_children = include_children
        self.timelineObject = _FakeTimelineObject()
        self.attributes = _FakeAttributes()
        self.deleted = False

    def deleteMe(self) -> None:
        self.deleted = True
        if self in self._container:
            self._container.remove(self)


class _FakeRigidGroups:
    def __init__(self) -> None:
        self.items: List[_FakeRigidGroup] = []

    @property
    def count(self) -> int:
        return len(self.items)

    def item(self, idx: int) -> _FakeRigidGroup:
        return self.items[idx]

    def add(self, occs: List[Any], include_children: bool) -> _FakeRigidGroup:
        assert len(occs) >= 2, "Fusion RigidGroup requires >= 2 occurrences"
        rg = _FakeRigidGroup(self.items, occs, include_children)
        self.items.append(rg)
        return rg


class _FakeOccurrences:
    def __init__(self, items: List[Any], parent_path: str = "") -> None:
        self._items = items
        self._parent_path = parent_path

    @property
    def count(self) -> int:
        return len(self._items)

    def item(self, idx: int) -> Any:
        return self._items[idx]

    def itemByName(self, name: str) -> Optional[Any]:
        for it in self._items:
            if it.name == name and getattr(it, "isValid", True):
                return it
        return None

    def addNewComponent(self, mat: Any) -> "_FakeOcc":
        comp = _FakeComponent("NewComp", [])
        occ = _FakeOcc(
            "NewComp:1",
            addin._m2l(mat),
            component=comp,
            parent_path=self._parent_path,
            strict_sub_ground=bool(self._parent_path),
        )
        comp._owner_occ = occ
        self._items.append(occ)
        return occ


class _FakeComponent:
    def __init__(self, name: str, child_occs: List[Any], parent_path: str = "", bodies: Optional[List[Any]] = None) -> None:
        self._name = name
        self._owner_occ: Optional[_FakeOcc] = None
        self.occurrences = _FakeOccurrences(child_occs, parent_path=parent_path)
        self.allOccurrences = self.occurrences
        self.asBuiltJoints = _FakeAsBuiltJoints()
        self.rigidGroups = _FakeRigidGroups()
        self._bodies_list = list(bodies or [])
        self.bRepBodies = _FakeOccurrences(self._bodies_list)

    @property
    def name(self) -> str:
        return self._name

    @name.setter
    def name(self, val: str) -> None:
        self._name = val
        if self._owner_occ is not None:
            self._owner_occ.name = f"{val}:1"


class _FakeOcc:
    def __init__(
        self,
        name: str,
        mat: List[List[float]],
        component: Optional[_FakeComponent] = None,
        parent_path: str = "Board:1",
        bbox: Optional[_FakeBBox] = None,
        strict_sub_ground: bool = False,
        is_proxy: bool = False,
        shared_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.name = name
        self.fullPathName = f"{parent_path}+{name}" if parent_path else name
        self.component = component
        self.attributes = _FakeAttributes()
        self.boundingBox = bbox
        self._strict_sub_ground = strict_sub_ground
        self._is_proxy = is_proxy
        self._parent_path = parent_path
        self._state = shared_state if shared_state is not None else {
            "isValid": True,
            "isGrounded": False,
            "isLightBulbOn": True,
            "mat": [row[:] for row in mat],
            "deleted": False,
        }

    @property
    def isValid(self) -> bool:
        return bool(self._state["isValid"])

    @isValid.setter
    def isValid(self, val: bool) -> None:
        self._state["isValid"] = bool(val)

    @property
    def deleted(self) -> bool:
        return bool(self._state["deleted"])

    @deleted.setter
    def deleted(self, val: bool) -> None:
        self._state["deleted"] = bool(val)

    @property
    def isLightBulbOn(self) -> bool:
        return bool(self._state["isLightBulbOn"])

    @isLightBulbOn.setter
    def isLightBulbOn(self, val: bool) -> None:
        self._state["isLightBulbOn"] = bool(val)

    @property
    def isGrounded(self) -> bool:
        if self._strict_sub_ground and self._parent_path and not self._is_proxy:
            raise RuntimeError("3 : isGrounded property is not available for the occurence of a sub component.")
        return bool(self._state["isGrounded"])

    @isGrounded.setter
    def isGrounded(self, val: bool) -> None:
        if self._strict_sub_ground and self._parent_path and not self._is_proxy:
            raise RuntimeError("3 : isGrounded property is not available for the occurence of a sub component.")
        self._state["isGrounded"] = bool(val)

    def createForAssemblyContext(self, top_occ: Any) -> "_FakeOcc":
        return _FakeOcc(
            self.name,
            self._state["mat"],
            component=self.component,
            parent_path=getattr(top_occ, "fullPathName", self._parent_path),
            bbox=self.boundingBox,
            strict_sub_ground=self._strict_sub_ground,
            is_proxy=True,
            shared_state=self._state,
        )

    @property
    def transform2(self) -> _FakeMat:
        return _FakeMat(self._state["mat"])

    @transform2.setter
    def transform2(self, value: Any) -> None:
        self._state["mat"] = [[value.getCell(i, j) for j in range(4)] for i in range(4)]

    def deleteMe(self) -> None:
        self._state["deleted"] = True
        self._state["isValid"] = False


# ==================== Unit Tests ====================
class TestMathAndTransformations(unittest.TestCase):
    def test_rigid_inverse_is_exact(self) -> None:
        m, axis = addin.compute_placement_matrix("y", 15.0, -30.0, 45.0, 12.5, -8.0, 4.2)
        self.assertEqual(axis, "y")
        inv = addin.mat_inv_rigid(m)
        prod = addin.mat_mul(m, inv)
        for i in range(4):
            for j in range(4):
                expected = 1.0 if i == j else 0.0
                self.assertAlmostEqual(prod[i][j], expected, places=7)

    def test_y_up_rotates_board_normal_to_plus_y(self) -> None:
        m, axis = addin.compute_placement_matrix("y", 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        self.assertEqual(axis, "y")
        self.assertAlmostEqual(m[0][2], 0.0, places=6)
        self.assertAlmostEqual(m[1][2], 1.0, places=6)
        self.assertAlmostEqual(m[2][2], 0.0, places=6)

    def test_auto_up_axis_follows_fusion_pref(self) -> None:
        _, axis_y = addin.compute_placement_matrix("auto", 0, 0, 0, 0, 0, 0, fusion_y_up_pref=True)
        _, axis_z = addin.compute_placement_matrix("auto", 0, 0, 0, 0, 0, 0, fusion_y_up_pref=False)
        self.assertEqual(axis_y, "y")
        self.assertEqual(axis_z, "z")

    def test_reapply_placement_preserves_manual_board_move(self) -> None:
        old_p, _ = addin.compute_placement_matrix("z", 0, 0, 0, 10.0, 0.0, 0.0)
        manual_delta = addin.mat_rot("z", 30.0)
        manual_delta[0][3] = 2.5
        manual_delta[1][3] = -1.0
        current_world = addin.mat_mul(old_p, manual_delta)

        new_p, _ = addin.compute_placement_matrix("y", 0, 0, 90.0, 20.0, 5.0, 0.0)
        reapplied = addin.compute_reapplied_world(current_world, old_p, new_p)
        expected = addin.mat_mul(new_p, manual_delta)
        for i in range(4):
            for j in range(4):
                self.assertAlmostEqual(reapplied[i][j], expected[i][j], places=6)

    def test_bottom_side_flipped_component_preserves_flip_on_rotate(self) -> None:
        bottom_mat = addin.mat_rot("x", 180.0)
        bottom_mat[0][3] = 1.2
        bottom_mat[1][3] = 2.3
        bottom_mat[2][3] = -0.16

        updated = addin.apply_local_pose(bottom_mat, 3.4, 5.6, -0.16, 90.0)
        self.assertAlmostEqual(updated[2][2], -1.0, places=6)
        x, y, z, rot = addin.extract_local_pose(updated)
        self.assertAlmostEqual(x, 3.4, places=6)
        self.assertAlmostEqual(y, 5.6, places=6)
        self.assertAlmostEqual(z, -0.16, places=6)
        self.assertAlmostEqual(addin.angle_diff_deg(rot, 90.0), 0.0, places=6)

    def test_angle_diff_handles_wraparound(self) -> None:
        self.assertAlmostEqual(addin.angle_diff_deg(179.9, -179.9), -0.2, places=6)
        self.assertAlmostEqual(addin.angle_diff_deg(-179.9, 179.9), 0.2, places=6)
        self.assertAlmostEqual(addin.angle_diff_deg(0.0, 360.0), 0.0, places=6)

    def test_bidirectional_offset_roundtrip_zero_jump(self) -> None:
        offset = (10.0, 20.0, 90.0, 1.35, 1.82, 0.16, 180.0)
        fx, fy, fz, frot = addin.eda_to_fusion_local(15.0, 17.0, 135.0, offset)
        self.assertAlmostEqual(fx, 1.85, places=6)
        self.assertAlmostEqual(fy, 1.52, places=6)
        self.assertAlmostEqual(fz, 0.16, places=6)
        self.assertAlmostEqual(addin.angle_diff_deg(frot, 225.0), 0.0, places=6)

        ex, ey, erot = addin.fusion_local_to_eda(fx, fy, frot, offset)
        self.assertAlmostEqual(ex, 15.0, places=6)
        self.assertAlmostEqual(ey, 17.0, places=6)
        self.assertAlmostEqual(erot, 135.0, places=6)

    def test_designator_matching_and_occurrence_classification(self) -> None:
        self.assertTrue(addin.match_designator("R1~0603", "R1"))
        self.assertTrue(addin.match_designator("U3 STM32F103C8T6", "U3"))
        self.assertFalse(addin.match_designator("R10~0603", "R1"))

        desigs = ["R1", "U1", "C2"]
        self.assertEqual(addin.classify_occurrence_role("R1~0603", desigs), ("component", "R1"))
        self.assertEqual(addin.classify_occurrence_role("PCB_Board", desigs), ("board_fixed", ""))
        self.assertEqual(addin.classify_occurrence_role("Silkscreen_Top", desigs), ("board_fixed", ""))
        self.assertEqual(addin.classify_occurrence_role("Via_01", desigs), ("board_fixed", ""))
        self.assertEqual(addin.classify_occurrence_role("JlcEda_BoardAnchor", desigs), ("anchor", ""))


class TestMultiBoardPruningAndRigidCarry(unittest.TestCase):
    def _build_mock_assembly(self) -> Tuple[Any, _FakeOcc, _FakeComponent, Dict[str, _FakeOcc]]:
        board_world, _ = addin.compute_placement_matrix("y", 0, 0, 30.0, 50.0, 20.0, 10.0)

        pcb_occ = _FakeOcc("PCB_Substrate:1", board_world, strict_sub_ground=True)
        silk_occ = _FakeOcc("Silkscreen_Top:1", board_world, strict_sub_ground=True)
        via_occ = _FakeOcc("Via_Group:1", board_world, strict_sub_ground=True)

        r1_local = addin.mat_copy(addin.IDENT_MAT)
        r1_local[0][3], r1_local[1][3], r1_local[2][3] = 1.5, 2.5, 0.16
        r1_occ = _FakeOcc("R1~0603:1", addin.mat_mul(board_world, r1_local), strict_sub_ground=True)

        u1_local = addin.mat_rot("x", 180.0)
        u1_local[0][3], u1_local[1][3], u1_local[2][3] = 3.0, 4.0, -0.16
        u1_occ = _FakeOcc("U1 STM32:1", addin.mat_mul(board_world, u1_local), strict_sub_ground=True)

        c2_local = addin.mat_copy(addin.IDENT_MAT)
        c2_local[0][3], c2_local[1][3], c2_local[2][3] = 5.0, 1.0, 0.16
        c2_occ = _FakeOcc("C2~0402:1", addin.mat_mul(board_world, c2_local), strict_sub_ground=True)

        children = [pcb_occ, silk_occ, via_occ, r1_occ, u1_occ, c2_occ]
        board_comp = _FakeComponent("Board", children, parent_path="Board:1")
        board_occ = _FakeOcc("Board:1", board_world, component=board_comp, parent_path="")

        root_comp = _FakeComponent("Root", [board_occ], parent_path="")
        root_comp.allOccurrences = _FakeOccurrences([board_occ] + children, parent_path="")
        fake_design = type(
            "FakeDesign",
            (),
            {"isValid": True, "isParametric": True, "rootComponent": root_comp, "snapshots": None},
        )()
        occs_map = {
            "pcb": pcb_occ,
            "silk": silk_occ,
            "via": via_occ,
            "R1": r1_occ,
            "U1": u1_occ,
            "C2": c2_occ,
        }
        return fake_design, board_occ, board_comp, occs_map

    def test_multi_board_pruning_by_selected_outline(self) -> None:
        # Two boards in one STEP with a calibrated offset (STEP = EDA + (10mm, -5mm))
        shift_x, shift_y = 10.0, -5.0
        regions = [
            {
                "id": "board-1",
                "minX": 0.0,
                "minY": 0.0,
                "maxX": 80.0,
                "maxY": 50.0,
                "polygon": [[0, 0], [80, 0], [80, 50], [0, 50]],
                "designators": ["R1", "U1"],
                "selected": True,
            },
            {
                "id": "board-2",
                "minX": 120.0,
                "minY": 0.0,
                "maxX": 160.0,
                "maxY": 30.0,
                "polygon": [[120, 0], [160, 0], [160, 30], [120, 30]],
                "designators": ["C2", "D1"],
                "selected": False,
            },
        ]
        component_poses = [
            {"designator": "R1", "x": 20.0, "y": 20.0, "rotation": 0.0},
            {"designator": "U1", "x": 50.0, "y": 25.0, "rotation": 0.0},
            {"designator": "C2", "x": 135.0, "y": 15.0, "rotation": 0.0},
            {"designator": "D1", "x": 150.0, "y": 10.0, "rotation": 0.0},
        ]

        def _mat_at_eda(ex: float, ey: float) -> List[List[float]]:
            m = addin.mat_copy(addin.IDENT_MAT)
            m[0][3] = (ex + shift_x) / 10.0
            m[1][3] = (ey + shift_y) / 10.0
            return m

        # Multi-body PCB node holding BOTH board FR4 solids
        sub_bodies: List[Any] = []
        body1 = _FakeBRepBody("FR4_Board1", ((40.0 + shift_x) / 10.0, (25.0 + shift_y) / 10.0, 0.0), sub_bodies)
        body2 = _FakeBRepBody("FR4_Board2", ((140.0 + shift_x) / 10.0, (15.0 + shift_y) / 10.0, 0.0), sub_bodies)
        sub_bodies.extend([body1, body2])
        pcb_sub_comp = _FakeComponent("PCB", [], bodies=sub_bodies)
        pcb_occ = _FakeOcc("PCB:1", addin.mat_copy(addin.IDENT_MAT), component=pcb_sub_comp)

        silk1 = _FakeOcc("Silkscreen_1:1", _mat_at_eda(35.0, 20.0))
        silk2 = _FakeOcc("Silkscreen_2:1", _mat_at_eda(140.0, 15.0))
        r1_occ = _FakeOcc("R1~0603:1", _mat_at_eda(20.0, 20.0))
        u1_occ = _FakeOcc("U1 STM32:1", _mat_at_eda(50.0, 25.0))
        c2_occ = _FakeOcc("C2~0402:1", _mat_at_eda(135.0, 15.0))
        d1_occ = _FakeOcc("D1~SOD123:1", _mat_at_eda(150.0, 10.0))

        host_comp = _FakeComponent("MultiBoard", [pcb_occ, silk1, silk2, r1_occ, u1_occ, c2_occ, d1_occ])
        top_occ = _FakeOcc("MultiBoard:1", addin.mat_copy(addin.IDENT_MAT), component=host_comp, parent_path="")

        direct_design = type("DirectDesign", (), {"isValid": True, "isParametric": False, "rootComponent": host_comp})()
        removed_occs, removed_bodies = addin._prune_board_to_regions(
            host_comp, top_occ, ["board-1"], regions, component_poses, design=direct_design
        )
        # Board-2's C2, D1, Silkscreen_2 occurrences AND FR4_Board2 body must be pruned!
        self.assertEqual(removed_occs, 3)
        self.assertEqual(removed_bodies, 1)
        self.assertFalse(r1_occ.deleted)
        self.assertFalse(u1_occ.deleted)
        self.assertFalse(silk1.deleted)
        self.assertFalse(body1.deleted)
        self.assertTrue(c2_occ.deleted)
        self.assertTrue(d1_occ.deleted)
        self.assertTrue(silk2.deleted)
        self.assertTrue(body2.deleted)

    def test_board_move_rigid_carry_preserves_relative_poses_and_zero_eda_echo(self) -> None:
        fake_design, board_occ, _board_comp, occs = self._build_mock_assembly()

        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]
            addin._get_design = lambda: fake_design  # type: ignore[assignment]
            addin._board_occs = [board_occ]
            addin._opts = dict(addin.DEFAULT_OPTIONS)
            addin._opts["groundBoard"] = False

            # Apply planar mode & start bidirectional sync
            addin._apply_board_constraints(fake_design, "planar", ["R1", "U1", "C2"])
            addin._do_build_mapping(
                [
                    {"designator": "R1", "x": 10.0, "y": 20.0, "rotation": 0.0},
                    {"designator": "U1", "x": 30.0, "y": 40.0, "rotation": 0.0},
                    {"designator": "C2", "x": 50.0, "y": 10.0, "rotation": 90.0},
                ]
            )
            addin.monitor_enabled = True

            # Record pre-move board-relative poses of all components
            pre_locals = {
                d: addin._occ_local_mat(occs[d], d) for d in ("R1", "U1", "C2")
            }

            # 1. User selects the Board sub-model (PCB_Substrate:1) directly and moves/rotates it!
            #    (Components are left behind in old world coordinates until rigid-carry executes)
            move_delta, _ = addin.compute_placement_matrix("z", 60.0, 0.0, 25.0, 35.0, -20.0, 15.0)
            new_board_world = addin.mat_mul(move_delta, addin._m2l(occs["pcb"].transform2))
            occs["pcb"].transform2 = _FakeMat(new_board_world)

            # Poll MUST trigger rigid-carry, restore EVERY component's exact relative pose, and emit ZERO EDA moves!
            updates_after_board_move = addin._do_poll_positions()
            self.assertEqual(updates_after_board_move, [])

            for d in ("R1", "U1", "C2"):
                post_local = addin._occ_local_mat(occs[d], d)
                self.assertFalse(
                    addin.matrices_differ(post_local, pre_locals[d]),
                    f"{d} relative pose drifted after Board move!",
                )
            # Bottom-side U1 must STILL be flipped relative to the newly tilted Board!
            self.assertAlmostEqual(addin._occ_local_mat(occs["U1"], "U1")[2][2], -1.0, places=6)

            # 2. Now user drags R1 individually by (+6mm, -3mm, +30deg) ON the newly tilted Board
            r1_cur_local = addin._occ_local_mat(occs["R1"], "R1")
            rx, ry, rz, rrot = addin.extract_local_pose(r1_cur_local)
            r1_moved_local = addin.apply_local_pose(r1_cur_local, rx + 0.6, ry - 0.3, rz, rrot + 30.0)
            occs["R1"].transform2 = _FakeMat(addin.mat_mul(new_board_world, r1_moved_local))

            comp_updates = addin._do_poll_positions()
            self.assertEqual(len(comp_updates), 1)
            self.assertEqual(comp_updates[0]["type"], "position_update_from_fusion360")
            self.assertEqual(comp_updates[0]["designator"], "R1")
            self.assertAlmostEqual(comp_updates[0]["x"], 16.0, places=5)
            self.assertAlmostEqual(comp_updates[0]["y"], 17.0, places=5)
            self.assertAlmostEqual(comp_updates[0]["rotation"], 30.0, places=5)

            # 3. User moves the Board a SECOND time -> R1 MUST keep its NEW (+6mm, -3mm, +30deg) relative pose!
            move_delta_2, _ = addin.compute_placement_matrix("z", 0.0, 20.0, -40.0, -15.0, 25.0, 5.0)
            new_board_world_2 = addin.mat_mul(move_delta_2, new_board_world)
            occs["pcb"].transform2 = _FakeMat(new_board_world_2)

            self.assertEqual(addin._do_poll_positions(), [])
            r1_final_local = addin._occ_local_mat(occs["R1"], "R1")
            self.assertFalse(addin.matrices_differ(r1_final_local, r1_moved_local))
        finally:
            addin._l2m = orig_l2m
            addin._get_design = orig_get_design
            addin._board_occs = []
            addin._board_contexts.clear()
            addin.monitor_enabled = False

    def test_planar_rigid_none_constraint_lifecycle_and_user_preservation(self) -> None:
        fake_design, board_occ, board_comp, occs = self._build_mock_assembly()

        user_j = board_comp.asBuiltJoints.add(_FakeAsBuiltJointInput(occs["pcb"], occs["silk"], None))
        user_j.name = "UserCustomJoint"
        user_rg = board_comp.rigidGroups.add([occs["pcb"], occs["silk"]], False)
        user_rg.timelineObject.name = "UserCustomRigidGroup"

        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]
            addin._get_design = lambda: fake_design  # type: ignore[assignment]
            addin._board_occs = [board_occ]
            addin._opts = dict(addin.DEFAULT_OPTIONS)

            res_planar = addin._apply_board_constraints(fake_design, "planar", ["R1", "U1", "C2"])
            self.assertTrue(res_planar["ok"])
            # Fast O(1) component edit mode: 0 slow per-part AsBuiltJoints, 1 Board-base RigidGroup
            self.assertEqual(res_planar["planarJoints"], 0)
            self.assertEqual(res_planar["rigidGroups"], 1)
            self.assertIn(user_j, board_comp.asBuiltJoints.items)
            self.assertIn(user_rg, board_comp.rigidGroups.items)

            res_rigid = addin._apply_board_constraints(fake_design, "rigid", ["R1", "U1", "C2"])
            self.assertTrue(res_rigid["ok"])
            self.assertEqual(res_rigid["rigidGroups"], 1)
            self.assertEqual([j.name for j in board_comp.asBuiltJoints.items], ["UserCustomJoint"])

            res_none = addin._apply_board_constraints(fake_design, "none", ["R1", "U1", "C2"])
            self.assertTrue(res_none["ok"])
            self.assertEqual([rg.timelineObject.name for rg in board_comp.rigidGroups.items], ["UserCustomRigidGroup"])

            addin._apply_board_constraints(fake_design, "planar", ["R1", "U1", "C2"])
            addin._do_build_mapping(
                [
                    {"designator": "R1", "x": 10.0, "y": 20.0, "rotation": 0.0},
                    {"designator": "U1", "x": 30.0, "y": 40.0, "rotation": 0.0},
                    {"designator": "C2", "x": 50.0, "y": 10.0, "rotation": 90.0},
                ]
            )
            addin._do_delete_object("C2")
            self.assertTrue(occs["C2"].deleted)
            self.assertNotIn("JlcEda_Planar_C2", {j.name for j in board_comp.asBuiltJoints.items})

            # Regression test for v0.5.0: collect_diagnostics_snapshot MUST NOT crash on sub-occ isGrounded!
            diag = addin.collect_diagnostics_snapshot()
            self.assertIn("sceneTree", diag)
            self.assertGreaterEqual(len(diag["sceneTree"]["nodes"]), 5)
            self.assertFalse(any("error" in n for n in diag["sceneTree"]["nodes"]))
        finally:
            addin._l2m = orig_l2m
            addin._get_design = orig_get_design
            addin._board_occs = []
            addin._board_contexts.clear()

    def test_direct_child_mapping_priority_and_planar_safe_position_update(self) -> None:
        fake_design, board_occ, board_comp, occs = self._build_mock_assembly()
        # Inject a nested decoy child whose name also mentions R1 (should NOT steal direct R1~0603:1)
        decoy_occ = _FakeOcc("R1~DecoySub:1", addin.mat_copy(addin.IDENT_MAT), parent_path="Board:1+R1~0603:1")
        fake_design.rootComponent.allOccurrences = _FakeOccurrences(
            [board_occ, decoy_occ] + [board_comp.occurrences.item(i) for i in range(board_comp.occurrences.count)],
            parent_path="",
        )

        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]
            addin._get_design = lambda: fake_design  # type: ignore[assignment]
            addin._board_occs = [board_occ]
            addin._opts = dict(addin.DEFAULT_OPTIONS)

            res = addin._apply_board_constraints(fake_design, "planar", ["R1", "U1", "C2"])
            self.assertEqual(res["planarJoints"], 0)
            self.assertEqual(res["rigidGroups"], 1)
            mapping = addin._do_build_mapping(
                [
                    {"designator": "R1", "x": 10.0, "y": 20.0, "rotation": 0.0},
                    {"designator": "U1", "x": 30.0, "y": 40.0, "rotation": 180.0},
                ]
            )
            mapped_by_d = {m["designator"]: m["fusion360Name"] for m in mapping}
            self.assertEqual(mapped_by_d["R1"], "R1~0603")
            self.assertEqual(mapped_by_d["U1"], "U1 STM32")

            # Verify bottom-side U1 move from EDA keeps Z-flip and exact XY delta
            addin._do_position_update("U1", 35.0, 32.0, 270.0)
            u1_local = addin._occ_local_mat(occs["U1"], "U1")
            ux, uy, uz, urot = addin.extract_local_pose(u1_local)
            self.assertAlmostEqual(u1_local[2][2], -1.0, places=6)
            self.assertAlmostEqual(ux, 3.5, places=5)
            self.assertAlmostEqual(uy, 3.2, places=5)
            self.assertAlmostEqual(uz, -0.16, places=5)
            self.assertAlmostEqual(addin.angle_diff_deg(urot, 90.0), 0.0, places=5)
        finally:
            addin._l2m = orig_l2m
            addin._get_design = orig_get_design
            addin._board_occs = []
            addin._board_contexts.clear()

    def test_whole_board_move_vs_component_move_mode_switch_and_user_joint_preservation(self) -> None:
        fake_design, board_occ, board_comp, occs = self._build_mock_assembly()
        user_shell_joint = board_comp.asBuiltJoints.add(_FakeAsBuiltJointInput(board_occ, occs["pcb"], None))
        user_shell_joint.name = "UserEnclosureMountJoint"

        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]
            addin._get_design = lambda: fake_design  # type: ignore[assignment]
            addin._board_occs = [board_occ]
            addin._opts = dict(addin.DEFAULT_OPTIONS)

            # Start in Component Position Edit mode (fast O(1), 0 slow AsBuiltJoints, Board grounded)
            res_comp = addin.set_interaction_mode("component_move", notify_client=False)
            self.assertTrue(res_comp["ok"])
            self.assertEqual(res_comp["interactionMode"], "component_move")
            self.assertTrue(board_occ.isGrounded)
            self.assertEqual(res_comp["planarJoints"], 0)
            self.assertEqual(res_comp["rigidGroups"], 1)
            self.assertIn(user_shell_joint, board_comp.asBuiltJoints.items)

            addin._do_build_mapping(
                [
                    {"designator": "R1", "x": 10.0, "y": 20.0, "rotation": 0.0},
                    {"designator": "U1", "x": 30.0, "y": 40.0, "rotation": 0.0},
                    {"designator": "C2", "x": 50.0, "y": 10.0, "rotation": 90.0},
                ]
            )
            addin.monitor_enabled = True
            pre_locals = {d: addin._occ_local_mat(occs[d], d) for d in ("R1", "U1", "C2")}

            # Test zero-timeline PCB-plane Z-snap: drag R1 off-plane (+0.5cm Z drift) -> snaps right back to orig_fz!
            r1_drifted = addin.apply_local_pose(pre_locals["R1"], 2.1, 2.8, 0.66, 15.0)
            b_world_now = addin._m2l(occs["pcb"].transform2)
            occs["R1"].transform2 = _FakeMat(addin.mat_mul(b_world_now, r1_drifted))
            snap_updates = addin._do_poll_positions()
            self.assertEqual(len(snap_updates), 1)
            self.assertEqual(snap_updates[0]["designator"], "R1")
            snapped_x, snapped_y, snapped_z, _ = addin.extract_local_pose(addin._occ_local_mat(occs["R1"], "R1"))
            self.assertAlmostEqual(snapped_x, 2.1, places=5)
            self.assertAlmostEqual(snapped_y, 2.8, places=5)
            self.assertAlmostEqual(snapped_z, 0.16, places=5)
            pre_locals["R1"] = addin._occ_local_mat(occs["R1"], "R1")

            # Switch to Whole PCB Move mode (board_move): board + all children MUST be ungrounded
            # and locked in a single RigidGroup so user can drag & constrain the whole PCB freely!
            res_board = addin.set_interaction_mode("board_move", notify_client=False)
            self.assertTrue(res_board["ok"])
            self.assertEqual(res_board["interactionMode"], "board_move")
            self.assertFalse(res_board["groundBoard"])
            self.assertFalse(board_occ.isGrounded)
            for key in ("pcb", "silk", "via", "R1", "U1", "C2"):
                self.assertFalse(addin._safe_get_grounded(occs[key], board_occ), f"{key} should be ungrounded in board_move")
            self.assertEqual(res_board["rigidGroups"], 1)
            self.assertIn(user_shell_joint, board_comp.asBuiltJoints.items)

            # Drag / constrain the whole PCB to a new 3D pose -> relative positions stay 100% invariant
            move_delta, _ = addin.compute_placement_matrix("z", 15.0, -25.0, 45.0, 22.0, -18.0, 12.0)
            new_world = addin.mat_mul(move_delta, addin._m2l(occs["pcb"].transform2))
            occs["pcb"].transform2 = _FakeMat(new_world)
            self.assertEqual(addin._do_poll_positions(), [])
            for d in ("R1", "U1", "C2"):
                self.assertFalse(addin.matrices_differ(addin._occ_local_mat(occs[d], d), pre_locals[d]))

            # Switch back to Component Edit mode -> user joint preserved, 0 slow joints, Board grounded!
            res_back = addin.set_interaction_mode("component_move", notify_client=False)
            self.assertTrue(res_back["ok"])
            self.assertTrue(board_occ.isGrounded)
            self.assertEqual(res_back["planarJoints"], 0)
            self.assertEqual(res_back["rigidGroups"], 1)
            self.assertIn(user_shell_joint, board_comp.asBuiltJoints.items)
        finally:
            addin._l2m = orig_l2m
            addin._get_design = orig_get_design
            addin._board_occs = []
            addin._board_contexts.clear()
            addin.monitor_enabled = False

    def test_fusion_palette_html_and_state_snapshot(self) -> None:
        html = addin.build_fusion_palette_html()
        self.assertIn(f"v{addin.ADDIN_VERSION}", html)
        for color in ("#F5F5F5", "#D9D9D9", "#808080", "#FF6B00", "#FFC9A3", "#FF9448"):
            self.assertIn(color, html)
        for old_color in ("#353535", "#404040", "#1890FF", "#4E4E4E", "#6283A2"):
            self.assertNotIn(old_color, html)
        # Restrained orange design: no large orange hero-banner gradient
        self.assertNotIn("hero-banner", html)
        self.assertIn("PCB 整体移动", html)
        self.assertIn("器件位置编辑", html)
        self.assertIn("switchMode('board_move')", html)
        self.assertIn("switchMode('component_move')", html)
        self.assertNotIn("switchMode('free')", html)
        self.assertIn("Created by JAHSEHKYLE", html)

        st = addin.get_palette_state()
        self.assertEqual(st["version"], addin.ADDIN_VERSION)
        self.assertIn("connected", st)
        self.assertIn("interactionMode", st)
        self.assertIn("wsEndpoint", st)
        self.assertIn("toolbarTargets", st)

    def test_top_toolbar_icon_registration_and_on_demand_popup_rule(self) -> None:
        import inspect

        # 1. Embedded icon resource folder must contain all 6 valid PNG files
        icon_dir = addin._ensure_icon_resource_folder()
        self.assertTrue(os.path.isdir(icon_dir))
        for fname in ("16x16.png", "32x32.png", "64x64.png", "16x16-dark.png", "32x32-dark.png", "64x64-dark.png"):
            fpath = os.path.join(icon_dir, fname)
            self.assertTrue(os.path.isfile(fpath), f"Missing toolbar icon {fname}")
            with open(fpath, "rb") as fh:
                self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")

        # 2. Startup run() MUST NOT auto-open the palette (on-demand only via toolbar icon click)
        run_src = inspect.getsource(addin.run)
        self.assertNotIn("_open_fusion_palette", run_src)

        # 3. Mock Fusion UI to verify QAT top toolbar + ribbon panel icon registration & clean unregister
        class _FakeControl:
            def __init__(self, cid: str, container: Dict[str, Any]) -> None:
                self.id = cid
                self._container = container
                self.isVisible = False
                self.isPromoted = False
                self.isPromotedByDefault = False
                self.deleted = False

            def deleteMe(self) -> None:
                self.deleted = True
                self._container.pop(self.id, None)

        class _FakeControls:
            def __init__(self) -> None:
                self.items: Dict[str, _FakeControl] = {}

            def itemById(self, cid: str) -> Optional[_FakeControl]:
                return self.items.get(cid)

            def addCommand(self, cmd_def: Any, *_args: Any) -> _FakeControl:
                ctrl = _FakeControl(cmd_def.id, self.items)
                self.items[cmd_def.id] = ctrl
                return ctrl

        class _FakeContainer:
            def __init__(self, cid: str) -> None:
                self.id = cid
                self.controls = _FakeControls()

        class _FakeCollection:
            def __init__(self, ids: Tuple[str, ...]) -> None:
                self._map = {i: _FakeContainer(i) for i in ids}

            def itemById(self, cid: str) -> Optional[_FakeContainer]:
                return self._map.get(cid)

        class _FakeCmdDef:
            def __init__(self, cid: str, name: str, desc: str, res_folder: str, store: Dict[str, Any]) -> None:
                self.id = cid
                self.name = name
                self.description = desc
                self.resourceFolder = res_folder
                self.tooltip = ""
                self.toolClipFilename = ""
                self._store = store

            def deleteMe(self) -> None:
                self._store.pop(self.id, None)

        class _FakeCmdDefs:
            def __init__(self) -> None:
                self.items: Dict[str, _FakeCmdDef] = {}

            def itemById(self, cid: str) -> Optional[_FakeCmdDef]:
                return self.items.get(cid)

            def addButtonDefinition(self, cid: str, name: str, desc: str, res_folder: str = "") -> _FakeCmdDef:
                cd = _FakeCmdDef(cid, name, desc, res_folder, self.items)
                self.items[cid] = cd
                return cd

        fake_ui = type(
            "FakeUI",
            (),
            {
                "commandDefinitions": _FakeCmdDefs(),
                "toolbars": _FakeCollection(("QAT", "QATRight")),
                "allToolbarPanels": _FakeCollection(("InsertPanel", "SolidScriptsAddinsPanel")),
            },
        )()

        # Pre-seed legacy v1/v2 controls (including QAT from v0.6.2) to ensure clean migration & QAT removal!
        legacy_def_v1 = fake_ui.commandDefinitions.addButtonDefinition("JlcEdaFusionMcadStatusCmd_v1", "Old", "Old", "")
        legacy_def_v2 = fake_ui.commandDefinitions.addButtonDefinition("JlcEdaFusionMcadPanelCmd_v2", "Old2", "Old2", "")
        fake_ui.allToolbarPanels.itemById("InsertPanel").controls.addCommand(legacy_def_v1)
        fake_ui.toolbars.itemById("QAT").controls.addCommand(legacy_def_v2)

        targets = addin._register_toolbar_ui(ui_override=fake_ui)
        # QAT must NOT have any plugin icon added, and legacy QAT icon MUST be deleted!
        self.assertNotIn("toolbar:QAT", targets)
        self.assertNotIn("toolbar:QATRight", targets)
        self.assertIsNone(fake_ui.toolbars.itemById("QAT").controls.itemById("JlcEdaFusionMcadPanelCmd_v2"))
        self.assertIsNone(fake_ui.toolbars.itemById("QAT").controls.itemById(addin.CMD_DEF_ID))
        self.assertIn("panel:InsertPanel", targets)
        self.assertIn("panel:SolidScriptsAddinsPanel", targets)
        self.assertIsNone(fake_ui.commandDefinitions.itemById("JlcEdaFusionMcadStatusCmd_v1"))
        self.assertIsNone(fake_ui.commandDefinitions.itemById("JlcEdaFusionMcadPanelCmd_v2"))

        new_def = fake_ui.commandDefinitions.itemById(addin.CMD_DEF_ID)
        self.assertIsNotNone(new_def)
        self.assertEqual(new_def.resourceFolder, icon_dir)
        self.assertTrue(fake_ui.allToolbarPanels.itemById("InsertPanel").controls.itemById(addin.CMD_DEF_ID).isPromoted)

        addin._unregister_toolbar_ui(ui_override=fake_ui)
        self.assertIsNone(fake_ui.commandDefinitions.itemById(addin.CMD_DEF_ID))
        self.assertIsNone(fake_ui.toolbars.itemById("QAT").controls.itemById(addin.CMD_DEF_ID))
        self.assertIsNone(fake_ui.allToolbarPanels.itemById("InsertPanel").controls.itemById(addin.CMD_DEF_ID))


class TestLiveWebSocketAndProtocolE2E(unittest.TestCase):
    def test_websocket_handshake_chunked_step_multi_outline_and_constraints(self) -> None:
        asyncio.run(self._run_ws_e2e())

    async def _run_ws_e2e(self) -> None:
        port = _find_free_port()
        addin._host = "127.0.0.1"
        addin._port = port
        addin._opts = dict(addin.DEFAULT_OPTIONS)

        server_task = asyncio.create_task(addin._ws_serve(addin._handle_client, "127.0.0.1", port))
        await asyncio.sleep(0.15)

        saved_path: Optional[str] = None
        try:
            r0, w0 = await asyncio.open_connection("127.0.0.1", port)
            w0.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            await w0.drain()
            self.assertIn(b"400 Bad Request", await r0.readline())
            w0.close()

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            req = (
                f"GET / HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            writer.write(req.encode("ascii"))
            await writer.drain()

            resp_headers = b""
            while not resp_headers.endswith(b"\r\n\r\n"):
                resp_headers += await reader.readexactly(1)
            self.assertIn(b"101 Switching Protocols", resp_headers)
            self.assertIn(expected_accept.encode("ascii"), resp_headers)

            async def send_json(obj: Dict[str, Any]) -> None:
                writer.write(_ws_encode_client_frame(0x1, json.dumps(obj).encode("utf-8")))
                await writer.drain()

            async def recv_json() -> Dict[str, Any]:
                op, data = await asyncio.wait_for(_ws_read_server_frame(reader), timeout=5.0)
                self.assertEqual(op, 0x1)
                return json.loads(data.decode("utf-8"))

            confirmed = await recv_json()
            self.assertEqual(confirmed["type"], "connection_confirmed")
            self.assertEqual(confirmed["version"], addin.ADDIN_VERSION)

            header = b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('JLCEDA STEP'),'2;1');\nENDSEC;\nDATA;\n"
            body = os.urandom(1_150_000)
            step_bytes = header + base64.b64encode(body) + b"\nENDSEC;\nEND-ISO-10303-21;\n"
            chunk_size = 512 * 1024
            chunks = [step_bytes[i : i + chunk_size] for i in range(0, len(step_bytes), chunk_size)]

            await send_json(
                {
                    "type": "file_upload_start",
                    "sessionId": "e2e-v030",
                    "filename": "DualBoard.step",
                    "totalSize": len(step_bytes),
                    "totalChunks": len(chunks),
                    "options": {
                        "importMode": "active",
                        "constraintMode": "planar",
                        "exportByOutline": True,
                        "splitMultiBoards": True,
                    },
                    "componentDesignators": ["R1", "U1", "C2"],
                    "componentPoses": [
                        {"designator": "R1", "x": 10.0, "y": 15.0, "rotation": 0.0},
                        {"designator": "C2", "x": 120.0, "y": 10.0, "rotation": 90.0},
                    ],
                    "boardRegions": [
                        {"id": "board-1", "minX": 0, "minY": 0, "maxX": 80, "maxY": 50, "selected": True, "designators": ["R1", "U1"]},
                        {"id": "board-2", "minX": 100, "minY": 0, "maxX": 150, "maxY": 30, "selected": False, "designators": ["C2"]},
                    ],
                }
            )
            self.assertEqual((await recv_json())["type"], "upload_started")

            for idx, raw_chunk in enumerate(chunks):
                await send_json(
                    {
                        "type": "file_upload_chunk",
                        "sessionId": "e2e-v030",
                        "index": idx,
                        "data": base64.b64encode(raw_chunk).decode("ascii"),
                    }
                )
                ack = await recv_json()
                self.assertEqual(ack["received"], idx + 1)

            self.assertEqual((await recv_json())["type"], "upload_complete")
            self.assertEqual((await recv_json())["type"], "import_started")
            import_done = await recv_json()
            self.assertEqual(import_done["type"], "import_complete")
            self.assertEqual(import_done["constraints"]["selectedBoards"], 1)
            self.assertEqual(import_done["constraints"]["totalBoards"], 2)

            saved_path = import_done.get("savedPath")
            assert saved_path is not None
            with open(saved_path, "rb") as fh:
                self.assertEqual(
                    hashlib.sha256(fh.read()).hexdigest(),
                    hashlib.sha256(step_bytes).hexdigest(),
                )

            # Verify get_logs -> fusion_logs live diagnostic pull over WebSocket
            addin._record_error("e2e_probe", RuntimeError("synthetic probe error"))
            await send_json({"type": "get_logs", "requestId": "diag-req-01", "maxLines": 200})
            logs_reply = await recv_json()
            self.assertEqual(logs_reply["type"], "fusion_logs")
            self.assertEqual(logs_reply["requestId"], "diag-req-01")
            self.assertIsInstance(logs_reply["lines"], list)
            self.assertGreater(len(logs_reply["lines"]), 0)
            self.assertEqual(logs_reply["stats"]["version"], addin.ADDIN_VERSION)
            diag = logs_reply.get("diagnostics")
            self.assertIsInstance(diag, dict)
            self.assertEqual(diag["environment"]["addinVersion"], addin.ADDIN_VERSION)
            self.assertIn("runtimeState", diag)
            self.assertTrue(
                any("synthetic probe error" in str(e.get("error", "")) for e in diag.get("recentErrors", []))
            )

            # Verify live set_interaction_mode over WebSocket
            await send_json({"type": "set_interaction_mode", "mode": "board_move"})
            mode_reply = await recv_json()
            self.assertEqual(mode_reply["type"], "constraints_applied")
            self.assertEqual(addin.get_interaction_mode(), "board_move")
            self.assertFalse(addin._ground_board())

            await send_json({"type": "set_interaction_mode", "mode": "component_move"})
            mode_reply2 = await recv_json()
            self.assertEqual(mode_reply2["type"], "constraints_applied")
            self.assertEqual(addin.get_interaction_mode(), "component_move")
            self.assertTrue(addin._ground_board())

            writer.write(_ws_encode_client_frame(0x8, b""))
            await writer.drain()
            writer.close()
        finally:
            if saved_path and os.path.exists(saved_path):
                os.remove(saved_path)
            if addin._ws_server is not None:
                addin._ws_server.close()
            server_task.cancel()
            try:
                await server_task
            except BaseException:
                pass


class TestDiagnosticLogging(unittest.TestCase):
    def test_record_error_and_standalone_diagnostic_export(self) -> None:
        import tempfile

        try:
            raise ValueError("simulated geometry constraint failure")
        except ValueError as exc:
            addin._record_error("unit_test_constraint", exc, "board=board-1")

        diag = addin.collect_diagnostics_snapshot()
        self.assertEqual(diag["environment"]["addinVersion"], addin.ADDIN_VERSION)
        self.assertTrue(
            any(
                e.get("context") == "unit_test_constraint"
                and "simulated geometry constraint failure" in str(e.get("error", ""))
                and "ValueError" in str(e.get("traceback", ""))
                for e in diag["recentErrors"]
            )
        )

        tmp_log = os.path.join(tempfile.gettempdir(), f"jlceda_diag_test_{os.getpid()}.log")
        try:
            ok, out_path = addin.export_logs_to_path(tmp_log, max_lines=200)
            self.assertTrue(ok)
            self.assertEqual(out_path, tmp_log)
            with open(tmp_log, "r", encoding="utf-8") as fh:
                content = fh.read()
            self.assertIn("FUSION 360 DEEP DIAGNOSTICS SNAPSHOT (JSON)", content)
            self.assertIn("FUSION 360 RUNTIME LOG TAIL", content)
            self.assertIn("simulated geometry constraint failure", content)
        finally:
            if os.path.exists(tmp_log):
                os.remove(tmp_log)

    def test_v1_0_release_metadata_and_no_temp_desktop_autolog(self) -> None:
        """Verify v1.0.0 release cleanly removed the pre-1.0 temporary desktop auto-log feature."""
        self.assertEqual(addin.ADDIN_VERSION, "1.0.0")
        self.assertFalse(hasattr(addin, "ENABLE_PRE_1_0_DESKTOP_AUTOLOG"))
        self.assertFalse(hasattr(addin, "_desktop_autolog_path"))
        st = addin.get_palette_state()
        self.assertNotIn("preReleaseDesktopAutoLog", st)
        self.assertEqual(st["version"], "1.0.0")

    def test_staged_f3d_relay_trigger_and_full_pipeline(self) -> None:
        # 1) Trigger condition checks
        empty_param = type(
            "EmptyParamDesign",
            (),
            {
                "isParametric": True,
                "rootComponent": type(
                    "R",
                    (),
                    {
                        "occurrences": type("C", (), {"count": 0})(),
                        "allOccurrences": type("C", (), {"count": 0})(),
                    },
                )(),
            },
        )()
        large_param = type(
            "LargeParamDesign",
            (),
            {
                "isParametric": True,
                "rootComponent": type(
                    "R",
                    (),
                    {
                        "occurrences": type("C", (), {"count": 61})(),
                        "allOccurrences": type("C", (), {"count": 733})(),
                    },
                )(),
            },
        )()
        large_direct = type(
            "LargeDirectDesign",
            (),
            {
                "isParametric": False,
                "rootComponent": large_param.rootComponent,
            },
        )()
        self.assertFalse(addin._should_use_staged_f3d_relay(empty_param, False, 0, 0, False))
        self.assertTrue(addin._should_use_staged_f3d_relay(empty_param, True, 1, 2, False))
        self.assertTrue(addin._should_use_staged_f3d_relay(large_param, False, 0, 0, False))
        self.assertFalse(addin._should_use_staged_f3d_relay(large_direct, False, 0, 0, False))

        # 2) End-to-end staged relay pipeline mock test (STEP -> temp Direct doc -> .f3d export -> close -> reactivate -> .f3d insert)
        events: List[str] = []
        created_f3d_paths: List[str] = []

        class _FakeImportOpts:
            def __init__(self, kind: str, path: str) -> None:
                self.kind = kind
                self.path = path
                self.isViewFit = True

        class _FakeExportMgr:
            def createFusionArchiveExportOptions(self, path: str, comp: Any) -> Dict[str, Any]:
                events.append(f"create_f3d_export:{getattr(comp, 'name', '')}")
                return {"path": path, "comp": comp}

            def execute(self, opts: Dict[str, Any]) -> bool:
                with open(opts["path"], "wb") as fh:
                    fh.write(b"FAKE_F3D_ARCHIVE_BINARY")
                created_f3d_paths.append(opts["path"])
                events.append("execute_f3d_export")
                return True

        stage_root = _FakeComponent("StageRoot", [])
        stage_design = type(
            "StageDesign",
            (),
            {
                "isValid": True,
                "isParametric": False,
                "rootComponent": stage_root,
                "exportManager": _FakeExportMgr(),
            },
        )()

        class _FakeProducts:
            def __init__(self, d: Any) -> None:
                self._d = d

            def itemByProductType(self, _ptype: str) -> Any:
                return self._d

        class _FakeDoc:
            def __init__(self, name: str, d: Any) -> None:
                self.name = name
                self.products = _FakeProducts(d)
                self.closed = False
                self.activated_count = 0

            def close(self, save_changes: bool) -> None:
                self.closed = True
                events.append(f"close:{self.name}:save={save_changes}")

            def activate(self) -> None:
                self.activated_count += 1
                events.append(f"activate:{self.name}")

        existing_occs = [_FakeOcc(f"HousingPart_{i}:1", addin.mat_copy(addin.IDENT_MAT)) for i in range(12)]
        target_root = _FakeComponent("microWSC v2.0", existing_occs)
        target_root.allOccurrences = _FakeOccurrences(existing_occs)
        target_design = type(
            "TargetDesign",
            (),
            {
                "isValid": True,
                "isParametric": True,
                "rootComponent": target_root,
                "snapshots": None,
            },
        )()
        target_doc = _FakeDoc("microWSC v2.0", target_design)
        stage_doc = _FakeDoc("Untitled_Stage", stage_design)

        class _FakeImportMgr:
            def createSTEPImportOptions(self, path: str) -> _FakeImportOpts:
                return _FakeImportOpts("step", path)

            def createFusionArchiveImportOptions(self, path: str) -> _FakeImportOpts:
                return _FakeImportOpts("f3d", path)

            def importToNewDocument(self, opts: _FakeImportOpts) -> _FakeDoc:
                self.assert_step_opts = opts
                events.append(f"importToNewDocument:{opts.kind}:isViewFit={opts.isViewFit}")
                return stage_doc

            def importToTarget2(self, opts: _FakeImportOpts, root_comp: Any) -> List[_FakeOcc]:
                events.append(f"importToTarget2:{opts.kind}:isViewFit={opts.isViewFit}")
                new_pcb_comp = _FakeComponent("microWSC_v1.1.1", [])
                new_occ = _FakeOcc("microWSC_v1.1.1:1", addin.mat_copy(addin.IDENT_MAT), component=new_pcb_comp)
                root_comp.occurrences._items.append(new_occ)
                root_comp.allOccurrences._items.append(new_occ)
                return [new_occ]

        fake_app = type(
            "FakeApp",
            (),
            {
                "activeDocument": target_doc,
                "activeProduct": target_design,
                "importManager": _FakeImportMgr(),
                "activeViewport": None,
            },
        )()

        tmp_step = os.path.join(tempfile.gettempdir(), "jlceda_mcad_abc123_microWSC_v1.1.1.step")
        with open(tmp_step, "wb") as fh:
            fh.write(b"ISO-10303-21;\nEND-ISO-10303-21;\n")

        orig_get_app = addin._get_app
        orig_get_design = addin._get_design
        orig_l2m = addin._l2m
        try:
            addin._get_app = lambda: fake_app  # type: ignore[assignment]
            addin._get_design = lambda: target_design  # type: ignore[assignment]
            addin._l2m = _FakeMat  # type: ignore[assignment]
            addin._opts = dict(addin.DEFAULT_OPTIONS)
            addin._opts["importMode"] = "active"
            addin._opts["exportByOutline"] = False

            ok, details, _c_res = addin._import_step(tmp_step, ["R1", "U1"], [], [])
            self.assertTrue(ok, details)
            self.assertEqual(addin._last_import_report.get("strategy"), "staged_f3d_relay")
            self.assertTrue(stage_doc.closed)
            self.assertGreaterEqual(target_doc.activated_count, 1)
            self.assertIn("importToNewDocument:step:isViewFit=False", events)
            self.assertIn("execute_f3d_export", events)
            self.assertIn("close:Untitled_Stage:save=False", events)
            self.assertIn("activate:microWSC v2.0", events)
            self.assertIn("importToTarget2:f3d:isViewFit=False", events)
            # Temporary .f3d archive AND its parent stage directory must be cleaned up automatically
            self.assertEqual(len(created_f3d_paths), 1)
            self.assertTrue(os.path.basename(created_f3d_paths[0]) == "microWSC_v1.1.1.f3d")
            self.assertFalse(os.path.exists(created_f3d_paths[0]))
            self.assertFalse(os.path.exists(os.path.dirname(created_f3d_paths[0])))
        finally:
            addin._get_app = orig_get_app  # type: ignore[assignment]
            addin._get_design = orig_get_design  # type: ignore[assignment]
            addin._l2m = orig_l2m  # type: ignore[assignment]
            addin._imported_design = None
            addin._board_occs.clear()
            addin._board_contexts.clear()
            if os.path.exists(tmp_step):
                os.remove(tmp_step)

    def test_parametric_multi_board_prune_preserves_kept_substrate_via_remove_features(self) -> None:
        """Regression test for v0.6.8: in Parametric mode, pruning a multi-body STEP Board
        MUST use component.features.removeFeatures.add(body) instead of deleteMe()/deleteEntities()
        so the shared BaseFeature and the kept board's PCB substrate body are NEVER wiped out!
        """
        regions = [
            {
                "id": "board-1",
                "minX": -5.0,
                "minY": -45.0,
                "maxX": 30.0,
                "maxY": 0.0,
                "polygon": [[-5, 0], [30, 0], [30, -45], [-5, -45]],
                "designators": ["R5", "R11"],
                "selected": True,
            },
            {
                "id": "board-2",
                "minX": 0.0,
                "minY": -112.5,
                "maxX": 20.0,
                "maxY": -100.0,
                "polygon": [[0, -100], [20, -100], [20, -112.5], [0, -112.5]],
                "designators": ["U10"],
                "selected": False,
            },
        ]
        comp_poses = [
            {"designator": "R5", "x": 3.175, "y": -8.636, "rotation": 0.0},
            {"designator": "R11", "x": 2.881, "y": -30.099, "rotation": 0.0},
            {"designator": "U10", "x": 11.0, "y": -106.25, "rotation": 90.0},
        ]

        # Simulate Fusion's real Parametric BaseFeature trap: calling deleteMe() on ANY body wipes ALL sibling bodies!
        sub_bodies: List[Any] = []
        removed_via_feature: List[str] = []

        class _BaseFeatureBody(_FakeBRepBody):
            def deleteMe(self) -> None:
                # Simulates Fusion destroying the shared STEP BaseFeature!
                for b in list(self._container):
                    b.deleted = True
                    b.isValid = False
                self._container.clear()

        b_main = _BaseFeatureBody("Board1_Substrate", (1.25, -2.25, 0.05), sub_bodies)
        b_sub = _BaseFeatureBody("Board2_Substrate", (1.00, -10.625, 0.05), sub_bodies)
        b_sub_pad1 = _BaseFeatureBody("Board2_Pad1", (0.78, -10.305, 0.05), sub_bodies)
        b_sub_pad2 = _BaseFeatureBody("Board2_Pad2", (1.42, -10.945, 0.05), sub_bodies)
        sub_bodies.extend([b_main, b_sub, b_sub_pad1, b_sub_pad2])

        class _FakeRemoveFeatures:
            def add(self, body: Any) -> Any:
                removed_via_feature.append(body.name)
                body.isValid = False
                return body

        board_sub_comp = _FakeComponent("Board~IRr1", [], bodies=sub_bodies)
        board_sub_comp.features = type("F", (), {"removeFeatures": _FakeRemoveFeatures()})()
        board_sub_occ = _FakeOcc("Board~IRr1:1", addin.mat_copy(addin.IDENT_MAT), component=board_sub_comp)

        def _mat_mm(x_mm: float, y_mm: float) -> List[List[float]]:
            m = addin.mat_copy(addin.IDENT_MAT)
            m[0][3] = x_mm / 10.0
            m[1][3] = y_mm / 10.0
            return m

        r5_occ = _FakeOcc("R5~R0603:1", _mat_mm(3.175, -8.636))
        r11_occ = _FakeOcc("R11~R0603:1", _mat_mm(2.881, -30.099))
        u10_occ = _FakeOcc("U10~SOP6:1", _mat_mm(11.0, -106.25))

        host_comp = _FakeComponent("EasyEDA PCB Model~IRr1", [board_sub_occ, r5_occ, r11_occ, u10_occ])
        top_occ = _FakeOcc("EasyEDA PCB Model~IRr1:1", addin.mat_copy(addin.IDENT_MAT), component=host_comp, parent_path="")
        param_design = type("ParamDesign", (), {"isValid": True, "isParametric": True, "rootComponent": host_comp})()

        rem_occs, rem_bodies = addin._prune_board_to_regions(
            host_comp, top_occ, ["board-1"], regions, comp_poses, design=param_design
        )
        self.assertEqual(rem_occs, 1)
        self.assertEqual(rem_bodies, 3)
        # Main PCB substrate MUST remain intact and valid!
        self.assertTrue(b_main.isValid)
        self.assertFalse(b_main.deleted)
        self.assertFalse(board_sub_occ.deleted)
        self.assertEqual(removed_via_feature, ["Board2_Substrate", "Board2_Pad1", "Board2_Pad2"])
        self.assertFalse(r5_occ.deleted)
        self.assertFalse(r11_occ.deleted)
        self.assertTrue(u10_occ.deleted)

    def test_three_level_nested_f3d_whole_board_rotate_and_mode_switch_zero_drift(self) -> None:
        """Regression test for v0.6.9:
        1) 3-level nested .f3d assembly (root -> top_occ -> mid_occ -> Board + components)
           resolves true root proxies via host_occ (even when createForAssemblyContext(top_occ) fails).
        2) Translating & 3D-rotating the Board in board_move mode then switching to component_move
           keeps EVERY component's exact board-relative pose invariant (0 drift, 0 false EDA moves),
           including bottom-side flipped parts!
        """
        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]

            # Build strict 3-level nested assembly where level-3 child proxies ONLY succeed via mid_occ!
            class _NestedOcc(_FakeOcc):
                def __init__(self, name: str, world_mat: List[List[float]], parent_ctx: Any = None, **kw: Any) -> None:
                    self._transform2 = _FakeMat(world_mat)
                    self._backing: Optional["_NestedOcc"] = None
                    super().__init__(name, world_mat, **kw)
                    self._expected_parent_ctx = parent_ctx
                    self.assemblyContext = None

                def createForAssemblyContext(self, ctx_occ: Any) -> "_NestedOcc":
                    if self._expected_parent_ctx is not None and ctx_occ is not self._expected_parent_ctx:
                        raise RuntimeError("Invalid assemblyContext: must pass direct parent occurrence proxy!")
                    proxy = _NestedOcc(
                        self.name,
                        addin._m2l(self.transform2),
                        parent_ctx=None,
                        component=self.component,
                        parent_path=f"{getattr(ctx_occ, 'fullPathName', ctx_occ.name)}",
                    )
                    proxy.assemblyContext = ctx_occ
                    proxy._backing = self
                    return proxy

                @property
                def transform2(self) -> Any:
                    b = getattr(self, "_backing", None)
                    return b.transform2 if b is not None else self._transform2

                @transform2.setter
                def transform2(self, value: Any) -> None:
                    b = getattr(self, "_backing", None)
                    if b is not None:
                        b.transform2 = value
                    else:
                        self._transform2 = value

            top_comp = _FakeComponent("microWSC_v1.1.1", [])
            top_occ = _NestedOcc("microWSC_v1.1.1:1", addin.mat_copy(addin.IDENT_MAT), component=top_comp, parent_path="")

            mid_comp = _FakeComponent("EasyEDA PCB Model~IRr1", [])
            mid_occ = _NestedOcc(
                "EasyEDA PCB Model~IRr1:1",
                addin.mat_copy(addin.IDENT_MAT),
                parent_ctx=top_occ,
                component=mid_comp,
                parent_path="microWSC_v1.1.1:1",
            )
            top_comp.occurrences = _FakeOccurrences([mid_occ], parent_path="microWSC_v1.1.1:1")

            mid_proxy = mid_occ.createForAssemblyContext(top_occ)
            # Note: _resolve_constraint_hosts creates its own mid_proxy; accept any proxy with same fullPathName
            board_sub = _NestedOcc("Board~IRr1:1", addin.mat_copy(addin.IDENT_MAT), parent_ctx=None)
            r1_local = addin.mat_copy(addin.IDENT_MAT)
            r1_local[0][3], r1_local[1][3], r1_local[2][3] = 1.5, -2.0, 0.16
            r1_occ = _NestedOcc("R1~0603:1", r1_local, parent_ctx=None)

            u1_local = addin.mat_rot("x", 180.0)
            u1_local[0][3], u1_local[1][3], u1_local[2][3] = 2.5, -3.0, -0.16
            u1_occ = _NestedOcc("U1~QFN:1", u1_local, parent_ctx=None)

            # Enforce strict parent check: reject top_occ, accept any mid_occ proxy
            for child in (board_sub, r1_occ, u1_occ):
                def _strict_ctx(ctx_o: Any, _self: _NestedOcc = child) -> _NestedOcc:
                    if getattr(ctx_o, "name", "") != "EasyEDA PCB Model~IRr1:1":
                        raise RuntimeError("Wrong parent context: top_occ cannot proxy level-3 child!")
                    p = _NestedOcc(
                        _self.name,
                        addin._m2l(_self.transform2),
                        component=_self.component,
                        parent_path=ctx_o.fullPathName,
                    )
                    p.assemblyContext = ctx_o
                    p._backing = _self  # type: ignore[attr-defined]
                    return p
                child.createForAssemblyContext = _strict_ctx  # type: ignore[method-assign]

            mid_comp.occurrences = _FakeOccurrences([board_sub, r1_occ, u1_occ], parent_path=mid_proxy.fullPathName)
            root_comp = _FakeComponent("Root", [top_occ])
            root_comp.allOccurrences = _FakeOccurrences([top_occ, mid_proxy, board_sub, r1_occ, u1_occ])

            class _FakeSnaps:
                def __init__(self) -> None:
                    self.hasPendingSnapshot = True
                    self.added = 0
                    self.deleted = 0

                def add(self) -> Any:
                    self.added += 1
                    self.hasPendingSnapshot = False
                    return type("S", (), {"timelineObject": _FakeTimelineObject("JlcEda PCB")})()

            snaps = _FakeSnaps()
            fake_design = type(
                "NestedParamDesign",
                (),
                {"isValid": True, "isParametric": True, "rootComponent": root_comp, "snapshots": snaps},
            )()
            addin._get_design = lambda: fake_design  # type: ignore[assignment]
            addin._board_occs = [top_occ]
            addin._opts = dict(addin.DEFAULT_OPTIONS)

            # 1) Start in board_move mode & enable bidirectional sync
            addin.set_interaction_mode("board_move", notify_client=False)
            hosts = addin._resolve_constraint_hosts(fake_design)
            self.assertEqual(len(hosts), 1)
            self.assertEqual(hosts[0][3].name, "EasyEDA PCB Model~IRr1:1")

            mapping = addin._do_build_mapping([
                {"designator": "R1", "x": 15.0, "y": -20.0, "rotation": 0.0},
                {"designator": "U1", "x": 25.0, "y": -30.0, "rotation": 0.0},
            ])
            self.assertEqual(len(mapping), 2)
            addin.monitor_enabled = True

            # Record initial exact board-relative poses
            pre_r1_rel = addin._occ_local_mat(addin._occ_objs["R1"], "R1")
            pre_u1_rel = addin._occ_local_mat(addin._occ_objs["U1"], "U1")

            # 2) User translates & 3D-rotates the entire PCB (Board + RigidGroup moves all children together)
            new_board_world, _ = addin.compute_placement_matrix("z", 45.0, 20.0, 30.0, 35.0, -20.0, 15.0)
            board_sub.transform2 = _FakeMat(new_board_world)
            r1_occ.transform2 = _FakeMat(addin.mat_mul(new_board_world, pre_r1_rel))
            u1_occ.transform2 = _FakeMat(addin.mat_mul(new_board_world, pre_u1_rel))
            snaps.hasPendingSnapshot = True

            # Poll during board_move MUST emit ZERO false component moves to EDA
            self.assertEqual(addin._do_poll_positions(), [])

            # 3) Switch to component_move mode! Snapshot must be committed WITHOUT deleting prior snapshots
            addin.set_interaction_mode("component_move", notify_client=False)
            self.assertGreaterEqual(snaps.added, 1)
            self.assertEqual(snaps.deleted, 0)

            # Relative poses of BOTH top-side R1 and bottom-side U1 must be 100% invariant after mode switch!
            post_r1_rel = addin._occ_local_mat(addin._occ_objs["R1"], "R1")
            post_u1_rel = addin._occ_local_mat(addin._occ_objs["U1"], "U1")
            self.assertFalse(addin.matrices_differ(post_r1_rel, pre_r1_rel))
            self.assertFalse(addin.matrices_differ(post_u1_rel, pre_u1_rel))
            self.assertAlmostEqual(post_u1_rel[2][2], -1.0, places=6)

            # Poll immediately after switching to component_move MUST still emit ZERO false EDA moves!
            self.assertEqual(addin._do_poll_positions(), [])
        finally:
            addin.monitor_enabled = False
            addin._get_design = orig_get_design  # type: ignore[assignment]
            addin._l2m = orig_l2m  # type: ignore[assignment]
            addin._imported_design = None
            addin._board_occs.clear()
            addin._board_contexts.clear()
            addin.designator_map.clear()
            addin._occ_objs.clear()
            addin._initial_offsets.clear()
            addin._last_positions.clear()

    def test_standalone_plane_constraint_without_bidirectional_sync(self) -> None:
        """Regression test for v0.6.9: Even when bidirectional sync is OFF (monitor_enabled=False,
        designator_map empty), component_move mode MUST constrain dragged components strictly to the
        (possibly 3D-rotated) PCB plane while preserving in-plane XY moves and Z-axis rotation!
        """
        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]
            board_world, _ = addin.compute_placement_matrix("z", 60.0, 15.0, 25.0, 40.0, -10.0, 20.0)
            pcb_occ = _FakeOcc("Board:1", board_world)

            r1_local = addin.mat_copy(addin.IDENT_MAT)
            r1_local[0][3], r1_local[1][3], r1_local[2][3] = 1.0, 2.0, 0.16
            r1_occ = _FakeOcc("R1~0603:1", addin.mat_mul(board_world, r1_local))

            u1_local = addin.mat_rot("x", 180.0)
            u1_local[0][3], u1_local[1][3], u1_local[2][3] = 3.0, 1.0, -0.16
            u1_occ = _FakeOcc("U1~SOIC:1", addin.mat_mul(board_world, u1_local))

            host_comp = _FakeComponent("PCB_Asm", [pcb_occ, r1_occ, u1_occ])
            top_occ = _FakeOcc("PCB_Asm:1", board_world, component=host_comp, parent_path="")
            root_comp = _FakeComponent("Root", [top_occ])
            root_comp.allOccurrences = _FakeOccurrences([top_occ, pcb_occ, r1_occ, u1_occ])
            fake_design = type("FakeD", (), {"isValid": True, "isParametric": True, "rootComponent": root_comp, "snapshots": None})()

            addin._get_design = lambda: fake_design  # type: ignore[assignment]
            addin._board_occs = [top_occ]
            addin._known_component_designators = ["R1", "U1"]
            addin.monitor_enabled = False
            addin.designator_map.clear()
            addin._occ_objs.clear()
            addin._initial_offsets.clear()

            # Switch to component_move WITHOUT enabling bidirectional sync
            addin.set_interaction_mode("component_move", notify_client=False)
            self.assertFalse(addin.monitor_enabled)
            self.assertEqual(len(addin.designator_map), 0)

            # User drags R1 in-plane (+5mm, -3mm, +45deg) BUT accidentally lifts it +15mm off-board & tilts 25deg!
            bad_r1_local = addin.mat_mul(addin.mat_rot("x", 25.0), addin.mat_rot("z", 45.0))
            bad_r1_local[0][3] = 1.5   # 15mm (was 10mm)
            bad_r1_local[1][3] = 1.7   # 17mm (was 20mm)
            bad_r1_local[2][3] = 1.66  # lifted +15mm off PCB plane!
            r1_occ.transform2 = _FakeMat(addin.mat_mul(board_world, bad_r1_local))

            # User drags bottom-side U1 off-board by -12mm
            bad_u1_local = addin.mat_mul(addin.mat_rot("y", 20.0), u1_local)
            bad_u1_local[0][3] = 3.4
            bad_u1_local[1][3] = 1.2
            bad_u1_local[2][3] = -1.36
            u1_occ.transform2 = _FakeMat(addin.mat_mul(board_world, bad_u1_local))

            # Run standalone plane guard tick (NO bidirectional sync!)
            addin._do_plane_guard_tick()

            # Verify R1 snapped back to exact z=0.16cm with zero tilt while preserving XY=(1.5, 1.7)cm!
            final_r1 = addin.mat_mul(addin.mat_inv_rigid(board_world), addin._m2l(r1_occ.transform2))
            self.assertAlmostEqual(final_r1[0][3], 1.5, places=4)
            self.assertAlmostEqual(final_r1[1][3], 1.7, places=4)
            self.assertAlmostEqual(final_r1[2][3], 0.16, places=4)
            self.assertAlmostEqual(final_r1[2][2], 1.0, places=4)
            self.assertAlmostEqual(final_r1[2][0], 0.0, places=4)
            self.assertAlmostEqual(final_r1[2][1], 0.0, places=4)

            # Verify bottom-side U1 snapped back to exact z=-0.16cm & preserved flip (z_normal = -1.0)!
            final_u1 = addin.mat_mul(addin.mat_inv_rigid(board_world), addin._m2l(u1_occ.transform2))
            self.assertAlmostEqual(final_u1[0][3], 3.4, places=4)
            self.assertAlmostEqual(final_u1[1][3], 1.2, places=4)
            self.assertAlmostEqual(final_u1[2][3], -0.16, places=4)
            self.assertAlmostEqual(final_u1[2][2], -1.0, places=4)
        finally:
            addin._get_design = orig_get_design  # type: ignore[assignment]
            addin._l2m = orig_l2m  # type: ignore[assignment]
            addin._imported_design = None
            addin._board_occs.clear()
            addin._board_contexts.clear()

    def test_palette_bottom_right_positioning(self) -> None:
        """Regression test for v0.6.10: Fusion palette must always open at the bottom-right
        corner of the active workspace (supporting High-DPI viewToScreen and multi-monitor coords).
        """
        # 1. Pure coordinate math (standard 1920x1080 workspace)
        x, y = addin.compute_palette_bottom_right_pos(100.0, 80.0, 1600.0, 900.0, 400, 525, 18, 48)
        self.assertEqual(x, 100 + 1600 - 400 - 18)
        self.assertEqual(y, 80 + 900 - 525 - 48)

        # 2. Multi-monitor left screen (negative viewport origin X) must stay on that monitor
        lx, ly = addin.compute_palette_bottom_right_pos(-1920.0, 40.0, 1600.0, 900.0, 400, 525, 18, 48)
        self.assertEqual(lx, -1920 + 1600 - 400 - 18)
        self.assertEqual(ly, 40 + 900 - 525 - 48)

        # 3. Very small viewport clamps cleanly to viewport top-left
        sx, sy = addin.compute_palette_bottom_right_pos(200.0, 120.0, 300.0, 300.0, 400, 525, 18, 48)
        self.assertEqual((sx, sy), (200, 120))

        # 4. _position_palette_bottom_right with High-DPI (1.5x) viewport mock
        placed: List[Tuple[int, int]] = []

        class _FakePt:
            def __init__(self, px: float, py: float) -> None:
                self.x = px
                self.y = py

        class _FakeViewport:
            width = 1000
            height = 600

            def viewToScreen(self, pt: Tuple[float, float]) -> _FakePt:
                # Simulate 1.5x DPI scaling and offset (120, 90)
                return _FakePt(120.0 + pt[0] * 1.5, 90.0 + pt[1] * 1.5)

        class _FakePalette:
            width = 400
            height = 525

            def setPosition(self, px: int, py: int) -> None:
                placed.append((px, py))

        fake_app = type("FakeApp", (), {"activeViewport": _FakeViewport()})()
        res = addin._position_palette_bottom_right(_FakePalette(), fake_app)
        expected = (
            120 + 1500 - 400 - addin.PALETTE_MARGIN_RIGHT,
            90 + 900 - 525 - addin.PALETTE_MARGIN_BOTTOM,
        )
        self.assertEqual(res, expected)
        self.assertEqual(placed, [expected])

    def test_full_export_nested_copper_silkscreen_pruning_and_rigid_lock(self) -> None:
        """Regression test for v0.6.10:
        1) EasyEDA full-export layer names (TopCopper~JMuF, BottomCopper~JMuF, TopSilkscreen~JMuF,
           BottomSilkscreen~JMuF, TopFpcStiffener~JMuF, BottomFpcStiffener~JMuF) MUST classify as
           'board_fixed' even when component_designators is empty/None!
        2) Partial board-outline pruning MUST recursively remove unselected boards' nested copper
           and silkscreen sub-occurrences while keeping 100% of the selected board's copper/silkscreen.
        3) Top/Bottom copper & silkscreen (and their nested sub-occurrences) MUST stay rigidly
           locked to Board in BOTH board_move and component_move modes (never movable relative to PCB).
        """
        # 1. Layer classification without designator list
        for layer_name in (
            "Board~JMuF",
            "TopCopper~JMuF",
            "BottomCopper~JMuF",
            "TopSilkscreen~JMuF",
            "BottomSilkscreen~JMuF",
            "TopFpcStiffener~JMuF",
            "BottomFpcStiffener~JMuF",
        ):
            role, des = addin.classify_occurrence_role(layer_name, None)
            self.assertEqual(role, "board_fixed", f"{layer_name} must be board_fixed, got {role}/{des}")

        # Verify real components still classify as components
        self.assertEqual(addin.classify_occurrence_role("R11~R0603~yONA", None), ("component", "R11"))
        self.assertEqual(addin.classify_occurrence_role("H1~MountingHole~abc", None), ("component", "H1"))

        # 2. Build realistic 2-board full-export assembly with nested copper & silkscreen sub-occurrences
        class _Pt3:
            def __init__(self, x: float, y: float, z: float) -> None:
                self.x, self.y, self.z = x, y, z

        class _BBox:
            def __init__(self, x0: float, y0: float, x1: float, y1: float) -> None:
                self.minPoint = _Pt3(x0, y0, 0.0)
                self.maxPoint = _Pt3(x1, y1, 0.16)

        class _FakeBody:
            def __init__(self, name: str, x0: float, y0: float, x1: float, y1: float) -> None:
                self.name = name
                self.isValid = True
                self.deleted = False
                self.boundingBox = _BBox(x0, y0, x1, y1)

            def deleteMe(self) -> None:
                self.deleted = True
                self.isValid = False

        class _FakeBodies:
            def __init__(self, items: List[_FakeBody]) -> None:
                self.items = items

            @property
            def count(self) -> int:
                return len([b for b in self.items if b.isValid])

            def item(self, i: int) -> _FakeBody:
                return [b for b in self.items if b.isValid][i]

        def _make_sub_occ(name: str, cx_cm: float, cy_cm: float, half_cm: float = 0.2) -> _FakeOcc:
            m = addin.mat_copy(addin.IDENT_MAT)
            m[0][3], m[1][3] = cx_cm, cy_cm
            sub = _FakeOcc(name, m)
            sub.boundingBox = _BBox(cx_cm - half_cm, cy_cm - half_cm, cx_cm + half_cm, cy_cm + half_cm)
            return sub

        # Board 1 in [0..35mm, 0..45mm] (0..3.5cm, 0..4.5cm); Board 2 in [0..20mm, -30..-15mm] (0..2cm, -3..-1.5cm)
        regions = [
            {
                "id": "board-1",
                "selected": True,
                "minX": 0.0, "minY": 0.0, "maxX": 35.0, "maxY": 45.0,
                "polygon": [[0.0, 0.0], [35.0, 0.0], [35.0, 45.0], [0.0, 45.0]],
                "designators": ["R1"],
            },
            {
                "id": "board-2",
                "selected": False,
                "minX": 0.0, "minY": -30.0, "maxX": 20.0, "maxY": -15.0,
                "polygon": [[0.0, -30.0], [20.0, -30.0], [20.0, -15.0], [0.0, -15.0]],
                "designators": ["R2"],
            },
        ]

        # Substrate with 2 bodies (board-1 & board-2)
        b1_body = _FakeBody("Body1", 0.0, 0.0, 3.5, 4.5)
        b2_body = _FakeBody("Body2", 0.0, -3.0, 2.0, -1.5)
        board_comp = _FakeComponent("Board~JMuF", [])
        board_comp.bRepBodies = _FakeBodies([b1_body, b2_body])
        board_sub_occ = _FakeOcc("Board~JMuF:1", addin.mat_copy(addin.IDENT_MAT), component=board_comp)
        board_sub_occ.boundingBox = _BBox(0.0, -3.0, 3.5, 4.5)

        # TopCopper container with 2 traces on board-1 and 2 traces on board-2
        tc_b1_a = _make_sub_occ("TopCopper~JMuF:1", 1.0, 1.5)
        tc_b1_b = _make_sub_occ("TopCopper~JMuF:2", 2.5, 3.0)
        tc_b2_a = _make_sub_occ("TopCopper~JMuF:3", 0.8, -2.2)
        tc_b2_b = _make_sub_occ("TopCopper~JMuF:4", 1.5, -2.5)
        tc_comp = _FakeComponent("TopCopper~JMuF", [tc_b1_a, tc_b1_b, tc_b2_a, tc_b2_b])
        tc_occ = _FakeOcc("TopCopper~JMuF:1", addin.mat_copy(addin.IDENT_MAT), component=tc_comp)
        tc_occ.boundingBox = _BBox(0.0, -3.0, 3.5, 4.5)

        # BottomSilkscreen container with 1 glyph on board-1 and 2 glyphs on board-2
        bs_b1 = _make_sub_occ("BottomSilkscreen~JMuF:1", 1.8, 2.0)
        bs_b2_a = _make_sub_occ("BottomSilkscreen~JMuF:2", 0.5, -2.0)
        bs_b2_b = _make_sub_occ("BottomSilkscreen~JMuF:3", 1.2, -2.4)
        bs_comp = _FakeComponent("BottomSilkscreen~JMuF", [bs_b1, bs_b2_a, bs_b2_b])
        bs_occ = _FakeOcc("BottomSilkscreen~JMuF:1", addin.mat_copy(addin.IDENT_MAT), component=bs_comp)
        bs_occ.boundingBox = _BBox(0.0, -3.0, 3.5, 4.5)

        r1_occ = _make_sub_occ("R1~0603:1", 1.0, 2.0)
        r2_occ = _make_sub_occ("R2~0603:1", 1.0, -2.2)

        host_comp = _FakeComponent("EasyEDA PCB Model~JMuF", [board_sub_occ, tc_occ, bs_occ, r1_occ, r2_occ])
        top_occ = _FakeOcc("EasyEDA PCB Model~JMuF:1", addin.mat_copy(addin.IDENT_MAT), component=host_comp)
        root_comp = _FakeComponent("Root", [top_occ])
        root_comp.allOccurrences = _FakeOccurrences([top_occ, board_sub_occ, tc_occ, bs_occ, r1_occ, r2_occ])
        direct_design = type("FakeDirect", (), {"isValid": True, "isParametric": False, "rootComponent": root_comp, "snapshots": None})()

        orig_l2m = addin._l2m
        orig_get_design = addin._get_design
        try:
            addin._l2m = _FakeMat  # type: ignore[assignment]
            addin._get_design = lambda: direct_design  # type: ignore[assignment]

            # Prune keeping ONLY board-1 -> board-2 substrate, R2, and ALL board-2 copper/silkscreen sub-occs removed!
            rem_occs, rem_bodies = addin._prune_board_to_regions(
                host_comp,
                top_occ,
                ["board-1"],
                regions,
                [
                    {"designator": "R1", "x": 10.0, "y": 20.0, "rotation": 0.0},
                    {"designator": "R2", "x": 10.0, "y": -22.0, "rotation": 0.0},
                ],
                design=direct_design,
            )
            self.assertEqual(rem_bodies, 1)
            self.assertTrue(b1_body.isValid and not b1_body.deleted)
            self.assertTrue(b2_body.deleted)
            self.assertTrue(r1_occ.isValid and not r1_occ.deleted)
            self.assertTrue(r2_occ.deleted)
            # Board-1 copper & silkscreen preserved; Board-2 copper & silkscreen deleted!
            self.assertFalse(tc_b1_a.deleted)
            self.assertFalse(tc_b1_b.deleted)
            self.assertTrue(tc_b2_a.deleted)
            self.assertTrue(tc_b2_b.deleted)
            self.assertFalse(bs_b1.deleted)
            self.assertTrue(bs_b2_a.deleted)
            self.assertTrue(bs_b2_b.deleted)
            # 1 comp (R2) + 2 TopCopper sub-occs + 2 BottomSilkscreen sub-occs = 5 occs deleted
            self.assertEqual(rem_occs, 5)

            # 3. Verify rigid locking of TopCopper & BottomSilkscreen in BOTH modes (Parametric design)
            param_design = type("FakeParam", (), {"isValid": True, "isParametric": True, "rootComponent": root_comp, "snapshots": None})()
            addin._get_design = lambda: param_design  # type: ignore[assignment]
            addin._board_occs = [top_occ]
            addin._known_component_designators = ["R1"]

            # Clean deleted items from fake lists before applying constraints
            tc_comp.occurrences = _FakeOccurrences([tc_b1_a, tc_b1_b])
            bs_comp.occurrences = _FakeOccurrences([bs_b1])
            host_comp.occurrences = _FakeOccurrences([board_sub_occ, tc_occ, bs_occ, r1_occ])
            root_comp.allOccurrences = _FakeOccurrences([top_occ, board_sub_occ, tc_occ, bs_occ, r1_occ])

            # Mode A: component_move -> TopCopper/BottomSilkscreen rigidly locked to Board + internal RigidGroup + grounded!
            res_cm = addin.set_interaction_mode("component_move", notify_client=False)
            self.assertTrue(res_cm["ok"])
            self.assertEqual(res_cm["rigidGroups"], 1)
            self.assertEqual(res_cm["fixedBoardParts"], 3)  # Board + TopCopper + BottomSilkscreen
            self.assertEqual(tc_comp.rigidGroups.count, 1)  # Internal layer RigidGroup for 2 traces
            self.assertTrue(tc_b1_a.isGrounded)
            self.assertTrue(bs_b1.isGrounded)
            self.assertTrue(tc_occ.isGrounded)
            self.assertTrue(bs_occ.isGrounded)

            # Simulate user accidentally shifting TopCopper container AND a nested copper trace -> guard snaps BOTH back!
            tc_orig = addin._m2l(tc_occ.transform2)
            sub_orig = addin._m2l(tc_b1_a.transform2)
            drifted_tc = addin.mat_copy(tc_orig)
            drifted_tc[0][3] += 2.5
            tc_occ.transform2 = _FakeMat(drifted_tc)
            drifted_sub = addin.mat_copy(sub_orig)
            drifted_sub[1][3] -= 1.8
            tc_b1_a.transform2 = _FakeMat(drifted_sub)

            snapped = addin._enforce_fixed_board_parts_locked(param_design)
            self.assertEqual(snapped, 2)
            self.assertFalse(addin.matrices_differ(addin._m2l(tc_occ.transform2), tc_orig))
            self.assertFalse(addin.matrices_differ(addin._m2l(tc_b1_a.transform2), sub_orig))

            # Mode B: board_move -> Board + TopCopper + BottomSilkscreen + R1 all locked in 1 RigidGroup,
            # internal layer children stay grounded to their layer container, moving Board carries copper/silkscreen!
            res_bm = addin.set_interaction_mode("board_move", notify_client=False)
            self.assertTrue(res_bm["ok"])
            self.assertEqual(res_bm["rigidGroups"], 1)
            self.assertFalse(board_sub_occ.isGrounded)
            self.assertFalse(tc_occ.isGrounded)
            self.assertTrue(tc_b1_a.isGrounded)  # still grounded to TopCopper container!

            move_m, _ = addin.compute_placement_matrix("z", 0.0, 0.0, 30.0, 25.0, -10.0, 5.0)
            board_sub_occ.transform2 = _FakeMat(move_m)
            self.assertTrue(addin._sync_board_rigid_carry())
            # TopCopper & BottomSilkscreen moved with exact same board world transform (zero relative drift)!
            tc_rel = addin.mat_mul(addin.mat_inv_rigid(move_m), addin._m2l(tc_occ.transform2))
            bs_rel = addin.mat_mul(addin.mat_inv_rigid(move_m), addin._m2l(bs_occ.transform2))
            self.assertFalse(addin.matrices_differ(tc_rel, addin.IDENT_MAT))
            self.assertFalse(addin.matrices_differ(bs_rel, addin.IDENT_MAT))
        finally:
            addin._get_design = orig_get_design  # type: ignore[assignment]
            addin._l2m = orig_l2m  # type: ignore[assignment]
            addin._board_occs.clear()
            addin._board_contexts.clear()


if __name__ == "__main__":
    unittest.main(verbosity=2)
