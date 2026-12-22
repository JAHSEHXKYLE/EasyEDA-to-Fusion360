<div align="center">

<img src="./images/logo.png" alt="JLCEDA to Fusion 360 Logo" width="136" height="136" />

# 嘉立创EDA ⇄ Fusion 360 机电协同
### EasyEDA Pro ⇄ Autodesk Fusion 360 Real-Time MCAD Sync

**让 PCB 电子设计与 3D 结构装配无缝双向联动**<br />
*Real-time bidirectional ECAD–MCAD synchronization between EasyEDA Pro (嘉立创EDA专业版) and Autodesk Fusion 360.*

<p>
  <a href="./README.md"><strong>简体中文</strong></a> ·
  <a href="./README.en.md"><strong>English</strong></a> ·
  <a href="./CHANGELOG.md"><strong>更新日志 / Changelog</strong></a>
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

## ✨ 项目简介 / Overview

**嘉立创EDA ⇄ Fusion 360 机电协同 (`jlceda-fusion360-mcad`)** 是一套面向硬件工程师与结构工程师的开源 ECAD–MCAD 实时协同桥梁，由 **嘉立创EDA 专业版扩展** 与 **零第三方依赖的 Autodesk Fusion 360 Add-In 插件** 组成，通过本地高速 WebSocket (`ws://127.0.0.1:8767`) 实现秒级 3D PCB 导入、智能多板框识别裁剪、结构装配级刚性/平面约束与全向位姿同步。

> **English Summary:** `jlceda-fusion360-mcad` is an open-source, zero-dependency ECAD–MCAD bridge connecting **EasyEDA Pro** and **Autodesk Fusion 360** over local WebSocket. It delivers **37× faster** parametric STEP import via a staged `.f3d` relay, accurate multi-board outline detection and pruning (including nested copper traces & silkscreen), Blender-style parent–child whole-PCB motion, standalone PCB-plane component dragging, and live bidirectional move/rotate/cross-probe/delete synchronization. See the full [English README](./README.en.md).

---

## 🧪 首次试用：只导入，不开启双向同步 / First Run: Import Only

