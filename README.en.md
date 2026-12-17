<div align="center">

<img src="./images/logo.png" alt="JLCEDA to Fusion 360 Logo" width="136" height="136" />

# EasyEDA Pro ⇄ Autodesk Fusion 360 MCAD Sync
### 嘉立创EDA ⇄ Fusion 360 机电协同

**Seamless, high-speed bidirectional ECAD–MCAD synchronization between PCB design and 3D mechanical assembly.**

<p>
  <a href="./README.md"><strong>简体中文</strong></a> ·
  <a href="./README.en.md"><strong>English</strong></a> ·
  <a href="./CHANGELOG.md"><strong>Changelog</strong></a>
</p>

<p>
  <img src="https://img.shields.io/badge/version-v1.0.0-1890FF?style=flat-square" alt="Version v1.0.0" />
  <img src="https://img.shields.io/badge/EasyEDA%20Pro-%5E3.2.0-3B6FF5?style=flat-square" alt="EasyEDA Pro ^3.2.0" />
  <img src="https://img.shields.io/badge/Autodesk%20Fusion-Add--In%20(Zero--Deps)-FF6B00?style=flat-square" alt="Autodesk Fusion Add-In" />
  <img src="https://img.shields.io/badge/license-MIT-22C55E?style=flat-square" alt="MIT License" />
  <img src="https://img.shields.io/badge/tests-24%2F24%20passing-10B981?style=flat-square" alt="Tests Passing" />
</p>

</div>

---

## ✨ Overview

**`jlceda-fusion360-mcad`** is an open-source, real-time ECAD–MCAD bridge designed for hardware and mechanical engineers working across **EasyEDA Pro (嘉立创EDA专业版)** and **Autodesk Fusion 360**.

It combines a full-featured **EasyEDA Pro Extension** with a **zero-dependency Autodesk Fusion 360 Python Add-In** communicating over local RFC 6455 WebSocket (`ws://127.0.0.1:8767`). Import complex multi-board PCBs (with optional vias, silkscreen, and copper traces) directly into parametric Fusion assemblies in seconds, move the entire PCB cleanly into enclosures, slide components along the PCB plane at any 3D tilt angle, and watch every placement update sync back in real time.

---

## 🚀 Key Features

- **⚡ 37× Faster Parametric STEP Import (Staged `.f3d` Relay)**
  - Transfers large STEP models via 512 KB sliding-window chunks (~30 MB/s on localhost).
  - Solves Fusion 360's notorious $O(N^2)$ slowdown when importing STEP directly into populated Parametric assemblies by staging translation & board pruning in a blank Direct-mode document, exporting a native `.f3d` archive, and inserting it cleanly back into your active assembly (**853 s → 23 s** on a 109-part, 733-occurrence parametric assembly).
- **📐 Topological Multi-Board Outline Detection & Recursive Layer Pruning**
  - Detects multiple closed PCB outlines (lines, arcs, polylines, panelized boards) inside a single PCB document so you can export only the board(s) you need.
  - Recursively prunes unselected boards' substrate bodies, components, and **nested `TopCopper`, `BottomCopper`, `TopSilkscreen`, `BottomSilkscreen`, and `Stiffener` sub-occurrences**.
- **🔒 Full PCB Geometry Export & Absolute Layer Rigid Locking**
  - Freely choose any combination of `Component Model`, `Via`, `Silkscreen`, and `Wire In Signal Layer` (plus 1-click Fast / Standard / Full presets).
  - Top/bottom copper layers and silkscreen are rigidly locked onto the PCB substrate in **both** interaction modes via nested `RigidGroup` hierarchies and continuous drift guards—they never detach or slide relative to the board.
- **🎯 Instant $O(1)$ Dual Interaction Modes with Zero Drift**
  - **Move Whole PCB (`board_move`)**: Blender-style parent–child rigidity. Freely drag, rotate, or add Fusion joints/constraints between the PCB and your enclosure while every component, trace, and silkscreen stays 100% locked relative to the Board.
  - **Edit Part Positions (`component_move`)**: Locks the Board substrate and lets you drag components freely while automatically snapping them onto the PCB plane (works at any 3D board orientation, even when bidirectional sync is OFF).
- **🔄 Real-Time Bidirectional Synchronization**
  - Optional **auto-enable bidirectional sync** immediately after 3D import completes.
  - Syncs component translation, rotation (properly preserving top/bottom-side flip), cross-probing selection highlights, and deletions between EasyEDA Pro and Fusion 360 with echo-loop suppression.
- **🖥️ Unified Dual-Side Control Panels & Diagnostic Export**
  - Integrated dark control panel in EasyEDA Pro + on-demand floating Fusion 360 control palette docked at the **bottom-right corner of the workspace** (toggled via the Fusion toolbar icon).
  - One-click combined diagnostic bundle (`.log`) export with scene tree snapshots, WebSocket wire traces, and stack traces.

---

## 🏗️ Architecture

