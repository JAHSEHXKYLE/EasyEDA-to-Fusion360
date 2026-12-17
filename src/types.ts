export const MIL_TO_MM = 0.0254;
export const MM_TO_MIL = 1 / 0.0254;
export const CHUNK_SIZE = 512 * 1024; // 512 KB per WebSocket chunk
export const MAX_LOGS = 600;
export const MAX_WS_TRACE = 120;

export const STORAGE_KEY_OPTIONS = 'jlceda_fusion360_mcad_options_v1';
export const STORAGE_KEY_BIDIRECTIONAL = 'jlceda_fusion360_mcad_bidi_v1';
export const STORAGE_KEY_PANEL_MODE = 'jlceda_fusion360_mcad_panel_mode_v1';
export const STORAGE_KEY_PANEL_NONCE = 'jlceda_fusion360_mcad_panel_nonce_v1';
export const STORAGE_KEY_ACTIVE_OWNER = 'jlceda_fusion360_mcad_owner_v1';
export const STORAGE_KEY_LAST_ACTION_ID = 'jlceda_fusion360_mcad_last_action_v1';

export const PANEL_IFRAME_ID = 'jlceda-fusion360-mcad-panel';
export const BUS_TOPIC_PANEL_ACTION = 'jlceda-fusion360-mcad:panel-action';
export const BUS_TOPIC_STATE_PUSH = 'jlceda-fusion360-mcad:state-push';
export const RPC_TOPIC_GET_STATE = 'jlceda-fusion360-mcad:get-state';

export const BIDI_PRIMITIVE_LISTENER_ID = 'jlceda-fusion360-mcad-primitive-listener';
export const BIDI_MOUSE_LISTENER_ID = 'jlceda-fusion360-mcad-mouse-listener';

export type ImportMode = 'active' | 'new';
export type UpAxisMode = 'auto' | 'y' | 'z';
export type CaptureMode = 'end' | 'auto' | 'off';
export type PanelMode = 'panel' | 'export' | 'settings';

export type Pcb3dElement = 'Component Model' | 'Via' | 'Silkscreen' | 'Wire In Signal Layer';
export type Pcb3dModelMode = 'Parts' | 'Outfit';
export type FusionConstraintMode = 'planar' | 'rigid' | 'none';

export const ALL_PCB_3D_ELEMENTS: ReadonlyArray<Pcb3dElement> = [
	'Component Model',
	'Via',
	'Silkscreen',
	'Wire In Signal Layer',
];

export interface DetectedBoardRegion {
	id: string;
	label: string;
	minX: number;
	minY: number;
	maxX: number;
	maxY: number;
	widthMm: number;
	heightMm: number;
	centerX: number;
	centerY: number;
	areaMm2: number;
	polygon: Array<[number, number]>;
	designators: Array<string>;
	componentCount: number;
}

export interface WireBoardRegion extends DetectedBoardRegion {
	selected: boolean;
}

export interface FusionSyncOptions {
	host: string;
	port: number;
	exportElements: Array<Pcb3dElement>;
	modelMode: Pcb3dModelMode;
	autoGenerateModels: boolean;
	exportByOutline: boolean;
	splitMultiBoards: boolean;
	selectedBoardIds: Array<string>;
	autoEnableBidiAfterExport: boolean;
	importMode: ImportMode;
	upAxis: UpAxisMode;
	constraintMode: FusionConstraintMode;
	groundBoard: boolean;
	captureMode: CaptureMode;
	captureDelay: number;
	singleCapture: boolean;
	replaceExisting: boolean;
	askOnExport: boolean;
	offsetX: number;
	offsetY: number;
	offsetZ: number;
	rotX: number;
	rotY: number;
	rotZ: number;
}

export interface FusionWireOptions {
	importMode: ImportMode;
	upAxis: UpAxisMode;
	constraintMode: FusionConstraintMode;
	groundBoard: boolean;
	exportByOutline: boolean;
	splitMultiBoards: boolean;
	captureMode: CaptureMode;
	captureDelay: number;
	singleCapture: boolean;
	replaceExisting: boolean;
	offsetX: number;
	offsetY: number;
	offsetZ: number;
	rotX: number;
	rotY: number;
	rotZ: number;
}

export interface SyncLogEntry {
	id: number;
	time: string;
	timestampIso: string;
	level: 'info' | 'success' | 'warn' | 'error';
	message: string;
	detail?: string;
}

export interface WsTraceEntry {
	seq: number;
	timestampIso: string;
	direction: 'EDA->FUSION' | 'FUSION->EDA';
	msgType: string;
	summary: string;
}

export interface ExportAttemptReport {
	startedAtIso: string;
	finishedAtIso?: string;
	status: 'running' | 'success' | 'failed';
	filename?: string;
	stepBytes?: number;
	totalChunks?: number;
	elementList?: Array<string>;
	modelMode?: string;
	constraintMode?: string;
	selectedBoards?: number;
	totalBoards?: number;
	componentCount?: number;
	timingsMs: {
		scanOutlines?: number;
		get3DFile?: number;
		readBuffer?: number;
		uploadChunks?: number;
		fusionImport?: number;
		total?: number;
	};
	error?: string;
	errorStack?: string;
}

export interface FusionLogsReply {
	logFile: string;
	lines: Array<string>;
	totalLines: number;
	truncated: boolean;
	stats?: Record<string, unknown>;
	diagnostics?: Record<string, unknown>;
}

export interface RuntimeStateSnapshot {
	version: string;
	wsConnected: boolean;
	wsAddress: string;
	bidirectional: boolean;
	isExporting: boolean;
	uploadProgressPct: number;
	uploadStage: string;
	mappedCount: number;
	totalComponentCount: number;
	fusionVersion: string;
	fusionAddinVersion: string;
	fusionActiveDocument: string;
	fusionDesignType: string;
	constraintSummary: string;
	detectedBoards: Array<DetectedBoardRegion>;
	totalLogCount: number;
	lastError: string;
	options: FusionSyncOptions;
	logs: Array<SyncLogEntry>;
}

export interface PanelActionMessage {
	action:
		| 'save'
		| 'save_silent'
		| 'export'
		| 'scan_outlines'
		| 'apply_constraints'
		| 'export_logs'
		| 'connect'
		| 'disconnect'
		| 'enable_bidi'
		| 'disable_bidi'
		| 'download_script'
		| 'about'
		| 'ping'
		| 'clear_logs'
		| 'cancel_export'
		| 'cancel';
	actionId?: string;
	nonce?: string;
	options?: Partial<FusionSyncOptions>;
	closeAfter?: boolean;
}

export interface MappedComponentEntry {
	designator: string;
	fusion360Name: string;
}

export interface EdaComponentPose {
	designator: string;
	x: number;
	y: number;
	rotation: number;
}
