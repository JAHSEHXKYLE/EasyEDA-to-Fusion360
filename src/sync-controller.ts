import type { BoardOutlineScanResult } from './board-outline-detector';
import type {
	DetectedBoardRegion,
	EdaComponentPose,
	ExportAttemptReport,
	FusionLogsReply,
	FusionSyncOptions,
	MappedComponentEntry,
	PanelActionMessage,
	PanelMode,
	RuntimeStateSnapshot,
	SyncLogEntry,
	WireBoardRegion,
	WsTraceEntry,
} from './types';
import extensionConfig from '../extension.json' with { type: 'json' };
import fusionAddinScript from '../fusion360-addin/JlcEdaFusionMcad/JlcEdaFusionMcad.py';
import { scanCurrentPcbBoardOutlines } from './board-outline-detector';
import { readBlobAsArrayBuffer, sanitizeStepFilename, sendStepFileChunked } from './chunk-transfer';
import { buildWsAddress, loadOptions, saveOptions, toWireOptions } from './config';
import {
	BIDI_MOUSE_LISTENER_ID,
	BIDI_PRIMITIVE_LISTENER_ID,
	BUS_TOPIC_PANEL_ACTION,
	BUS_TOPIC_STATE_PUSH,
	MAX_LOGS,
	MAX_WS_TRACE,
	MIL_TO_MM,
	MM_TO_MIL,
	PANEL_IFRAME_ID,
	RPC_TOPIC_GET_STATE,
	STORAGE_KEY_ACTIVE_OWNER,
	STORAGE_KEY_BIDIRECTIONAL,
	STORAGE_KEY_LAST_ACTION_ID,
	STORAGE_KEY_PANEL_MODE,
	STORAGE_KEY_PANEL_NONCE,
} from './types';

const SUPPRESS_WINDOW_MS = 1200;
const WS_CONNECT_TIMEOUT_MS = 6000;
const WS_PROBE_TIMEOUT_MS = 2200;
const WS_HEARTBEAT_INTERVAL_MS = 20000;
const WS_HEARTBEAT_STALE_MS = 75000;
const PANEL_LOG_PREVIEW_LIMIT = 150;
const TOAST_SAME_COOLDOWN_MS = 4000;
const TOAST_ERROR_COOLDOWN_MS = 2500;
const EDA_MOVE_DEBOUNCE_MS = 80;

function nowTimeString(d: Date = new Date()): string {
	const hh = String(d.getHours()).padStart(2, '0');
	const mm = String(d.getMinutes()).padStart(2, '0');
	const ss = String(d.getSeconds()).padStart(2, '0');
	return `${hh}:${mm}:${ss}`;
}

function formatFilenameTimestamp(d: Date = new Date()): string {
	const yyyy = d.getFullYear();
	const mo = String(d.getMonth() + 1).padStart(2, '0');
	const dd = String(d.getDate()).padStart(2, '0');
	const hh = String(d.getHours()).padStart(2, '0');
	const mm = String(d.getMinutes()).padStart(2, '0');
	const ss = String(d.getSeconds()).padStart(2, '0');
	return `${yyyy}${mo}${dd}-${hh}${mm}${ss}`;
}

function toastLevel(level: 'info' | 'success' | 'warn' | 'error'): ESYS_ToastMessageType {
	return level as ESYS_ToastMessageType;
}

function formatError(err: unknown): string {
	if (err instanceof Error) {
		return err.message;
	}
	if (typeof err === 'string') {
		return err;
	}
	try {
		return JSON.stringify(err);
	}
	catch {
		return String(err);
	}
}

function formatErrorDetail(err: unknown): string | undefined {
	if (err instanceof Error) {
		const stack = err.stack ? String(err.stack).trim() : '';
		return stack || `${err.name}: ${err.message}`;
	}
	if (err && typeof err === 'object') {
		try {
			return JSON.stringify(err, null, 2);
		}
		catch {
			return String(err);
		}
	}
	return undefined;
}

function summarizeWsPayload(payload: Record<string, unknown>): string {
	const type = String(payload.type ?? '');
	if (type === 'file_upload_chunk') {
		const dataStr = typeof payload.data === 'string' ? payload.data : '';
		return JSON.stringify({
			type,
			sessionId: payload.sessionId,
			index: payload.index,
			base64Len: dataStr.length,
		});
	}
	if (type === 'fusion_logs') {
		const lines = Array.isArray(payload.lines) ? payload.lines : [];
		return JSON.stringify({
			type,
			requestId: payload.requestId,
			lines: lines.length,
			totalLines: payload.totalLines,
			truncated: payload.truncated,
			hasDiagnostics: Boolean(payload.diagnostics),
		});
	}
	const compact: Record<string, unknown> = {};
	for (const [k, v] of Object.entries(payload)) {
		if (Array.isArray(v) && v.length > 8) {
			compact[k] = { _len: v.length, _sample: v.slice(0, 5) };
		}
		else if (typeof v === 'string' && v.length > 400) {
			compact[k] = `${v.slice(0, 400)}...<len=${v.length}>`;
		}
		else {
			compact[k] = v;
		}
	}
	try {
		return JSON.stringify(compact);
	}
	catch {
		return String(type);
	}
}