1. 从 [v1.0.0 Releases](https://github.com/JAHSEHXKYLE/JLC-EDA-to-Fusion360/releases/tag/v1.0.0) 下载同版本的 `.eext` 和 `JlcEdaFusionMcad_v1.0.0.zip`。按下方安装指南导入 EDA 扩展并授予「外部交互」权限。解压 ZIP 后，在 Fusion 的「脚本和附加模块」里点 **＋ → 从设备添加（Script or add-in from device）**，选择完整的 `JlcEdaFusionMcad` 文件夹，而不是单独的 `.py` 文件。选中附加模块并点击「运行」，首次试用无需开启开机运行。
2. 在嘉立创 EDA 打开一份测试 PCB 副本。可以用一块带两个安装孔和一个已有 3D 模型的接口的小板。确认双端已连接后，在导出设置里选 **「极速（仅板+元件）」** 和 **「新建 Fusion 文档」**，取消勾选 **「3D 导入完成后自动启用双向交互」**，然后点击 **「导出 3D 到 Fusion」**。
3. 在新建的 Fusion 文档里检查板框、安装孔和接口相对板边的位置。双向同步开启后，Fusion 中删除元件也可能回写到 EDA；如果要试双向操作，请在两端的测试文档里另行开启。

---

## 🚀 核心特性 / Key Features

| 模块 / Module | 核心能力 / Capabilities |
| :--- | :--- |
| **⚡ 极速 3D STEP 导入**<br>*Fast Staged `.f3d` Relay* | 滑动窗口 512 KB 分片上传（本地实测 ~30 MB/s）；针对 Fusion 参数化装配的 STEP 导入瓶颈独创 **空白文档极速解析 → 无时间线裁剪 → 原生 `.f3d` 插回** 中转引擎，大型装配导入速度提升最高 **37×**（由 ~14 分钟缩短至 ~23 秒）。 |
| **📐 精确多板框识别与按板导出**<br>*Multi-Board Outline Detection* | 内置拓扑闭合板框识别算法（支持直线、圆弧、多段线与复杂拼板轮廓），自由勾选导出单块或多块板；自动递归裁剪未选板框的基板实体、元件及**嵌套顶/底层铜皮与丝印子装配**。 |
| **🔒 全量要素与层间绝对刚性锁定**<br>*Full Geometry & Rigid Layer Lock* | 自由勾选导出 `元件 3D 模型`、`过孔 (Via)`、`丝印 (Silkscreen)`、`信号层导线 (Wire)`；顶/底层铜皮与丝印无论处于何种模式均通过多级刚性组与防漂移守护**完全锁死在 PCB 板上**，绝不相对板面错位。 |
| **🎯 双模式零漂移极速切换**<br>*Instant Dual Interaction Modes* | 双端控制弹窗一键 $O(1)$ 切换：<br>• **PCB 整体移动**：类似 Blender 父子级，Board 自由拖动/旋转或与外壳添加联接约束，全部元件与铜皮丝印保持相对位姿 100% 不变；<br>• **器件位置编辑**：锁定基板，元器件自由拖拽并自动贴合 PCB 平面（支持任意 3D 倾斜角度，即使未开启双向同步亦全程生效）。 |
| **🔄 实时双向交互**<br>*Real-Time Bidirectional Sync* | 3D 导入完成后可**自动启用双向交互**；支持嘉立创EDA ⇄ Fusion 360 元件移动、旋转（自动兼容顶/底层翻转）、交叉选中定位（Cross-Probe）与删除同步，零误回环。 |
| **🖥️ 双端专属控制面板 & 诊断**<br>*Unified UI & Diagnostics* | 嘉立创EDA 深色一体化弹窗 + Fusion 360 工作区右下角按需弹出悬浮面板（自带工具栏图标），实时显示双端版本号、连接状态与活动文档，支持一键导出双端联合诊断日志（`.log`）。 |

---

## 🏗️ 系统架构 / Architecture

```mermaid
flowchart LR
    subgraph EDA["嘉立创EDA 专业版 Extension (TypeScript)"]
        UI["一体化控制面板\n(iframe/panel.html)"]
        DET["多板框拓扑识别器\n(board-outline-detector.ts)"]
        CTRL["协同控制器 & 分片上传\n(sync-controller.ts / chunk-transfer.ts)"]
        UI <--> CTRL
        DET --> CTRL
    end

    CTRL <== "Local RFC 6455 WebSocket\nws://127.0.0.1:8767\n(512KB Sliding-Window Chunks + JSON Sync)" ==> WS

    subgraph FUSION["Autodesk Fusion 360 Add-In (Zero-Deps Python)"]
        WS["内置异步 WS 服务端\n(纯标准库 asyncio)"]
        MAIN["Fusion 主线程调度队列\n(CustomEvent + Queue)"]
        RELAY["Staged .f3d 极速中转 &\n递归多板框裁剪引擎"]
        GUARD["双模式约束引擎 &\n父子刚性/板面守护"]
        PAL["右下角悬浮控制面板 &\n工具栏图标"]
        WS <--> MAIN
        MAIN --> RELAY
        MAIN --> GUARD
        MAIN <--> PAL
    end
```

---

## 📦 快速安装指南 / Quick Installation

> 💡 **零额外依赖**：Fusion 360 端插件完全基于 Python 标准库实现（内置 RFC 6455 WebSocket 服务端与内嵌图标资源），无需安装 `pip` 或任何第三方库！

### 1. 安装嘉立创EDA 专业版扩展（EasyEDA Pro）

1. 前往本仓库 [Releases](https://github.com/JAHSEHXKYLE/JLC-EDA-to-Fusion360/releases) 下载最新发行包 `jlceda-fusion360-mcad_v1.0.0.eext`（或自行执行 `npm run build` 生成）；
2. 打开 **嘉立创EDA 专业版**（要求 `v3.2.0` 及以上），进入顶部菜单：**设置 → 扩展 → 扩展管理器 → 导入**，选择 `.eext` 文件完成安装；
3. 在扩展管理器中启用本扩展，并**务必勾选开启「外部交互」权限**（用于连接本地 WebSocket 服务）；
4. 打开任意 PCB 文档，点击顶部菜单栏 **`Fusion360机电协同 → 打开协同控制面板...`** 即可打开主控面板。

### 2. 安装 Autodesk Fusion 360 配套插件（Add-In）

1. 打开嘉立创EDA 中的插件控制面板，点击顶部 **「下载脚本」** 保存 `JlcEdaFusionMcad.py`（或直接复制本仓库 [`fusion360-addin/JlcEdaFusionMcad/`](./fusion360-addin/JlcEdaFusionMcad/) 整个目录）；
2. 将 `JlcEdaFusionMcad` 文件夹放入 Fusion 360 附加模块目录：
   - **Windows**: `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\JlcEdaFusionMcad\`
   - **macOS**: `~/Library/Application Support/Autodesk/Autodesk Fusion 360/API/AddIns/JlcEdaFusionMcad/`
3. 在 Fusion 360 中按 **`Shift + S`**（或进入 **实用程序 → 附加模块 → 脚本和附加模块**），切换至 **「附加模块」** 选项卡，选中 `JlcEdaFusionMcad` → 勾选 **「在启动时运行」** → 点击 **「运行」**；
4. 运行后，Fusion 360 顶部工具栏（`插入` / `实用程序` 面板）将出现插件图标，点击图标即可在**工作区右下角**弹出或隐藏 Fusion 协同面板。

---

## 🧭 标准使用流程 / Recommended Workflow

1. **连接确认**：同时打开嘉立创EDA（PCB 界面）与 Fusion 360（目标装配或新建设计），打开 EDA 控制面板会自动探测并显示 **「已连接」** 与双端 `v1.0.0` 版本号。
2. **选择导出内容与板框**：
   - 推荐日常结构配合使用 **「极速（仅板+元件）」**（数秒完成）；需要核对走线与丝印干涉时可切换 **「标准」** 或 **「全量」**；
   - 若单张 PCB 文件内包含多块独立板子，勾选 **「按识别到的板框选择导出」** → 点击 **「重新识别板框」**，仅勾选需要导入的板框即可。
3. **一键导入并自动双向协同**：勾选 **「3D 导入完成后自动启用双向交互」**，点击 **「导出 3D 到 Fusion」**。导入完成后自动建立全部元件位号映射并开启双向监听。
4. **在 Fusion 360 中自由装配与改位**：
   - 需要调整 PCB 相对外壳的整体空间位置/角度/加联接约束 → 切换至 **「PCB 整体移动」**；
   - 需要微调按键、接口、LED、安装孔周边元器件位置 → 切换至 **「器件位置编辑」**，拖拽元器件自动贴合 PCB 平面并实时回写至嘉立创EDA！

---

## ⚡ 实测性能表现 / Performance Benchmarks

在真实双板框 109 元件复杂 PCB（~36–46 MB STEP，目标 Fusion 参数化外壳总装配已含 733 个实例）上的实测耗时对比：

| 场景 / Scenario | 传统直接导入 (`importToTarget2`) | 本插件 `Staged .f3d Relay` | 提速幅度 / Speedup |
| :--- | :---: | :---: | :---: |
| 极速模式（Board + 109 元件，36.5 MB STEP） | ~853 s (~14.2 min) | **~23.1 s** | **~37× 提速** |
| 全量模式（含过孔+丝印+信号层走线，46.1 MB STEP） | 易卡死 / 20+ min | **~57.0 s** | **大幅提速且稳定** |
| 双模式切换（PCB 整体移动 ⇄ 器件位置编辑） | 逐元件创建平面副（数十秒） | **< 1.6 s（$O(1)$ 零漂移）** | **瞬时切换** |

---

## 🛠️ 开发者构建与测试 / Development & Testing

### 环境要求 / Prerequisites
- **Node.js** `>= 20.17.0`
- **Python** `>= 3.10`（仅用于运行 Fusion 插件单元测试与本地 WebSocket 端到端测试）

### 常用命令 / Commands

```bash
# 1. 安装依赖 / Install dependencies
npm install

# 2. TypeScript 类型检查与 ESLint 规范检查 / Typecheck & Lint
npx tsc --noEmit
npm run lint

# 3. 编译并打包 .eext 扩展 / Compile & package .eext
npm run build
# 输出产物 / Output: build/dist/jlceda-fusion360-mcad_v1.0.0.eext

# 4. 运行 Python 24 项单元测试与实时 RFC 6455 WebSocket 端到端测试 / Run Python unit & E2E tests
python -B tests/test_mcad_sync.py
```

### 目录结构 / Project Structure

```text
.
├── extension.json                      # 嘉立创EDA 专业版扩展清单 (v1.0.0)
├── images/                             # 双品牌融合矢量 Logo (logo.png / logo.svg)
├── iframe/
│   └── panel.html                      # 嘉立创EDA 深色一体化控制面板 UI
├── locales/                            # 中英文双语国际化文案 (zh-Hans / en)
├── src/
│   ├── index.ts                        # 扩展入口与顶部菜单绑定
│   ├── sync-controller.ts              # 双向同步状态机、WebSocket 客户端与诊断导出
│   ├── board-outline-detector.ts       # 多板框闭合轮廓拓扑识别算法
│   ├── chunk-transfer.ts               # 512 KB 滑动窗口分片传输器
│   ├── config.ts                       # 持久化配置管理与校验
│   └── types.ts                        # 协议与配置类型定义
├── fusion360-addin/
│   └── JlcEdaFusionMcad/
│       ├── JlcEdaFusionMcad.py         # Fusion 360 零依赖 Add-In（内置 WS/约束/中转/弹窗）
│       ├── JlcEdaFusionMcad.manifest   # Fusion 360 Add-In 清单
│       └── resources/                  # 16/32/64px 浅色与深色工具栏图标
└── tests/
    └── test_mcad_sync.py               # 24 项几何数学、多板裁剪、刚性锁定与 WS E2E 测试
```

---

## 🤝 致谢与参考 / Acknowledgements

- 架构灵感参考了官方扩展项目 [easyeda/eext-mcad-integration-with-fusion360](https://github.com/easyeda/eext-mcad-integration-with-fusion360) 与多板框轮廓拆分思路 [easyeda/eext-board-outline-splitter](https://github.com/easyeda/eext-board-outline-splitter)；
- 基于 [嘉立创EDA 专业版扩展 API](https://prodocs.lceda.cn/) 与 [Autodesk Fusion API](https://help.autodesk.com/view/fusion360/ENU/?guid=GUID-A92A4B10-3781-4925-94C6-47DA85A4F65A) 构建。

---

## 📄 开源协议 / License

本项目采用 [MIT License](./LICENSE) 开源发布。欢迎提交 Issue 或 Pull Request 共同完善！

<div align="right">
<sub>Created by <strong>JAHSEHKYLE</strong></sub>
</div>