```mermaid
flowchart LR
    subgraph EDA["EasyEDA Pro Extension (TypeScript)"]
        UI["Unified Control Panel\n(iframe/panel.html)"]
        DET["Board Outline Detector\n(board-outline-detector.ts)"]
        CTRL["Sync Controller & Chunker\n(sync-controller.ts / chunk-transfer.ts)"]
        UI <--> CTRL
        DET --> CTRL
    end

    CTRL <== "Local RFC 6455 WebSocket\nws://127.0.0.1:8767\n(512KB Sliding-Window Chunks + JSON Sync)" ==> WS

    subgraph FUSION["Autodesk Fusion 360 Add-In (Zero-Deps Python)"]
        WS["Built-in Async WS Server\n(Stdlib asyncio)"]
        MAIN["Main-Thread Dispatcher\n(CustomEvent + Queue)"]
        RELAY["Staged .f3d Relay &\nRecursive Layer Pruner"]
        GUARD["Dual-Mode Constraint Engine &\nParent-Child / Plane Guard"]
        PAL["Bottom-Right Floating Palette &\nToolbar Icon"]
        WS <--> MAIN
        MAIN --> RELAY
        MAIN --> GUARD
        MAIN <--> PAL
    end
```

---

## 📦 Quick Installation

> 💡 **Zero Third-Party Dependencies**: The Fusion 360 Add-In uses Python's standard library only (built-in RFC 6455 WebSocket server + self-contained embedded PNG toolbar icons). No `pip install` required!

### 1. Install the EasyEDA Pro Extension

1. Download `jlceda-fusion360-mcad_v1.0.0.eext` from [GitHub Releases](https://github.com/JAHSEHXKYLE/JLC-EDA-to-Fusion360/releases) (or build from source with `npm run build`).
2. In **EasyEDA Pro** (`^3.2.0`), open **Settings → Extensions → Extension Manager → Import** and select the `.eext` file.
3. Enable the extension and grant the **"External Interaction"** permission so it can connect to the local WebSocket bridge.
4. Open any PCB document and click **`Fusion360机电协同` → Open Control Panel** in the top menu bar.

### 2. Install the Autodesk Fusion 360 Add-In

1. Click **"Download Fusion Script"** inside the EasyEDA Pro panel to save `JlcEdaFusionMcad.py` (or copy the entire [`fusion360-addin/JlcEdaFusionMcad/`](./fusion360-addin/JlcEdaFusionMcad/) folder from this repo).
2. Place `JlcEdaFusionMcad/` into Fusion 360's AddIns directory:
   - **Windows**: `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\JlcEdaFusionMcad\`
   - **macOS**: `~/Library/Application Support/Autodesk/Autodesk Fusion 360/API/AddIns/JlcEdaFusionMcad/`
3. In Fusion 360, press **`Shift + S`** (**Utilities → Add-Ins → Scripts and Add-Ins**), switch to the **Add-Ins** tab, select `JlcEdaFusionMcad`, check **Run on Startup**, and click **Run**.
4. Click the new plugin icon on the Fusion ribbon (`Insert` / `Utilities` panel) to toggle the floating control palette at the bottom-right of your workspace.

---

## ⚡ Performance Benchmarks

Measured on a real dual-board 109-component PCB (~36–46 MB STEP) imported into a Parametric Fusion enclosure assembly containing 733 existing occurrences:

| Scenario | Direct `importToTarget2(STEP)` | Staged `.f3d` Relay (`v1.0.0`) | Speedup |
| :--- | :---: | :---: | :---: |
| Fast Preset (Board + 109 Parts, 36.5 MB STEP) | ~853 s (~14.2 min) | **~23.1 s** | **~37× faster** |
| Full Preset (+ Via + Silkscreen + Traces, 46.1 MB STEP) | Freeze / 20+ min | **~57.0 s** | **Reliable & fast** |
| Switch Interaction Mode (`board_move` ⇄ `component_move`) | Per-part joints (tens of sec) | **< 1.6 s ($O(1)$, zero drift)** | **Instant** |

---

## 🛠️ Development & Testing

```bash
# Install dev dependencies (Node.js >= 20.17.0)
npm install

# Type-check & lint
npx tsc --noEmit
npm run lint

# Compile & package EasyEDA Pro extension (.eext)
npm run build

# Run Python unit + live RFC 6455 WebSocket E2E test suite (24 tests)
python -B tests/test_mcad_sync.py
```

---

## 🤝 Acknowledgements

- Inspired by [easyeda/eext-mcad-integration-with-fusion360](https://github.com/easyeda/eext-mcad-integration-with-fusion360) and [easyeda/eext-board-outline-splitter](https://github.com/easyeda/eext-board-outline-splitter).
- Built with the [EasyEDA Pro Extension API](https://prodocs.lceda.cn/) and [Autodesk Fusion API](https://help.autodesk.com/view/fusion360/ENU/?guid=GUID-A92A4B10-3781-4925-94C6-47DA85A4F65A).

---

## 📄 License

Released under the [MIT License](./LICENSE). Issues and Pull Requests are welcome!

<div align="right">
<sub>Created by <strong>JAHSEHKYLE</strong></sub>
</div>