function createNonce(): string {
	return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

class FusionMcadSyncController {
	private readonly instanceId = createNonce();
	private initialized = false;
	private options: FusionSyncOptions = loadOptions();

	private wsGeneration = 0;
	private activeWsId = '';
	private activeWsAddress = '';
	private wsConnected = false;
	private connectInFlight: Promise<boolean> | null = null;
	private lastWsActivityAt = 0;
	private heartbeatTimer: ReturnType<typeof setInterval> | null = null;
	private pendingLogRequests = new Map<
		string,
		{
			resolve: (reply: FusionLogsReply | null) => void;
			timer: ReturnType<typeof setTimeout>;
		}
	>();

	private isExporting = false;
	private exportCancelled = false;
	private bidirectionalActive = false;
	private autoEnableBidiOnCurrentExport = false;
	private activeUploadSessionId: string | null = null;
	private uploadProgressPct = 0;
	private uploadStage = '';
	private ackedUploadChunks = 0;
	private uploadWindowWake: (() => void) | null = null;
	private lastProgressPushAt = 0;
	private get3dTickerTimer: ReturnType<typeof setInterval> | null = null;

	private fusionVersion = '';
	private fusionAddinVersion = '';
	private fusionActiveDocument = '';
	private fusionDesignType = '';
	private constraintSummary = '';
	private detectedBoards: Array<DetectedBoardRegion> = [];
	private lastOutlineScanDebug: Pick<BoardOutlineScanResult, 'yCoordMode' | 'rawCounts' | 'polylineDebug'> | null = null;
	private lastError = '';
	private lastErrorStack = '';
	private lastExportReport: ExportAttemptReport | null = null;
	private exportStartedPerfMs = 0;
	private importStartedPerfMs = 0;

	private designatorToPrimitiveId = new Map<string, string>();
	private primitiveIdToDesignator = new Map<string, string>();
	private fusionNameToDesignator = new Map<string, string>();

	private suppressedMoveUntil = new Map<string, number>();
	private suppressedDeleteUntil = new Map<string, number>();
	private suppressedProbeUntil = new Map<string, number>();
	private pendingMoveTimers = new Map<string, ReturnType<typeof setTimeout>>();
	private pushMoveSeq = new Map<string, number>();
	private handledActionIds = new Set<string>();
	private toastCooldownMap = new Map<string, number>();
	private lastErrorToastAt = 0;

	private logSeq = 0;
	private logs: Array<SyncLogEntry> = [];
	private wsTraceSeq = 0;
	private wsTrace: Array<WsTraceEntry> = [];
	private lastImportProgressLogSec = -1;
	private lastImportProgressStage = '';

	private claimOwnership(): void {
		try {
			void eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_ACTIVE_OWNER, this.instanceId);
		}
		catch {
			// Ignore storage errors
		}
	}

	private isActiveOwner(): boolean {
		try {
			const owner = eda.sys_Storage.getExtensionUserConfig(STORAGE_KEY_ACTIVE_OWNER);
			return !owner || owner === this.instanceId;
		}
		catch {
			return true;
		}
	}

	private retireIfSuperseded(): boolean {
		if (this.isActiveOwner()) {
			return false;
		}
		this.stopHeartbeat();
		this.clearPendingMoveTimers();
		if (this.activeWsId) {
			this.closeCurrentSocket('Superseded by newer extension instance');
		}
		return true;
	}

	private clearPendingMoveTimers(): void {
		for (const timer of this.pendingMoveTimers.values()) {
			clearTimeout(timer);
		}
		this.pendingMoveTimers.clear();
	}

	public init(): void {
		if (this.initialized) {
			return;
		}
		this.initialized = true;
		this.options = loadOptions();
		this.setBidirectionalFlag(false);
		this.registerPanelBridge();
		this.installGlobalErrorCapture();
		this.addLog(
			'info',
			`扩展已初始化 (v${extensionConfig.version})，默认目标 ${buildWsAddress(this.options)}，导出要素=[${this.options.exportElements.join(', ') || '仅板框'}]，模式=${this.options.modelMode}`,
		);
	}

	private logExportTimingBreakdown(statusLabel: string): void {
		const rep = this.lastExportReport;
		if (!rep) {
			return;
		}
		const tm = rep.timingsMs;
		const total = Math.max(1, tm.total ?? (Date.now() - this.exportStartedPerfMs));
		const fmt = (ms?: number): string => {
			if (ms === undefined) {
				return '-';
			}
			const pct = ((ms / total) * 100).toFixed(1);
			return `${(ms / 1000).toFixed(2)}s (${ms}ms, ${pct}%)`;
		};
		const sizeText = rep.stepBytes !== undefined
			? `${rep.stepBytes}B (${(rep.stepBytes / 1024).toFixed(1)}KB / ${(rep.stepBytes / 1048576).toFixed(2)}MB)`
			: '-';
		const summary = [
			`[EXPORT SUMMARY - ${statusLabel}] file=${rep.filename || '-'} size=${sizeText} chunks=${rep.totalChunks ?? '-'}`,
			`  elements=[${(rep.elementList || []).join(', ') || 'Board Only'}] modelMode=${rep.modelMode || '-'} boards=${rep.selectedBoards ?? 0}/${rep.totalBoards ?? 0} comps=${rep.componentCount ?? 0}`,
			`  timings: scan=${fmt(tm.scanOutlines)} | get3DFile=${fmt(tm.get3DFile)} | readBuf=${fmt(tm.readBuffer)} | upload=${fmt(tm.uploadChunks)} | fusionImport=${fmt(tm.fusionImport)} | TOTAL=${(total / 1000).toFixed(2)}s`,
		].join('\n');
		this.addLog(statusLabel === 'SUCCESS' ? 'success' : 'warn', summary);
	}

	private installGlobalErrorCapture(): void {
		try {
			const g = globalThis as unknown as {
				addEventListener?: (name: string, fn: (ev: unknown) => void) => void;
			};
			if (typeof g.addEventListener !== 'function') {
				return;
			}
			g.addEventListener('error', (ev: unknown) => {
				const errObj = (ev as { error?: unknown; message?: string })?.error ?? ev;
				const msg = (ev as { message?: string })?.message || formatError(errObj);
				this.addLog('error', `未捕获运行时异常：${msg}`, formatErrorDetail(errObj));
			});
			g.addEventListener('unhandledrejection', (ev: unknown) => {
				const reason = (ev as { reason?: unknown })?.reason ?? ev;
				this.addLog('error', `未处理 Promise 拒绝：${formatError(reason)}`, formatErrorDetail(reason));
			});
		}
		catch {
			// Ignore if runtime does not support global error listeners
		}
	}

	private recordWsTrace(direction: WsTraceEntry['direction'], payload: Record<string, unknown>): void {
		const msgType = String(payload.type ?? 'unknown');
		// Deduplicate consecutive routine heartbeat pings/pongs so wire buffer stays focused on real traffic
		if (msgType === 'ping' || msgType === 'pong') {
			const prev = this.wsTrace[this.wsTrace.length - 1];
			if (prev && prev.direction === direction && prev.msgType === msgType) {
				prev.timestampIso = new Date().toISOString();
				prev.summary = summarizeWsPayload(payload);
				return;
			}
		}
		this.wsTraceSeq += 1;
		this.wsTrace.push({
			seq: this.wsTraceSeq,
			timestampIso: new Date().toISOString(),
			direction,
			msgType,
			summary: summarizeWsPayload(payload),
		});
		if (this.wsTrace.length > MAX_WS_TRACE) {
			this.wsTrace.splice(0, this.wsTrace.length - MAX_WS_TRACE);
		}
	}

	public getStateSnapshot(): RuntimeStateSnapshot {
		return {
			version: extensionConfig.version,
			wsConnected: this.wsConnected,
			wsAddress: buildWsAddress(this.options),
			bidirectional: this.isBidirectionalEnabled(),
			isExporting: this.isExporting,
			uploadProgressPct: this.uploadProgressPct,
			uploadStage: this.uploadStage,
			mappedCount: this.fusionNameToDesignator.size,
			totalComponentCount: this.designatorToPrimitiveId.size,
			fusionVersion: this.fusionVersion,
			fusionAddinVersion: this.fusionAddinVersion,
			fusionActiveDocument: this.fusionActiveDocument,
			fusionDesignType: this.fusionDesignType,
			constraintSummary: this.constraintSummary,
			detectedBoards: this.detectedBoards.map(b => ({
				...b,
				polygon: b.polygon.map(([x, y]) => [x, y] as [number, number]),
				designators: [...b.designators],
			})),
			totalLogCount: this.logs.length,
			lastError: this.lastError,
			options: {
				...this.options,
				exportElements: [...this.options.exportElements],
				selectedBoardIds: [...this.options.selectedBoardIds],
			},
			logs: this.logs.slice(0, PANEL_LOG_PREVIEW_LIMIT),
		};
	}

	private pushStateToPanel(): void {
		try {
			eda.sys_MessageBus.publish(BUS_TOPIC_STATE_PUSH, this.getStateSnapshot());
		}
		catch {
			// Panel may not be open yet
		}
	}

	private addLog(level: SyncLogEntry['level'], message: string, detail?: string): void {
		const now = new Date();
		this.logSeq += 1;
		this.logs.unshift({
			id: this.logSeq,
			time: nowTimeString(now),
			timestampIso: now.toISOString(),
			level,
			message,
			detail,
		});
		if (this.logs.length > MAX_LOGS) {
			this.logs.length = MAX_LOGS;
		}
		if (level === 'error') {
			this.lastError = message;
			if (detail) {
				this.lastErrorStack = detail;
			}
			console.error(`[JlcEdaMcad] ${message}`, detail || '');
		}
		else if (level === 'warn') {
			console.warn(`[JlcEdaMcad] ${message}`);
		}
		else {
			console.log(`[JlcEdaMcad] ${message}`);
		}
		this.pushStateToPanel();
	}

	private showToast(key: string, level: 'info' | 'success' | 'warn' | 'error', ...args: Array<string>): void {
		if (!this.isActiveOwner()) {
			return;
		}
		const text = eda.sys_I18n.text(key, undefined, undefined, ...args);
		const now = Date.now();
		const sig = `${level}:${text}`;
		const lastSame = this.toastCooldownMap.get(sig) ?? 0;
		if (now - lastSame < TOAST_SAME_COOLDOWN_MS) {
			return;
		}
		if (level === 'error' && now - this.lastErrorToastAt < TOAST_ERROR_COOLDOWN_MS) {
			return;
		}
		this.toastCooldownMap.set(sig, now);
		if (this.toastCooldownMap.size > 40) {
			this.toastCooldownMap.clear();
		}
		if (level === 'error') {
			this.lastErrorToastAt = now;
		}
		eda.sys_Message.showToastMessage(text, toastLevel(level));
	}

	private isBidirectionalEnabled(): boolean {
		return this.bidirectionalActive;
	}

	private setBidirectionalFlag(enabled: boolean): void {
		this.bidirectionalActive = enabled;
		try {
			void eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_BIDIRECTIONAL, enabled);
		}
		catch {
			// Ignore storage errors during startup
		}
	}

	private isSuppressed(map: Map<string, number>, designator: string): boolean {
		const until = map.get(designator);
		if (!until) {
			return false;
		}
		if (Date.now() <= until) {
			return true;
		}
		map.delete(designator);
		return false;
	}

	private async collectCurrentDesignators(): Promise<Array<string>> {
		try {
			const comps = await eda.pcb_PrimitiveComponent.getAll();
			const out: Array<string> = [];
			for (const comp of comps) {
				const d = comp.getState_Designator();
				if (d && !out.includes(d)) {
					out.push(d);
				}
			}
			return out;
		}
		catch {
			return [...this.designatorToPrimitiveId.keys()];
		}
	}

	public async scanBoardOutlines(silent = false): Promise<Array<DetectedBoardRegion>> {
		this.init();
		try {
			const result = await scanCurrentPcbBoardOutlines();
			const { regions } = result;
			this.detectedBoards = regions;
			this.lastOutlineScanDebug = {
				yCoordMode: result.yCoordMode,
				rawCounts: result.rawCounts,
				polylineDebug: result.polylineDebug,
			};
			const allIds = regions.map(r => r.id);
			const validSelected = this.options.selectedBoardIds.filter(id => allIds.includes(id));
			if (allIds.length > 0 && validSelected.length === 0) {
				this.options = await saveOptions({ selectedBoardIds: allIds });
			}
			if (!silent) {
				this.showToast('ToastOutlinesScanned', regions.length > 0 ? 'success' : 'warn', String(regions.length));
			}
			this.addLog(
				'info',
				`板框识别完成 (${result.yCoordMode})：发现 ${regions.length} 个独立 PCB 板框${regions.length > 0 ? ` (${regions.map(r => `${r.label}: ${r.widthMm}×${r.heightMm}mm, ${r.componentCount}元件`).join('；')})` : ''}`,
			);
			return regions;
		}
		catch (err) {
			this.addLog('warn', `识别 PCB 板框失败：${formatError(err)}`, formatErrorDetail(err));
			return [];
		}
	}

	private registerPanelBridge(): void {
		eda.sys_MessageBus.rpcService(RPC_TOPIC_GET_STATE, () => this.getStateSnapshot());

		eda.sys_MessageBus.subscribe(BUS_TOPIC_PANEL_ACTION, (raw: unknown) => {
			void this.handlePanelAction(raw as PanelActionMessage | null);
		});
	}

	private async handlePanelAction(msg: PanelActionMessage | null): Promise<void> {
		if (!msg || !msg.action) {
			return;
		}
		// EasyEDA Pro may host multiple extension script instances simultaneously.
		// Only the active owner instance handles panel actions and each actionId is consumed at most once.
		if (this.retireIfSuperseded()) {
			return;
		}
		if (msg.actionId) {
			if (this.handledActionIds.has(msg.actionId)) {
				return;
			}
			const lastHandled = eda.sys_Storage.getExtensionUserConfig(STORAGE_KEY_LAST_ACTION_ID);
			if (lastHandled === msg.actionId) {
				return;
			}
			this.handledActionIds.add(msg.actionId);
			if (this.handledActionIds.size > 100) {
				this.handledActionIds.clear();
			}
			await eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_LAST_ACTION_ID, msg.actionId);
		}
		if (msg.nonce) {
			const expectedNonce = eda.sys_Storage.getExtensionUserConfig(STORAGE_KEY_PANEL_NONCE);
			if (expectedNonce && msg.nonce !== expectedNonce) {
				return;
			}
			if (msg.closeAfter && (msg.action === 'export' || msg.action === 'save' || msg.action === 'cancel')) {
				await eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_PANEL_NONCE, '');
			}
		}

		if (msg.action === 'cancel') {
			return;
		}

		if (msg.options) {
			const prevAddr = buildWsAddress(this.options);
			this.options = await saveOptions(msg.options);
			const nextAddr = buildWsAddress(this.options);
			if (prevAddr !== nextAddr && this.wsConnected) {
				this.addLog('info', `WebSocket 地址已变更：${prevAddr} -> ${nextAddr}，正在重新连接...`);
				this.disconnect(true);
				await this.connect(true).catch(() => undefined);
			}
		}

		switch (msg.action) {
			case 'scan_outlines':
				await this.scanBoardOutlines(false);
				break;
			case 'save_silent':
				this.pushStateToPanel();
				break;
			case 'save': {
				if (this.wsConnected) {
					const designators = await this.collectCurrentDesignators();
					this.sendJson({
						type: 'set_options',
						options: toWireOptions(this.options),
						componentDesignators: designators,
					});
					this.showToast('ToastOptionsApplied', 'success');
				}
				this.addLog(
					'info',
					`配置已保存 (对象: ${this.options.exportElements.join(', ') || '仅板框'}, 按板框: ${this.options.exportByOutline}, 约束: ${this.options.constraintMode})`,
				);
				this.pushStateToPanel();
				break;
			}
			case 'apply_constraints': {
				if (!this.wsConnected) {
					const ok = await this.connect(true, WS_PROBE_TIMEOUT_MS);
					if (!ok) {
						this.addLog('info', `约束模式已保存为 ${this.options.constraintMode}（Fusion 360 未连接，将在下次导出或连接后生效）`);
						this.pushStateToPanel();
						return;
					}
				}
				const designators = await this.collectCurrentDesignators();
				this.sendJson({
					type: 'apply_constraints',
					options: toWireOptions(this.options),
					componentDesignators: designators,
				});
				this.addLog('info', `已请求 Fusion 360 切换几何约束为：${this.options.constraintMode}`);
				this.pushStateToPanel();
				break;
			}
			case 'export_logs':
				await this.exportDiagnosticLogs();
				break;
			case 'export':
				await this.doExportPcb(Boolean(msg.options));
				break;
			case 'connect':
				await this.connect(false);
				break;
			case 'disconnect':
				this.disconnect(false);
				break;
			case 'enable_bidi':
				await this.enableBidirectional();
				break;
			case 'disable_bidi':
				this.disableBidirectional(false);
				break;
			case 'download_script':
				await this.downloadFusionScript();
				break;
			case 'about':
				this.showAbout();
				break;
			case 'ping':
				if (this.wsConnected) {
					this.sendJson({ type: 'ping' });
				}
				else {
					await this.connect(false);
				}
				break;
			case 'clear_logs':
				this.logs = [];
				this.lastError = '';
				this.lastErrorStack = '';
				this.pushStateToPanel();
				break;
			case 'cancel_export':
				this.cancelExport();
				break;
		}
	}

	// ==================== Panel Management ====================
	public async openPanel(mode: PanelMode): Promise<void> {
		this.init();
		this.claimOwnership();
		this.options = loadOptions();

		const nonce = createNonce();
		await eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_PANEL_MODE, mode);
		await eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_PANEL_NONCE, nonce);

		const titleKey = mode === 'panel' ? 'PanelTitle' : 'SettingsTitle';
		const height = mode === 'panel' ? 760 : 720;
		await eda.sys_IFrame.openIFrame('/iframe/panel.html', 610, height, PANEL_IFRAME_ID, {
			title: `${eda.sys_I18n.text(titleKey)} v${extensionConfig.version}`,
			minimizeButton: true,
			maximizeButton: false,
			grayscaleMask: false,
		});
		this.pushStateToPanel();

		// Scan board outlines & probe Fusion 360 asynchronously after opening so the popup always appears instantaneously
		void this.isPcbDocumentActiveSilent().then((isPcb) => {
			if (isPcb) {
				void this.scanBoardOutlines(true);
			}
		});

		if (!this.wsConnected) {
			void this.connect(true, WS_PROBE_TIMEOUT_MS);
		}
		else {
			this.sendJson({ type: 'ping' });
		}
	}

	// ==================== WebSocket Connection ====================
	private startHeartbeat(): void {
		this.stopHeartbeat();
		this.heartbeatTimer = setInterval(() => {
			if (this.retireIfSuperseded()) {
				return;
			}
			if (!this.wsConnected || !this.activeWsId) {
				this.stopHeartbeat();
				return;
			}
			if (this.isExporting) {
				return;
			}
			if (this.lastWsActivityAt > 0 && Date.now() - this.lastWsActivityAt > WS_HEARTBEAT_STALE_MS) {
				this.addLog('warn', 'WebSocket 心跳超时，检测到 Fusion 360 服务已离线');
				if (this.isBidirectionalEnabled()) {
					this.disableBidirectional(true);
				}
				this.closeCurrentSocket('Heartbeat timeout');
				this.pushStateToPanel();
				return;
			}
			this.sendJson({ type: 'ping' });
		}, WS_HEARTBEAT_INTERVAL_MS);
	}

	private stopHeartbeat(): void {
		if (this.heartbeatTimer !== null) {
			clearInterval(this.heartbeatTimer);
			this.heartbeatTimer = null;
		}
	}

	private settlePendingLogRequestsNull(): void {
		for (const pending of this.pendingLogRequests.values()) {
			clearTimeout(pending.timer);
			pending.resolve(null);
		}
		this.pendingLogRequests.clear();
	}

	public async connect(silent = false, timeoutMs = WS_CONNECT_TIMEOUT_MS): Promise<boolean> {
		this.init();
		if (!silent) {
			this.claimOwnership();
		}
		else if (this.retireIfSuperseded()) {
			return false;
		}
		if (this.connectInFlight) {
			return await this.connectInFlight;
		}

		this.options = loadOptions();
		const targetAddress = buildWsAddress(this.options);

		if (this.wsConnected && this.activeWsAddress === targetAddress) {
			if (!silent) {
				this.showToast('ToastAlreadyConnected', 'info');
			}
			this.sendJson({ type: 'ping' });
			return true;
		}

		if (this.activeWsId) {
			this.closeCurrentSocket('Reconnecting to new endpoint');
		}

		if (!silent) {
			this.showToast('ToastConnecting', 'info');
		}
		this.addLog('info', `${silent ? '自动探测' : '正在连接'} ${targetAddress} ...`);

		this.wsGeneration += 1;
		const wsId = `jlceda-fusion360-mcad-ws-${this.instanceId}-${this.wsGeneration}`;
		this.activeWsId = wsId;
		this.activeWsAddress = targetAddress;

		const promise = new Promise<boolean>((resolve) => {
			let settled = false;
			const timer = setTimeout(() => {
				if (!settled) {
					settled = true;
					if (this.activeWsId === wsId) {
						this.closeCurrentSocket('Connect timeout');
					}
					else {
						this.wsConnected = false;
					}
					const errMsg = `连接超时 (${targetAddress})，请确认 Fusion 360 插件已运行且扩展已开启「外部交互」权限`;
					if (silent) {
						this.addLog('info', `未检测到本地 Fusion 360 服务 (${targetAddress})，启动 Fusion 插件后可随时点击连接或直接导出`);
					}
					else {
						this.addLog('error', errMsg);
						this.showToast('ToastConnectFailed', 'error', errMsg);
					}
					this.pushStateToPanel();
					resolve(false);
				}
			}, timeoutMs);

			try {
				eda.sys_WebSocket.register(
					wsId,
					targetAddress,
					(event: MessageEvent<unknown>) => {
						if (wsId !== this.activeWsId) {
							return;
						}
						void this.handleWsMessage(event);
					},
					() => {
						if (wsId !== this.activeWsId) {
							return;
						}
						clearTimeout(timer);
						this.wsConnected = true;
						this.lastWsActivityAt = Date.now();
						this.lastError = '';
						this.startHeartbeat();
						this.addLog('success', `WebSocket 已连接：${targetAddress}`);
						if (!silent) {
							this.showToast('ToastConnected', 'success');
						}
						if (this.isBidirectionalEnabled()) {
							this.sendJson({ type: 'enable_monitor', options: toWireOptions(this.options) });
						}
						this.pushStateToPanel();
						if (!settled) {
							settled = true;
							resolve(true);
						}
					},
				);
			}
			catch (err) {
				clearTimeout(timer);
				this.wsConnected = false;
				const msg = formatError(err);
				if (silent) {
					this.addLog('info', `自动探测连接跳过：${msg}`);
				}
				else {
					this.addLog('error', `WebSocket 注册失败：${msg}`, formatErrorDetail(err));
					this.showToast('ToastConnectFailed', 'error', msg);
				}
				if (!settled) {
					settled = true;
					resolve(false);
				}
			}
		});

		this.connectInFlight = promise;
		try {
			return await promise;
		}
		finally {
			if (this.connectInFlight === promise) {
				this.connectInFlight = null;
			}
		}
	}

	private closeCurrentSocket(reason: string): void {
		this.stopHeartbeat();
		this.settlePendingLogRequestsNull();
		if (!this.activeWsId) {
			this.wsConnected = false;
			return;
		}
		const closingId = this.activeWsId;
		this.activeWsId = '';
		this.wsConnected = false;
		try {
			eda.sys_WebSocket.close(closingId, 1000, reason);
		}
		catch {
			// Ignore close errors when socket was never opened
		}
	}

	public disconnect(silent = false): void {
		this.init();
		if (!silent) {
			this.claimOwnership();
		}
		if (this.isBidirectionalEnabled()) {
			this.disableBidirectional(true);
		}
		if (!this.wsConnected && !this.activeWsId) {
			if (!silent) {
				this.showToast('ToastNotConnected', 'info');
			}
			return;
		}
		this.closeCurrentSocket('User disconnected');
		this.isExporting = false;
		this.activeUploadSessionId = null;
		this.uploadProgressPct = 0;
		this.uploadStage = '';
		this.addLog('info', '已断开与 Fusion 360 的 WebSocket 连接');
		if (!silent) {
			this.showToast('ToastDisconnected', 'info');
		}
		this.pushStateToPanel();
	}

	private sendJson(payload: Record<string, unknown>): boolean {
		if (!this.activeWsId || !this.wsConnected) {
			return false;
		}
		try {
			this.recordWsTrace('EDA->FUSION', payload);
			eda.sys_WebSocket.send(this.activeWsId, JSON.stringify(payload));
			return true;
		}
		catch (err) {
			this.wsConnected = false;
			this.addLog('error', `WebSocket 发送失败：${formatError(err)}`, formatErrorDetail(err));
			return false;
		}
	}

	// ==================== Incoming WebSocket Messages ====================
	private async handleWsMessage(event: MessageEvent<unknown>): Promise<void> {
		this.wsConnected = true;
		this.lastWsActivityAt = Date.now();
		try {
			const raw = typeof event === 'string'
				? event
				: ((event as { data?: unknown }).data ?? event);
			const message = (typeof raw === 'string' ? JSON.parse(raw) : raw) as Record<string, unknown>;
			const type = String(message.type ?? '');
			this.recordWsTrace('FUSION->EDA', message);

			switch (type) {
				case 'connection_confirmed':
					this.fusionVersion = String(message.fusionVersion ?? '');
					this.fusionAddinVersion = String(message.version ?? '');
					this.fusionActiveDocument = String(message.activeDocument ?? '');
					this.fusionDesignType = String(message.designType ?? '');
					this.constraintSummary = String(message.constraintSummary ?? this.constraintSummary);
					this.addLog(
						'success',
						`Fusion 360 握手确认 (Add-In v${this.fusionAddinVersion || '?'}, EDA v${extensionConfig.version}, 文档: ${this.fusionActiveDocument || '未打开'}, 建模模式: ${this.fusionDesignType || '-'})`,
					);
					if (this.fusionAddinVersion && this.fusionAddinVersion !== extensionConfig.version) {
						this.addLog(
							'warn',
							`[版本不一致提醒] 当前 Fusion 360 Add-In 为 v${this.fusionAddinVersion}，而嘉立创EDA 扩展为 v${extensionConfig.version}！请重新下载 JlcEdaFusionMcad.py 覆盖 Fusion 插件目录并重启插件，以确保功能完全一致。`,
						);
					}
					this.pushStateToPanel();
					break;
				case 'pong':
					this.fusionVersion = String(message.fusionVersion ?? this.fusionVersion);
					if (message.version) {
						this.fusionAddinVersion = String(message.version);
					}
					this.fusionActiveDocument = String(message.activeDocument ?? this.fusionActiveDocument);
					this.fusionDesignType = String(message.designType ?? this.fusionDesignType);
					this.constraintSummary = String(message.constraintSummary ?? this.constraintSummary);
					this.pushStateToPanel();
					break;
				case 'options_applied': {
					const cObj = message.constraints as Record<string, unknown> | undefined;
					if (cObj && cObj.summary) {
						this.constraintSummary = String(cObj.summary);
					}
					this.addLog('success', `Fusion 360 已应用参数${this.constraintSummary ? `：${this.constraintSummary}` : ''}`);
					break;
				}
				case 'constraints_applied':
				case 'interaction_mode_changed': {
					const summary = String(message.summary ?? '');
					this.constraintSummary = summary;
					const remoteMode = String(message.mode ?? '');
					const nextPatch: Partial<FusionSyncOptions> = {};
					if (remoteMode === 'planar' || remoteMode === 'rigid' || remoteMode === 'none') {
						nextPatch.constraintMode = remoteMode;
					}
					if (typeof message.groundBoard === 'boolean') {
						nextPatch.groundBoard = message.groundBoard;
					}
					if (Object.keys(nextPatch).length > 0) {
						this.options = await saveOptions(nextPatch);
					}
					if (type === 'interaction_mode_changed') {
						this.addLog('info', `Fusion 360 弹窗已切换移动模式：${summary}`);
					}
					else {
						this.showToast('ToastConstraintsApplied', message.ok ? 'success' : 'warn', summary);
						this.addLog(message.ok ? 'success' : 'warn', `几何约束已更新：${summary}`);
					}
					this.pushStateToPanel();
					break;
				}
				case 'upload_started':
					this.uploadStage = 'uploading';
					this.uploadProgressPct = 5;
					this.pushStateToPanel();
					break;
				case 'chunk_received': {
					if (this.activeUploadSessionId && message.sessionId === this.activeUploadSessionId) {
						const received = Number(message.received ?? 0);
						const total = Math.max(1, Number(message.total ?? 1));
						if (received > this.ackedUploadChunks) {
							this.ackedUploadChunks = received;
						}
						if (this.uploadWindowWake) {
							const wake = this.uploadWindowWake;
							this.uploadWindowWake = null;
							wake();
						}
						this.uploadProgressPct = Math.min(90, Math.round((received / total) * 85) + 5);
						this.uploadStage = `上传分片 ${received}/${total}`;
						const now = Date.now();
						if (received >= total || received === 1 || now - this.lastProgressPushAt >= 250) {
							this.lastProgressPushAt = now;
							this.pushStateToPanel();
						}
					}
					break;
				}
				case 'upload_complete':
					this.uploadProgressPct = 92;
					this.uploadStage = '分片重组完成，等待 Fusion 360 导入...';
					this.showToast('ToastUploadComplete', 'success');
					this.addLog('info', 'STEP 分片上传完毕，等待 Fusion 360 导入与建立刚性组...');
					break;
				case 'import_started':
					this.importStartedPerfMs = Date.now();
					this.lastImportProgressLogSec = 0;
					this.lastImportProgressStage = '';
					this.uploadProgressPct = 95;
					this.uploadStage = 'Fusion 360 正在导入 STEP...';
					this.showToast('ToastImportStarted', 'info');
					this.addLog('info', 'Fusion 360 主线程已开始导入 STEP...');
					break;
				case 'import_progress': {
					const sec = Math.round(Number(message.elapsed_ms ?? 0) / 1000);
					const rawStage = String(message.stage ?? '');
					const subStage = rawStage ? `${rawStage} ` : 'Fusion 360 导入中 ';
					this.uploadStage = `${subStage}(${sec}s)...`;
					if (rawStage !== this.lastImportProgressStage || sec - this.lastImportProgressLogSec >= 15) {
						this.lastImportProgressStage = rawStage;
						this.lastImportProgressLogSec = sec;
						this.addLog('info', `[Fusion 导入进度] elapsed=${sec}s stage=${rawStage || '导入中'}`);
					}
					this.pushStateToPanel();
					break;
				}
				case 'import_complete': {
					const nowMs = Date.now();
					this.isExporting = false;
					this.activeUploadSessionId = null;
					this.uploadProgressPct = 100;
					this.uploadStage = '导入完成';
					if (this.lastExportReport && this.lastExportReport.status === 'running') {
						this.lastExportReport.status = 'success';
						this.lastExportReport.finishedAtIso = new Date(nowMs).toISOString();
						if (this.importStartedPerfMs > 0) {
							this.lastExportReport.timingsMs.fusionImport = nowMs - this.importStartedPerfMs;
						}
						if (this.exportStartedPerfMs > 0) {
							this.lastExportReport.timingsMs.total = nowMs - this.exportStartedPerfMs;
						}
					}
					const cObj = message.constraints as Record<string, unknown> | undefined;
					if (cObj && cObj.summary) {
						this.constraintSummary = String(cObj.summary);
					}
					const details = message.details ? `：${String(message.details)}` : '';
					this.showToast('ToastImportComplete', 'success', details);
					this.addLog('success', `PCB 3D STEP 导入完成${details}`);
					this.logExportTimingBreakdown('SUCCESS');
					const shouldAutoBidi = this.autoEnableBidiOnCurrentExport || this.options.autoEnableBidiAfterExport;
					this.autoEnableBidiOnCurrentExport = false;
					this.addLog(
						'info',
						`[AUTO-BIDI CHECK] autoEnable=${shouldAutoBidi}, modelMode=${this.options.modelMode}, wsConnected=${this.wsConnected}, bidiActive=${this.isBidirectionalEnabled()}`,
					);
					if (shouldAutoBidi) {
						if (this.options.modelMode === 'Parts') {
							this.addLog('info', '导入完成，正在按配置自动启用双向交互...');
							await new Promise<void>(resolve => setTimeout(resolve, 250));
							if (this.wsConnected && !this.isExporting) {
								await this.enableBidirectional({ fromAutoImport: true });
							}
							else {
								this.addLog(
									'warn',
									`跳过自动启用双向交互：当前状态 wsConnected=${this.wsConnected}, isExporting=${this.isExporting}`,
								);
							}
						}
						else {
							this.addLog('info', '当前以 Outfit 整体模式导出，跳过自动启用双向交互');
						}
					}
					break;
				}
				case 'fusion_logs': {
					const reqId = String(message.requestId ?? '');
					const pending = this.pendingLogRequests.get(reqId);
					if (pending) {
						this.pendingLogRequests.delete(reqId);
						clearTimeout(pending.timer);
						const rawLines = Array.isArray(message.lines) ? message.lines : [];
						pending.resolve({
							logFile: String(message.logFile ?? ''),
							lines: rawLines.map(item => String(item)),
							totalLines: Number(message.totalLines ?? rawLines.length),
							truncated: Boolean(message.truncated),
							stats: (message.stats && typeof message.stats === 'object')
								? (message.stats as Record<string, unknown>)
								: undefined,
							diagnostics: (message.diagnostics && typeof message.diagnostics === 'object')
								? (message.diagnostics as Record<string, unknown>)
								: undefined,
						});
					}
					break;
				}
				case 'error': {
					this.isExporting = false;
					this.activeUploadSessionId = null;
					this.uploadStage = '';
					const errText = String(message.message ?? '未知错误');
					if (this.lastExportReport && this.lastExportReport.status === 'running') {
						this.lastExportReport.status = 'failed';
						this.lastExportReport.finishedAtIso = new Date().toISOString();
						this.lastExportReport.error = errText;
						if (this.exportStartedPerfMs > 0) {
							this.lastExportReport.timingsMs.total = Date.now() - this.exportStartedPerfMs;
						}
					}
					this.showToast('ToastFusionError', 'error', errText);
					this.addLog('error', `Fusion 360 错误：${errText}`);
					this.logExportTimingBreakdown('FUSION_ERROR');
					break;
				}
				case 'mapping_result':
					await this.handleMappingResult(
						(message.mapping as Array<MappedComponentEntry>) || [],
						Number(message.total ?? this.designatorToPrimitiveId.size),
					);
					break;
				case 'position_update_from_fusion360':
					await this.handlePositionUpdateFromFusion(message);
					break;
				case 'cross_probe_from_fusion360':
					await this.handleCrossProbeFromFusion(message);
					break;
				case 'delete_from_fusion360':
					await this.handleDeleteFromFusion(message);
					break;
				case 'document_changed':
					if (this.isBidirectionalEnabled()) {
						this.disableBidirectional(true);
						this.showToast('ToastDocChanged', 'warn');
						this.addLog('warn', `Fusion 360 活动文档已切换为 ${String(message.document ?? '')}，已暂停双向交互`);
					}
					break;
				case 'monitor_status':
					this.pushStateToPanel();
					break;
				default:
					this.addLog('info', `收到消息：${type}`);
			}
		}
		catch (err) {
			this.addLog('error', `解析 WebSocket 消息异常：${formatError(err)}`, formatErrorDetail(err));
		}
	}

	// ==================== PCB Document Guard ====================
	private async isPcbDocumentActiveSilent(): Promise<boolean> {
		try {
			const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
			if (!doc) {
				return false;
			}
			const docType = doc.documentType as unknown;
			return docType === 3 || docType === 15 || docType === 'PCB';
		}
		catch {
			return false;
		}
	}

	private async ensurePcbDocumentActive(): Promise<boolean> {
		try {
			const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
			if (!doc) {
				this.showToast('ToastOpenPcbFirst', 'warn');
				return false;
			}
			const docType = doc.documentType as unknown;
			if (docType === 3 || docType === 15 || docType === 'PCB') {
				return true;
			}
			this.showToast('ToastOpenPcbFirst', 'warn');
			return false;
		}
		catch {
			return true;
		}
	}

	// ==================== 3D STEP Export ====================
	public async exportToFusion360(): Promise<void> {
		this.init();
		this.claimOwnership();
		if (this.isExporting) {
			this.showToast('ToastExporting', 'info');
			return;
		}
		if (!(await this.ensurePcbDocumentActive())) {
			return;
		}
		this.options = loadOptions();
		if (this.options.askOnExport) {
			await this.openPanel('export');
			return;
		}
		await this.doExportPcb();
	}

	private stopGet3dTicker(): void {
		if (this.get3dTickerTimer !== null) {
			clearInterval(this.get3dTickerTimer);
			this.get3dTickerTimer = null;
		}
	}

	public cancelExport(): void {
		this.exportCancelled = true;
		this.stopGet3dTicker();
		if (this.uploadWindowWake) {
			const wake = this.uploadWindowWake;
			this.uploadWindowWake = null;
			wake();
		}
		if (this.isExporting) {
			this.isExporting = false;
			this.activeUploadSessionId = null;
			this.uploadProgressPct = 0;
			this.uploadStage = '';
			if (this.lastExportReport && this.lastExportReport.status === 'running') {
				this.lastExportReport.status = 'failed';
				this.lastExportReport.error = '用户取消/重置导出';
				this.lastExportReport.finishedAtIso = new Date().toISOString();
				this.lastExportReport.timingsMs.total = Date.now() - this.exportStartedPerfMs;
			}
			this.addLog('warn', '已取消/重置当前导出状态；若卡在导线/丝印几何生成，建议切换为「极速模式（仅板+元件）」后重试');
			this.logExportTimingBreakdown('CANCELLED');
			this.pushStateToPanel();
		}
	}

	private async waitForUploadWindow(sentCount: number, maxInFlight = 6, stallTimeoutMs = 20000): Promise<void> {
		while (sentCount - this.ackedUploadChunks >= maxInFlight) {
			if (this.exportCancelled) {
				throw new Error('导出已被用户取消');
			}
			if (!this.wsConnected) {
				throw new Error('WebSocket 在等待分片确认时断开');
			}
			const ackBefore = this.ackedUploadChunks;
			await new Promise<void>((resolve, reject) => {
				let timer: ReturnType<typeof setTimeout> | null = null;
				const onWake = (): void => {
					if (timer !== null) {
						clearTimeout(timer);
						timer = null;
					}
					resolve();
				};
				this.uploadWindowWake = onWake;
				timer = setTimeout(() => {
					if (this.uploadWindowWake === onWake) {
						this.uploadWindowWake = null;
					}
					if (this.ackedUploadChunks === ackBefore) {
						reject(new Error(`分片传输拥塞超时（已发 ${sentCount} 片，Fusion 仅确认 ${this.ackedUploadChunks} 片），请检查 Fusion 360 是否卡死或重试`));
					}
					else {
						resolve();
					}
				}, stallTimeoutMs);
			});
		}
	}

	public async doExportPcb(skipReloadOptions = false): Promise<void> {
		this.init();
		this.claimOwnership();
		if (this.isExporting) {
			this.showToast('ToastExporting', 'info');
			return;
		}
		if (!(await this.ensurePcbDocumentActive())) {
			return;
		}

		if (!skipReloadOptions) {
			this.options = loadOptions();
		}
		this.autoEnableBidiOnCurrentExport = Boolean(this.options.autoEnableBidiAfterExport);

		this.exportStartedPerfMs = Date.now();
		this.importStartedPerfMs = 0;
		const tScanStart = Date.now();

		// Scan board outlines & component poses before export so Fusion can filter/split accurately
		const { regions, components } = await scanCurrentPcbBoardOutlines().catch(() => ({
			regions: this.detectedBoards,
			components: [] as Array<EdaComponentPose>,
		}));
		const scanMs = Date.now() - tScanStart;
		this.detectedBoards = regions;

		let wireBoardRegions: Array<WireBoardRegion> = [];
		if (this.options.exportByOutline && regions.length > 0) {
			const selectedIds = new Set(this.options.selectedBoardIds);
			const selectedCount = regions.filter(r => selectedIds.has(r.id)).length;
			if (selectedIds.size > 0 && selectedCount === 0) {
				this.showToast('ToastNoOutlineSelected', 'warn');
				return;
			}
			wireBoardRegions = regions.map(r => ({
				...r,
				selected: selectedIds.size === 0 ? true : selectedIds.has(r.id),
			}));
			const activeBoards = wireBoardRegions.filter(r => r.selected);
			if (activeBoards.length === 0) {
				this.showToast('ToastNoOutlineSelected', 'warn');
				return;
			}
		}

		this.lastExportReport = {
			startedAtIso: new Date(this.exportStartedPerfMs).toISOString(),
			status: 'running',
			elementList: [...this.options.exportElements],
			modelMode: this.options.modelMode,
			constraintMode: this.options.constraintMode,
			selectedBoards: wireBoardRegions.filter(r => r.selected).length,
			totalBoards: regions.length,
			timingsMs: { scanOutlines: scanMs },
		};

		this.isExporting = true;
		this.exportCancelled = false;
		this.ackedUploadChunks = 0;
		this.lastProgressPushAt = 0;
		this.uploadProgressPct = 2;
		this.uploadStage = '准备导出...';
		this.lastError = '';
		this.pushStateToPanel();

		try {
			if (this.isBidirectionalEnabled()) {
				this.disableBidirectional(true);
			}

			if (!this.wsConnected) {
				const connected = await this.connect(true);
				if (!connected) {
					throw new Error(`无法连接 Fusion 360 (${buildWsAddress(this.options)})`);
				}
			}

			const hasHeavyGeometry = this.options.exportElements.includes('Wire In Signal Layer')
				|| this.options.exportElements.includes('Silkscreen');
			const elementDesc = this.options.exportElements.length > 0
				? this.options.exportElements.join(', ')
				: 'Board Only';
			this.showToast('ToastFetchingStep', 'info', elementDesc);
			this.uploadStage = `嘉立创EDA 正在生成 3D STEP (${elementDesc})...`;
			this.addLog(
				hasHeavyGeometry ? 'warn' : 'info',
				`调用 get3DFile：对象=[${elementDesc}]，模式=${this.options.modelMode}，按板框=${this.options.exportByOutline} (${wireBoardRegions.filter(r => r.selected).length}/${regions.length})${hasHeavyGeometry ? '（提示：含导线/丝印会大幅增加实体数量与耗时）' : ''}`,
			);

			let baseName = 'pcbModel';
			try {
				const project = await eda.dmt_Project.getCurrentProjectInfo();
				const pcb = await eda.dmt_Pcb.getCurrentPcbInfo();
				baseName = pcb?.name || project?.friendlyName || project?.name || 'pcbModel';
			}
			catch {
				// Fallback to default filename
			}

			const componentDesignators = components.length > 0
				? components.map(c => c.designator)
				: await this.collectCurrentDesignators();
			this.lastExportReport.componentCount = componentDesignators.length;

			const tGet3dStart = Date.now();
			let lastGet3dHeartbeatSec = 0;
			this.stopGet3dTicker();
			this.get3dTickerTimer = setInterval(() => {
				if (!this.isExporting || this.exportCancelled) {
					this.stopGet3dTicker();
					return;
				}
				const sec = Math.floor((Date.now() - tGet3dStart) / 1000);
				const heavyHint = hasHeavyGeometry && sec >= 12 ? ' · 含导线/丝印较慢' : '';
				this.uploadStage = `嘉立创EDA 生成 STEP 中 (${sec}s${heavyHint})...`;
				if (sec >= 10 && sec - lastGet3dHeartbeatSec >= 10) {
					lastGet3dHeartbeatSec = sec;
					this.addLog(
						'info',
						`[get3DFile HEARTBEAT] 嘉立创EDA 仍在生成 STEP（已耗时 ${sec}s，elements=[${elementDesc}]，mode=${this.options.modelMode}）`,
					);
				}
				this.pushStateToPanel();
			}, 1000);
			this.addLog(
				'info',
				`[STEP 1-3] scanOutlines=${scanMs}ms | autoBidi=${this.autoEnableBidiOnCurrentExport} | 开始调用 eda.pcb_ManufactureData.get3DFile(baseName='${baseName}', elements=[${elementDesc}], mode=${this.options.modelMode}, autoGen=${this.options.autoGenerateModels}, components=${componentDesignators.length})`,
			);

			let stepFile: File | undefined;
			try {
				stepFile = await eda.pcb_ManufactureData.get3DFile(
					baseName,
					'step',
					this.options.exportElements,
					this.options.modelMode,
					this.options.autoGenerateModels,
				);
			}
			finally {
				this.stopGet3dTicker();
			}
			if (this.exportCancelled) {
				return;
			}
			this.lastExportReport.timingsMs.get3DFile = Date.now() - tGet3dStart;
			if (!stepFile) {
				throw new Error('嘉立创 EDA 未返回有效的 PCB 3D STEP 文件');
			}

			const sizeKb = (stepFile.size / 1024).toFixed(1);
			const get3dSec = (this.lastExportReport.timingsMs.get3DFile / 1000).toFixed(2);
			this.showToast('ToastStepReady', 'success', stepFile.name, sizeKb);
			this.addLog(
				'success',
				`[STEP 3 DONE] STEP 生成成功：${stepFile.name} (${stepFile.size}B / ${sizeKb} KB / ${(stepFile.size / 1048576).toFixed(2)} MB，get3DFile 耗时 ${get3dSec}s / ${this.lastExportReport.timingsMs.get3DFile}ms，共 ${componentDesignators.length} 个元件位号)`,
			);
			if (stepFile.size > 15 * 1024 * 1024) {
				this.addLog('warn', `STEP 文件较大 (${(stepFile.size / 1048576).toFixed(1)} MB)，Fusion 360 导入会较耗时；若只需结构配合，建议取消「信号层导线 / 丝印」`);
			}

			const tReadStart = Date.now();
			const arrayBuffer = await readBlobAsArrayBuffer(stepFile);
			this.lastExportReport.timingsMs.readBuffer = Date.now() - tReadStart;
			if (arrayBuffer.byteLength === 0) {
				throw new Error('生成的 PCB STEP 文件内容为空');
			}
			this.addLog('info', `[STEP 4 DONE] readBlobAsArrayBuffer 完成：${arrayBuffer.byteLength}B，耗时 ${this.lastExportReport.timingsMs.readBuffer}ms`);

			const filename = sanitizeStepFilename(stepFile.name || `${baseName}.step`);
			this.lastExportReport.filename = filename;
			this.lastExportReport.stepBytes = arrayBuffer.byteLength;
			const transferKb = (arrayBuffer.byteLength / 1024).toFixed(1);
			this.showToast('ToastUploading', 'info', transferKb);
			this.addLog('info', `[STEP 5 START] 开始滑动窗口分片上传 ${filename} (${transferKb} KB, Fusion Add-In v${this.fusionAddinVersion || '?'})...`);

			const tUploadStart = Date.now();
			await sendStepFileChunked({
				buffer: arrayBuffer,
				filename,
				options: toWireOptions(this.options),
				componentDesignators,
				componentPoses: components,
				boardRegions: wireBoardRegions,
				isConnected: () => this.wsConnected,
				isCancelled: () => this.exportCancelled,
				sendJson: payload => this.sendJson(payload),
				waitForWindow: sentCount => this.waitForUploadWindow(sentCount, 6, 20000),
				onSessionStarted: (sessionId, totalChunks) => {
					this.activeUploadSessionId = sessionId;
					this.ackedUploadChunks = 0;
					if (this.lastExportReport) {
						this.lastExportReport.totalChunks = totalChunks;
					}
					this.uploadStage = `发送分片 0/${totalChunks}`;
					this.addLog('info', `[UPLOAD SESSION] sessionId=${sessionId} totalChunks=${totalChunks} chunkSize=${Math.round(512)}KB maxInFlight=6`);
					this.pushStateToPanel();
				},
				onChunkTelemetry: (st) => {
					const isSlow = st.windowWaitMs >= 200 || st.encodeMs >= 100 || st.sendMs >= 100;
					if (st.index === 0 || st.index + 1 === st.totalChunks || (st.index + 1) % 5 === 0 || isSlow) {
						const cumKBps = (st.sentBytesTotal / 1024) / (st.elapsedTotalMs / 1000);
						const inFlight = Math.max(0, (st.index + 1) - this.ackedUploadChunks);
						const slowTag = isSlow ? ' [SLOW]' : '';
						this.addLog(
							isSlow ? 'warn' : 'info',
							`[EDA CHUNK ${st.index + 1}/${st.totalChunks}]${slowTag} raw=${st.rawBytes}B b64=${st.base64Len} winWait=${st.windowWaitMs}ms encode=${st.encodeMs}ms wsSend=${st.sendMs}ms inFlight=${inFlight} acked=${this.ackedUploadChunks} cumSpeed=${cumKBps.toFixed(1)}KB/s`,
						);
					}
				},
				onUploadSummary: (sum) => {
					const slowDesc = sum.slowChunks.length > 0
						? sum.slowChunks.slice(0, 5).map(c => `#${c.index}(wait=${c.windowWaitMs}ms,enc=${c.encodeMs}ms,send=${c.sendMs}ms)`).join(', ')
						: 'none';
					this.addLog(
						'info',
						`[EDA UPLOAD SUMMARY] session=${sum.sessionId} chunks=${sum.totalChunks} bytes=${sum.totalBytes} elapsed=${(sum.elapsedMs / 1000).toFixed(2)}s avgSpeed=${sum.avgKBps.toFixed(1)}KB/s (${sum.avgMBps.toFixed(2)}MB/s) | sumWinWait=${sum.sumWindowWaitMs}ms sumEncode=${sum.sumEncodeMs}ms sumWsSend=${sum.sumSendMs}ms | slow=[${slowDesc}]`,
					);
				},
				onChunkSent: (index, totalChunks) => {
					const now = Date.now();
					this.uploadStage = `发送分片 ${index + 1}/${totalChunks}`;
					this.uploadProgressPct = Math.min(85, Math.round(((index + 1) / totalChunks) * 80) + 5);
					if (index === 0 || index + 1 === totalChunks || now - this.lastProgressPushAt >= 250) {
						this.lastProgressPushAt = now;
						this.pushStateToPanel();
					}
				},
			});
			this.lastExportReport.timingsMs.uploadChunks = Date.now() - tUploadStart;
			this.addLog('info', `[STEP 5 DONE] 全部分片发送完毕，耗时 ${(this.lastExportReport.timingsMs.uploadChunks / 1000).toFixed(2)}s，等待 Fusion 360 导入...`);
		}
		catch (err) {
			this.stopGet3dTicker();
			this.isExporting = false;
			this.activeUploadSessionId = null;
			this.uploadStage = '';
			const msg = formatError(err);
			const detail = formatErrorDetail(err);
			if (this.lastExportReport) {
				this.lastExportReport.status = 'failed';
				this.lastExportReport.finishedAtIso = new Date().toISOString();
				this.lastExportReport.error = msg;
				this.lastExportReport.errorStack = detail;
				this.lastExportReport.timingsMs.total = Date.now() - this.exportStartedPerfMs;
			}
			if (!this.exportCancelled) {
				this.showToast('ToastExportFailed', 'error', msg);
				this.addLog('error', `导出 3D 失败：${msg}`, detail);
				this.logExportTimingBreakdown('FAILED');
			}
		}
	}

	// ==================== Bidirectional Interaction ====================
	public async enableBidirectional(opts?: { fromAutoImport?: boolean }): Promise<void> {
		this.init();
		this.claimOwnership();
		const fromAutoImport = Boolean(opts?.fromAutoImport);
		if (fromAutoImport) {
			const pcbActive = await this.isPcbDocumentActiveSilent();
			if (!pcbActive) {
				this.addLog('info', '自动启用双向交互：当前焦点可能位于 Fusion 360，直接读取 PCB 元件列表...');
			}
		}
		else if (!(await this.ensurePcbDocumentActive())) {
			return;
		}

		if (!this.wsConnected) {
			const ok = await this.connect(true);
			if (!ok) {
				const errMsg = `无法连接 Fusion 360 (${buildWsAddress(this.options)})`;
				this.showToast('ToastConnectFailed', 'error', errMsg);
				return;
			}
		}

		this.designatorToPrimitiveId.clear();
		this.primitiveIdToDesignator.clear();
		this.fusionNameToDesignator.clear();

		let components: Array<IPCB_PrimitiveComponent> = [];
		try {
			components = await eda.pcb_PrimitiveComponent.getAll();
		}
		catch (err) {
			const msg = formatError(err);
			this.addLog('error', `读取 PCB 元件列表失败：${msg}`);
			this.showToast('ToastExportFailed', 'error', msg);
			return;
		}

		const { offsetX, offsetY } = await eda.pcb_Document.getCanvasOrigin();
		const poses: Array<EdaComponentPose> = [];

		for (const comp of components) {
			const designator = comp.getState_Designator();
			const primitiveId = comp.getState_PrimitiveId();
			if (!designator || !primitiveId) {
				continue;
			}
			this.designatorToPrimitiveId.set(designator, primitiveId);
			this.primitiveIdToDesignator.set(primitiveId, designator);
			poses.push({
				designator,
				x: (comp.getState_X() - offsetX) * MIL_TO_MM,
				y: (comp.getState_Y() - offsetY) * MIL_TO_MM,
				rotation: comp.getState_Rotation(),
			});
		}

		if (poses.length === 0) {
			this.showToast('ToastBidiNoComponents', 'warn');
			this.addLog('warn', '未找到带有效位号的元件，无法启用双向交互');
			return;
		}

		this.ensureEdaListenersRegistered();
		this.setBidirectionalFlag(true);

		this.sendJson({ type: 'build_mapping', components: poses });
		this.sendJson({ type: 'enable_monitor', options: toWireOptions(this.options) });

		this.showToast('ToastBidiEnabled', 'success');
		this.addLog('success', `已发送 ${poses.length} 个元件位号到 Fusion 360 建立映射并开启双向交互（整板移动时板内相对位置自动锁定跟随）`);
		if (this.options.constraintMode === 'rigid') {
			this.showToast('ToastBidiRigidHint', 'warn');
			this.addLog('warn', '提示：当前约束模式为「整板刚性组锁定」，可在控制面板顶栏一键切换为「PCB 平面副」以拖拽单个元件');
		}
		this.pushStateToPanel();
	}

	public disableBidirectional(silent = false): void {
		this.init();
		const wasEnabled = this.isBidirectionalEnabled();
		this.setBidirectionalFlag(false);
		this.clearPendingMoveTimers();

		try {
			eda.pcb_Event.removeEventListener(BIDI_PRIMITIVE_LISTENER_ID);
		}
		catch {
			// Ignore if not registered
		}
		try {
			eda.pcb_Event.removeEventListener(BIDI_MOUSE_LISTENER_ID);
		}
		catch {
			// Ignore if not registered
		}

		if (this.wsConnected && wasEnabled) {
			this.sendJson({ type: 'disable_monitor', options: toWireOptions(this.options) });
		}

		this.designatorToPrimitiveId.clear();
		this.primitiveIdToDesignator.clear();
		this.fusionNameToDesignator.clear();

		if (wasEnabled) {
			this.addLog('info', '双向交互已停止，事件监听与位号映射已清理');
			if (!silent) {
				this.showToast('ToastBidiDisabled', 'info');
			}
		}
		this.pushStateToPanel();
	}

	private ensureEdaListenersRegistered(): void {
		// Always remove any stale listener owned by a previous extension instance first so only
		// the active owner receives PCB change callbacks (eliminates echo-back loops).
		try {
			eda.pcb_Event.removeEventListener(BIDI_PRIMITIVE_LISTENER_ID);
		}
		catch {
			// Ignore if not registered
		}
		try {
			eda.pcb_Event.removeEventListener(BIDI_MOUSE_LISTENER_ID);
		}
		catch {
			// Ignore if not registered
		}
		eda.pcb_Event.addPrimitiveEventListener(
			BIDI_PRIMITIVE_LISTENER_ID,
			'all',
			(eventType, props) => {
				this.onPcbPrimitiveChange(String(eventType), props as unknown as Array<Record<string, unknown>>);
			},
		);
		eda.pcb_Event.addMouseEventListener(
			BIDI_MOUSE_LISTENER_ID,
			'selected' as EPCB_MouseEventType,
			(_eventType, props) => {
				this.onPcbMouseSelect(props as unknown as Array<Record<string, unknown>>);
			},
		);
	}

	private async handleMappingResult(mapping: Array<MappedComponentEntry>, total: number): Promise<void> {
		this.fusionNameToDesignator.clear();
		for (const item of mapping) {
			this.fusionNameToDesignator.set(item.fusion360Name, item.designator);
		}

		if (mapping.length > 0 && this.designatorToPrimitiveId.size === 0) {
			const designatorSet = new Set(mapping.map(m => m.designator));
			try {
				const comps = await eda.pcb_PrimitiveComponent.getAll();
				for (const comp of comps) {
					const d = comp.getState_Designator();
					const pid = comp.getState_PrimitiveId();
					if (d && pid && designatorSet.has(d)) {
						this.designatorToPrimitiveId.set(d, pid);
						this.primitiveIdToDesignator.set(pid, d);
					}
				}
				if (this.isBidirectionalEnabled()) {
					this.ensureEdaListenersRegistered();
				}
			}
			catch (err) {
				this.addLog('warn', `重建位号缓存失败：${formatError(err)}`);
			}
		}

		const totalCount = Math.max(total, this.designatorToPrimitiveId.size);
		if (mapping.length === 0) {
			this.showToast('ToastMappingEmpty', 'warn');
			this.addLog('warn', '位号映射结果为空，请确认已将当前 PCB 导入 Fusion 360');
		}
		else {
			this.showToast('ToastMappingResult', 'success', String(mapping.length), String(totalCount));
			this.addLog('success', `位号映射成功：${mapping.length} / ${totalCount} 个元件已关联`);
		}
	}

	// ==================== EDA -> Fusion 360 ====================
	private onPcbPrimitiveChange(eventType: string, props: Array<Record<string, unknown>>): void {
		if (this.retireIfSuperseded()) {
			return;
		}
		if (!this.isBidirectionalEnabled() || !this.wsConnected || !Array.isArray(props)) {
			return;
		}

		if (eventType === 'delete') {
			const handled = new Set<string>();
			for (const prop of props) {
				const pid = String(prop.primitiveId ?? '');
				const designator = String(prop.designator ?? this.primitiveIdToDesignator.get(pid) ?? '');
				if (!designator || handled.has(designator)) {
					continue;
				}
				if (this.isSuppressed(this.suppressedDeleteUntil, designator)) {
					continue;
				}
				if (!this.designatorToPrimitiveId.has(designator)) {
					continue;
				}
				const mappedPid = this.designatorToPrimitiveId.get(designator);
				this.designatorToPrimitiveId.delete(designator);
				if (mappedPid) {
					this.primitiveIdToDesignator.delete(mappedPid);
				}
				handled.add(designator);
				this.sendJson({ type: 'delete_object', designator });
				this.addLog('info', `EDA -> Fusion 删除同步：${designator}`);
			}
			return;
		}

		if (eventType === 'move' || eventType === 'modify') {
			const synced = new Set<string>();
			for (const prop of props) {
				const pid = String(prop.primitiveId ?? '');
				const parentPid = String(prop.parentComponentPrimitiveId ?? '');
				const designator = String(
					prop.designator
					?? prop.parentComponentDesignator
					?? this.primitiveIdToDesignator.get(pid)
					?? this.primitiveIdToDesignator.get(parentPid)
					?? '',
				);
				if (!designator || synced.has(designator)) {
					continue;
				}
				if (this.isSuppressed(this.suppressedMoveUntil, designator)) {
					continue;
				}
				const targetPid = this.designatorToPrimitiveId.get(designator) || parentPid || pid;
				if (!targetPid) {
					continue;
				}
				synced.add(designator);
				this.schedulePushComponentPose(targetPid, designator);
			}
		}
	}

	private schedulePushComponentPose(primitiveId: string, designator: string): void {
		const prevTimer = this.pendingMoveTimers.get(designator);
		if (prevTimer) {
			clearTimeout(prevTimer);
		}
		const seq = (this.pushMoveSeq.get(designator) ?? 0) + 1;
		this.pushMoveSeq.set(designator, seq);
		const timer = setTimeout(() => {
			this.pendingMoveTimers.delete(designator);
			void this.pushComponentPoseToFusion(primitiveId, designator, seq);
		}, EDA_MOVE_DEBOUNCE_MS);
		this.pendingMoveTimers.set(designator, timer);
	}

	private async pushComponentPoseToFusion(primitiveId: string, designator: string, seq: number): Promise<void> {
		if (!this.isActiveOwner() || !this.isBidirectionalEnabled() || !this.wsConnected) {
			return;
		}
		if (this.isSuppressed(this.suppressedMoveUntil, designator)) {
			return;
		}
		try {
			const comp = await eda.pcb_PrimitiveComponent.get(primitiveId);
			if (!comp) {
				return;
			}
			// Drop stale async responses if a newer drag event already superseded this one
			if ((this.pushMoveSeq.get(designator) ?? 0) !== seq) {
				return;
			}
			if (this.isSuppressed(this.suppressedMoveUntil, designator)) {
				return;
			}
			const { offsetX, offsetY } = await eda.pcb_Document.getCanvasOrigin();
			const xMm = (comp.getState_X() - offsetX) * MIL_TO_MM;
			const yMm = (comp.getState_Y() - offsetY) * MIL_TO_MM;
			const rotation = comp.getState_Rotation();
			this.sendJson({
				type: 'position_update',
				designator,
				x: xMm,
				y: yMm,
				rotation,
			});
			this.addLog('info', `EDA -> Fusion 移动同步：${designator} (${xMm.toFixed(2)}, ${yMm.toFixed(2)} mm, ${rotation.toFixed(1)}°)`);
		}
		catch (err) {
			this.addLog('warn', `同步 ${designator} 位置到 Fusion 失败：${formatError(err)}`);
		}
	}

	private onPcbMouseSelect(props: Array<Record<string, unknown>>): void {
		if (this.retireIfSuperseded()) {
			return;
		}
		if (!this.isBidirectionalEnabled() || !this.wsConnected || !Array.isArray(props) || props.length === 0) {
			return;
		}
		const first = props[0];
		const pid = String(first.primitiveId ?? '');
		const parentPid = String(first.parentComponentPrimitiveId ?? '');
		const designator = String(
			first.parentComponentDesignator
			?? first.designator
			?? this.primitiveIdToDesignator.get(pid)
			?? this.primitiveIdToDesignator.get(parentPid)
			?? '',
		);
		if (!designator || this.isSuppressed(this.suppressedProbeUntil, designator)) {
			return;
		}
		this.sendJson({ type: 'cross_probe', designator });
	}

	// ==================== Fusion 360 -> EDA ====================
	private async resolvePrimitiveIdByDesignator(designator: string): Promise<string | undefined> {
		let pid = this.designatorToPrimitiveId.get(designator);
		if (pid) {
			return pid;
		}
		try {
			const all = await eda.pcb_PrimitiveComponent.getAll();
			for (const comp of all) {
				if (comp.getState_Designator() === designator) {
					pid = comp.getState_PrimitiveId();
					if (pid) {
						this.designatorToPrimitiveId.set(designator, pid);
						this.primitiveIdToDesignator.set(pid, designator);
						return pid;
					}
				}
			}
		}
		catch (err) {
			this.addLog('warn', `查找位号 ${designator} 失败：${formatError(err)}`);
		}
		return undefined;
	}

	private async handlePositionUpdateFromFusion(message: Record<string, unknown>): Promise<void> {
		if (!this.isActiveOwner() || !this.isBidirectionalEnabled()) {
			return;
		}
		const designator = String(message.designator ?? '');
		if (!designator) {
			return;
		}
		const primitiveId = await this.resolvePrimitiveIdByDesignator(designator);
		if (!primitiveId) {
			return;
		}

		const xMm = Number(message.x ?? 0);
		const yMm = Number(message.y ?? 0);
		const rawRot = Number(message.rotation ?? 0);
		const normRot = ((rawRot % 360) + 360) % 360;

		const pendingTimer = this.pendingMoveTimers.get(designator);
		if (pendingTimer) {
			clearTimeout(pendingTimer);
			this.pendingMoveTimers.delete(designator);
		}
		this.suppressedMoveUntil.set(designator, Date.now() + SUPPRESS_WINDOW_MS);
		try {
			const comp = await eda.pcb_PrimitiveComponent.get(primitiveId);
			if (!comp) {
				return;
			}
			const { offsetX, offsetY } = await eda.pcb_Document.getCanvasOrigin();
			const curXMm = (comp.getState_X() - offsetX) * MIL_TO_MM;
			const curYMm = (comp.getState_Y() - offsetY) * MIL_TO_MM;
			const curRot = ((comp.getState_Rotation() % 360) + 360) % 360;
			const rotDiff = Math.abs((((normRot - curRot + 180) % 360) + 360) % 360 - 180);
			if (Math.abs(xMm - curXMm) < 0.05 && Math.abs(yMm - curYMm) < 0.05 && rotDiff < 0.2) {
				return;
			}

			const targetXMil = xMm * MM_TO_MIL + offsetX;
			const targetYMil = yMm * MM_TO_MIL + offsetY;
			let applied = false;
			try {
				const modified = await eda.pcb_PrimitiveComponent.modify(primitiveId, {
					x: targetXMil,
					y: targetYMil,
					rotation: normRot,
				});
				applied = Boolean(modified);
			}
			catch {
				applied = false;
			}
			if (!applied) {
				const asyncComp = typeof comp.toAsync === 'function' ? comp.toAsync() : comp;
				asyncComp.setState_X(targetXMil);
				asyncComp.setState_Y(targetYMil);
				asyncComp.setState_Rotation(normRot);
				await asyncComp.done();
			}
			this.suppressedMoveUntil.set(designator, Date.now() + SUPPRESS_WINDOW_MS);
			this.addLog('info', `Fusion -> EDA 移动同步：${designator} (${xMm.toFixed(2)}, ${yMm.toFixed(2)} mm, ${normRot.toFixed(1)}°)`);
		}
		catch (err) {
			this.addLog('error', `应用来自 Fusion 的位置更新失败 (${designator})：${formatError(err)}`, formatErrorDetail(err));
		}
	}

	private async handleCrossProbeFromFusion(message: Record<string, unknown>): Promise<void> {
		if (!this.isActiveOwner() || !this.isBidirectionalEnabled()) {
			return;
		}
		const designator = String(message.designator ?? '');
		if (!designator) {
			return;
		}
		this.suppressedProbeUntil.set(designator, Date.now() + SUPPRESS_WINDOW_MS);
		try {
			await eda.pcb_SelectControl.doCrossProbeSelect([designator], undefined, undefined, true, true);
			if (message.x !== undefined && message.y !== undefined) {
				const { offsetX, offsetY } = await eda.pcb_Document.getCanvasOrigin();
				await eda.pcb_Document.navigateToCoordinates(
					Number(message.x) * MM_TO_MIL + offsetX,
					Number(message.y) * MM_TO_MIL + offsetY,
				);
			}
			this.addLog('info', `Fusion -> EDA 交叉定位：${designator}`);
		}
		catch (err) {
			this.addLog('warn', `交叉定位失败 (${designator})：${formatError(err)}`);
		}
	}

	private async handleDeleteFromFusion(message: Record<string, unknown>): Promise<void> {
		if (!this.isActiveOwner() || !this.isBidirectionalEnabled()) {
			return;
		}
		const designator = String(message.designator ?? '');
		if (!designator) {
			return;
		}
		const primitiveId = await this.resolvePrimitiveIdByDesignator(designator);
		if (!primitiveId) {
			return;
		}

		this.suppressedDeleteUntil.set(designator, Date.now() + SUPPRESS_WINDOW_MS);
		this.designatorToPrimitiveId.delete(designator);
		this.primitiveIdToDesignator.delete(primitiveId);
		try {
			await eda.pcb_PrimitiveComponent.delete([primitiveId]);
			this.suppressedDeleteUntil.set(designator, Date.now() + SUPPRESS_WINDOW_MS);
			this.addLog('info', `Fusion -> EDA 删除同步：${designator}`);
		}
		catch (err) {
			this.addLog('error', `删除元件失败 (${designator})：${formatError(err)}`, formatErrorDetail(err));
		}
	}

	// ==================== AI-Oriented Deep Diagnostic Log Bundle ====================
	private async collectEdaLiveDiagnostics(): Promise<Record<string, unknown>> {
		let activeOwner: unknown = null;
		try {
			activeOwner = eda.sys_Storage.getExtensionUserConfig(STORAGE_KEY_ACTIVE_OWNER);
		}
		catch {
			// Ignore
		}
		const snap: Record<string, unknown> = {
			extension: {
				name: extensionConfig.name,
				version: extensionConfig.version,
				uuid: extensionConfig.uuid,
				instanceId: this.instanceId,
				activeOwner,
				isActiveOwner: this.isActiveOwner(),
			},
			runtime: {
				userAgent: typeof navigator !== 'undefined' ? navigator.userAgent : 'unknown',
				language: await Promise.resolve(eda.sys_I18n.getCurrentLanguage()).catch(() => 'unknown'),
				wsGeneration: this.wsGeneration,
				activeWsId: this.activeWsId || null,
				activeWsAddress: this.activeWsAddress || null,
				wsConnected: this.wsConnected,
				lastWsActivityIso: this.lastWsActivityAt > 0 ? new Date(this.lastWsActivityAt).toISOString() : null,
				bidirectionalEnabled: this.isBidirectionalEnabled(),
				isExporting: this.isExporting,
				uploadStage: this.uploadStage || null,
				uploadProgressPct: this.uploadProgressPct,
			},
		};

		try {
			const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
			snap.activeDocument = doc
				? {
						documentType: doc.documentType,
						uuid: doc.uuid,
						parentProjectUuid: doc.parentProjectUuid,
					}
				: null;
		}
		catch (err) {
			snap.activeDocumentError = formatError(err);
		}

		try {
			const proj = await eda.dmt_Project.getCurrentProjectInfo();
			snap.project = proj
				? { name: proj.name, friendlyName: proj.friendlyName, uuid: proj.uuid }
				: null;
		}
		catch (err) {
			snap.projectError = formatError(err);
		}

		try {
			const pcb = await eda.dmt_Pcb.getCurrentPcbInfo();
			snap.pcbInfo = pcb ? { name: pcb.name, uuid: pcb.uuid } : null;
		}
		catch (err) {
			snap.pcbInfoError = formatError(err);
		}

		let origin = { offsetX: 0, offsetY: 0 };
		try {
			origin = await eda.pcb_Document.getCanvasOrigin();
			snap.canvasOriginMil = origin;
		}
		catch (err) {
			snap.canvasOriginError = formatError(err);
		}

		try {
			const scanRes = await scanCurrentPcbBoardOutlines();
			this.detectedBoards = scanRes.regions;
			this.lastOutlineScanDebug = {
				yCoordMode: scanRes.yCoordMode,
				rawCounts: scanRes.rawCounts,
				polylineDebug: scanRes.polylineDebug,
			};
			snap.boardOutlineScanLive = {
				layer: 11,
				yCoordMode: scanRes.yCoordMode,
				rawCounts: scanRes.rawCounts,
				detectedCount: scanRes.regions.length,
				polylineDebug: scanRes.polylineDebug,
			};
		}
		catch (err) {
			snap.boardOutlineScanLiveError = formatError(err);
			if (this.lastOutlineScanDebug) {
				snap.boardOutlineScanCached = this.lastOutlineScanDebug;
			}
		}

		try {
			const comps = await eda.pcb_PrimitiveComponent.getAll();
			const sample: Array<Record<string, unknown>> = [];
			const allDesignators: Array<string> = [];
			for (const comp of comps) {
				const d = comp.getState_Designator();
				if (d) {
					allDesignators.push(d);
				}
				if (sample.length < 25) {
					sample.push({
						designator: d || '',
						primitiveId: comp.getState_PrimitiveId(),
						layer: comp.getState_Layer(),
						xMm: Math.round((comp.getState_X() - origin.offsetX) * MIL_TO_MM * 1000) / 1000,
						yMm: Math.round((comp.getState_Y() - origin.offsetY) * MIL_TO_MM * 1000) / 1000,
						rotationDeg: comp.getState_Rotation(),
					});
				}
			}
			const mappedDesignators = new Set(this.fusionNameToDesignator.values());
			const unmapped = allDesignators.filter(d => !mappedDesignators.has(d));
			snap.pcbComponents = {
				totalRawCount: comps.length,
				withDesignatorCount: allDesignators.length,
				cachedInControllerCount: this.designatorToPrimitiveId.size,
				fusionMappedCount: this.fusionNameToDesignator.size,
				unmappedCount: unmapped.length,
				unmappedDesignatorsSample: unmapped.slice(0, 60),
				mappedSample: [...this.fusionNameToDesignator.entries()]
					.slice(0, 30)
					.map(([fusionName, designator]) => ({ designator, fusionName })),
				componentPoseSample: sample,
			};
		}
		catch (err) {
			snap.pcbComponentsError = formatError(err);
		}

		return snap;
	}

	private async requestFusionLogs(maxLines = 800, timeoutMs = 4500): Promise<FusionLogsReply | null> {
		if (!this.wsConnected) {
			const probed = await this.connect(true, 1600);
			if (!probed) {
				return null;
			}
		}
		const requestId = createNonce();
		return await new Promise<FusionLogsReply | null>((resolve) => {
			const timer = setTimeout(() => {
				this.pendingLogRequests.delete(requestId);
				resolve(null);
			}, timeoutMs);
			this.pendingLogRequests.set(requestId, { resolve, timer });
			const sent = this.sendJson({
				type: 'get_logs',
				requestId,
				maxLines,
			});
			if (!sent) {
				clearTimeout(timer);
				this.pendingLogRequests.delete(requestId);
				resolve(null);
			}
		});
	}

	public async exportDiagnosticLogs(): Promise<void> {
		this.init();
		this.claimOwnership();
		const exportedAt = new Date();
		const [edaSnapshot, fusionLogs] = await Promise.all([
			this.collectEdaLiveDiagnostics(),
			this.requestFusionLogs(800, 4500),
		]);
		const edaChronological = [...this.logs].reverse();
		const edaErrCount = edaChronological.filter(e => e.level === 'error').length;
		const edaWarnCount = edaChronological.filter(e => e.level === 'warn').length;
		const fusionRecentErrors = Array.isArray(fusionLogs?.diagnostics?.recentErrors)
			? (fusionLogs.diagnostics.recentErrors as Array<Record<string, unknown>>)
			: [];
		const fusionConstraintErrors = Array.isArray(fusionLogs?.diagnostics?.lastConstraintErrors)
			? (fusionLogs.diagnostics.lastConstraintErrors as Array<string>)
			: [];

		const sections: Array<string> = [
			'================================================================================',
			'JLCEDA <-> Fusion 360 MCAD Sync - AI DIAGNOSTIC LOG BUNDLE',
			'================================================================================',
			'',
			'=== [0] TRIAGE SUMMARY (AI QUICK DIAGNOSIS) ===',
			`Exported At (ISO)       : ${exportedAt.toISOString()}`,
			`Exported At (Local)     : ${exportedAt.toLocaleString()}`,
			`Extension               : ${extensionConfig.name} v${extensionConfig.version} (uuid=${extensionConfig.uuid})`,
			`WebSocket Endpoint      : ${buildWsAddress(this.options)} (${this.wsConnected ? 'CONNECTED' : 'DISCONNECTED'})`,
			`Bidirectional Sync      : ${this.isBidirectionalEnabled() ? 'ENABLED' : 'DISABLED'}`,
			`Component Mapping       : ${this.fusionNameToDesignator.size} mapped / ${this.designatorToPrimitiveId.size} tracked`,
			`Fusion 360 Host         : version=${this.fusionVersion || '-'} | doc=${this.fusionActiveDocument || '-'} | mode=${this.fusionDesignType || '-'}`,
			`Constraint Mode/Summary : ${this.options.constraintMode} | ${this.constraintSummary || '-'}`,
			`Detected Board Outlines : ${this.detectedBoards.length} (exportByOutline=${this.options.exportByOutline}, split=${this.options.splitMultiBoards})`,
			`Error / Warn Counts     : EDA(errors=${edaErrCount}, warns=${edaWarnCount}) | Fusion(capturedErrors=${fusionRecentErrors.length}, constraintErrors=${fusionConstraintErrors.length})`,
			`WS Wire Trace Captured  : ${this.wsTrace.length} messages`,
			`Last EDA Error          : ${this.lastError || '(none)'}`,
		];

		if (this.lastErrorStack) {
			sections.push('Last EDA Error Stack    :');
			for (const ln of this.lastErrorStack.split(/\r?\n/)) {
				sections.push(`  ${ln}`);
			}
		}

		if (fusionRecentErrors.length > 0) {
			const latestF = fusionRecentErrors[fusionRecentErrors.length - 1];
			sections.push(`Last Fusion Error       : [${String(latestF.time ?? '')}] (${String(latestF.context ?? '')}) ${String(latestF.error ?? '')}`);
		}

		sections.push('');
		sections.push('=== [1] EDA HOST & PCB LIVE SNAPSHOT (JSON) ===');
		sections.push(JSON.stringify(edaSnapshot, null, 2));

		sections.push('');
		sections.push('=== [2] SYNC OPTIONS & DETECTED BOARD OUTLINES (JSON) ===');
		sections.push(JSON.stringify({
			options: this.options,
			detectedBoards: this.detectedBoards.map(b => ({
				id: b.id,
				label: b.label,
				widthMm: b.widthMm,
				heightMm: b.heightMm,
				centerX: b.centerX,
				centerY: b.centerY,
				areaMm2: b.areaMm2,
				bbox: [b.minX, b.minY, b.maxX, b.maxY],
				polygonVertexCount: b.polygon.length,
				componentCount: b.componentCount,
				designatorsSample: b.designators.slice(0, 30),
			})),
		}, null, 2));

		sections.push('');
		sections.push('=== [3] LAST EXPORT AUDIT & TIMINGS (JSON) ===');
		sections.push(JSON.stringify(this.lastExportReport || { note: 'No export attempted in this session yet' }, null, 2));

		sections.push('');
		sections.push(`=== [4] WEBSOCKET WIRE TRACE (${this.wsTrace.length} MESSAGES, CHRONOLOGICAL) ===`);
		if (this.wsTrace.length === 0) {
			sections.push('(No WebSocket messages recorded in this session)');
		}
		else {
			for (const t of this.wsTrace) {
				sections.push(`#${t.seq} [${t.timestampIso}] ${t.direction} [${t.msgType}] ${t.summary}`);
			}
		}

		sections.push('');
		sections.push(`=== [5] EDA RUNTIME LOGS WITH STACK TRACES (${edaChronological.length} ENTRIES, CHRONOLOGICAL) ===`);
		if (edaChronological.length === 0) {
			sections.push('(No EDA logs recorded)');
		}
		else {
			for (const entry of edaChronological) {
				const ts = entry.timestampIso || entry.time;
				sections.push(`[${ts}] [${entry.level.toUpperCase()}] ${entry.message}`);
				if (entry.detail) {
					for (const ln of entry.detail.split(/\r?\n/)) {
						sections.push(`    | ${ln}`);
					}
				}
			}
		}

		sections.push('');
		if (fusionLogs) {
			sections.push('=== [6] FUSION 360 DEEP DIAGNOSTICS SNAPSHOT (JSON) ===');
			sections.push(JSON.stringify(fusionLogs.diagnostics ?? fusionLogs.stats ?? {}, null, 2));

			sections.push('');
			sections.push(
				`=== [7] FUSION 360 RUNTIME LOGS (${fusionLogs.lines.length} / ${fusionLogs.totalLines} LINES${fusionLogs.truncated ? ', TRUNCATED TO TAIL' : ''}) ===`,
			);
			sections.push(`Source Log Path: ${fusionLogs.logFile || '~/jlceda_fusion360_mcad.log'}`);
			sections.push('');
			if (fusionLogs.lines.length === 0) {
				sections.push('(No Fusion 360 log lines recorded)');
			}
			else {
				for (const line of fusionLogs.lines) {
					sections.push(line);
				}
			}
		}
		else {
			sections.push('=== [6] FUSION 360 DEEP DIAGNOSTICS (UNAVAILABLE - DISCONNECTED) ===');
			sections.push('Fusion 360 Add-In was not reachable over WebSocket when exporting this bundle.');
			sections.push('Manual collection fallback:');
			sections.push('  1) Read persistent log file: ~/jlceda_fusion360_mcad.log (Windows: %USERPROFILE%\\jlceda_fusion360_mcad.log)');
			sections.push('  2) Or in Fusion 360 toolbar click "嘉立创EDA机电协同" and check "导出 Fusion 360 端日志 (.log)" to export a full Fusion diagnostic bundle.');
		}

		sections.push('');
		sections.push('================================================================================');
		sections.push('END OF AI DIAGNOSTIC LOG BUNDLE');

		const reportText = `${sections.join('\n')}\n`;
		const filename = `jlceda-fusion360-mcad-diag-${formatFilenameTimestamp(exportedAt)}.log`;
		const scopeDesc = fusionLogs
			? `含双端深度快照 + EDA ${edaChronological.length} 条 + 抓包 ${this.wsTrace.length} 条 + Fusion ${fusionLogs.lines.length} 行`
			: `含 EDA 深度快照 ${edaChronological.length} 条 + 抓包 ${this.wsTrace.length} 条，Fusion 未连接`;

		try {
			const blob = new Blob([reportText], { type: 'text/plain;charset=utf-8' });
			await eda.sys_FileSystem.saveFile(blob, filename);
			this.showToast('ToastLogsExported', 'success', filename, scopeDesc);
			this.addLog('success', `已导出 AI 诊断日志包：${filename}（${scopeDesc}）`);
		}
		catch (err) {
			const msg = formatError(err);
			this.showToast('ToastLogsExportFailed', 'error', msg);
			this.addLog('error', `导出诊断日志失败：${msg}`, formatErrorDetail(err));
		}
	}

	// ==================== Companion Script Download ====================
	public async downloadFusionScript(): Promise<void> {
		this.init();
		this.claimOwnership();
		const text = fusionAddinScript;
		if (!text) {
			this.showToast('ToastScriptFailed', 'error', '内嵌脚本为空');
			return;
		}
		try {
			const blob = new Blob([text], { type: 'text/x-python;charset=utf-8' });
			await eda.sys_FileSystem.saveFile(blob, 'JlcEdaFusionMcad.py');
			this.showToast('ToastScriptSaved', 'success');
			this.addLog('success', '已保存 Fusion 360 Add-In 脚本 JlcEdaFusionMcad.py');
		}
		catch (err) {
			const msg = formatError(err);
			this.showToast('ToastScriptFailed', 'error', msg);
			this.addLog('error', `保存 Fusion 360 脚本失败：${msg}`);
		}
	}

	// ==================== About ====================
	public showAbout(): void {
		this.init();
		const connText = this.wsConnected
			? `已连接 (${buildWsAddress(this.options)}${this.fusionAddinVersion ? ` · Fusion 插件 v${this.fusionAddinVersion}` : ''})`
			: `未连接 (${buildWsAddress(this.options)})`;
		const bidiText = this.isBidirectionalEnabled() ? '已启用' : '未启用';
		const modeLabel = this.options.constraintMode === 'rigid' && !this.options.groundBoard
			? 'PCB 整体移动（刚性整板）'
			: this.options.constraintMode === 'planar'
				? '板子固定 · 仅元器件沿板面移动'
				: this.options.constraintMode === 'rigid'
					? '整板刚性组锁定'
					: '无元器件约束（自由模式）';
		const detail = [
			`嘉立创EDA-Fusion360机电协同`,
			`当前扩展版本：v${extensionConfig.version}`,
			`连接状态：${connText}`,
			`双向交互：${bidiText}`,
			`当前移动模式：${modeLabel}`,
			`Fusion 活动文档：${this.fusionActiveDocument || '-'}`,
			'',
			'支持多板框精确识别导出、PCB 整体移动（含整板拖动与外壳几何约束）、定板元件平面副拖拽、实时双向同步与双端诊断日志导出。',
			'',
			'Created by JAHSEHKYLE',
		].join('\n');
		eda.sys_Dialog.showInformationMessage(
			detail,
			`${eda.sys_I18n.text('About')} (v${extensionConfig.version})`,
		);
	}
}

export const syncController = new FusionMcadSyncController();
