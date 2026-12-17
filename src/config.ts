import type {
	CaptureMode,
	FusionConstraintMode,
	FusionSyncOptions,
	FusionWireOptions,
	ImportMode,
	Pcb3dElement,
	Pcb3dModelMode,
	UpAxisMode,
} from './types';
import { ALL_PCB_3D_ELEMENTS, STORAGE_KEY_OPTIONS } from './types';

export const DEFAULT_OPTIONS: FusionSyncOptions = {
	host: '127.0.0.1',
	port: 8767,
	exportElements: ['Component Model'],
	modelMode: 'Parts',
	autoGenerateModels: true,
	exportByOutline: false,
	splitMultiBoards: false,
	selectedBoardIds: [],
	autoEnableBidiAfterExport: true,
	importMode: 'active',
	upAxis: 'auto',
	constraintMode: 'rigid',
	groundBoard: false,
	captureMode: 'end',
	captureDelay: 3,
	singleCapture: true,
	replaceExisting: false,
	askOnExport: true,
	offsetX: 0,
	offsetY: 0,
	offsetZ: 0,
	rotX: 0,
	rotY: 0,
	rotZ: 0,
};

function finiteOr(value: unknown, fallback: number): number {
	const parsed = typeof value === 'number' ? value : Number.parseFloat(String(value ?? '').replace(',', '.'));
	return Number.isFinite(parsed) ? parsed : fallback;
}

function clampPort(value: unknown, fallback: number): number {
	const port = Math.round(finiteOr(value, fallback));
	if (port < 1024 || port > 65535) {
		return fallback;
	}
	return port;
}

function normalizeHost(value: unknown): string {
	const raw = String(value ?? '').trim();
	if (!raw) {
		return DEFAULT_OPTIONS.host;
	}
	const stripped = raw.replace(/^wss?:\/\//i, '').split('/')[0].split(':')[0].trim();
	return stripped || DEFAULT_OPTIONS.host;
}

function normalizeElements(value: unknown): Array<Pcb3dElement> {
	if (!Array.isArray(value)) {
		return [...DEFAULT_OPTIONS.exportElements];
	}
	const allowed = new Set<string>(ALL_PCB_3D_ELEMENTS);
	const out: Array<Pcb3dElement> = [];
	for (const item of value) {
		const str = String(item);
		if (allowed.has(str) && !out.includes(str as Pcb3dElement)) {
			out.push(str as Pcb3dElement);
		}
	}
	return out;
}

function normalizeStringArray(value: unknown): Array<string> {
	if (!Array.isArray(value)) {
		return [];
	}
	const out: Array<string> = [];
	for (const item of value) {
		const str = String(item ?? '').trim();
		if (str && !out.includes(str)) {
			out.push(str);
		}
	}
	return out;
}

function normalizeModelMode(value: unknown): Pcb3dModelMode {
	return value === 'Outfit' ? 'Outfit' : 'Parts';
}

function normalizeImportMode(value: unknown): ImportMode {
	return value === 'new' ? 'new' : 'active';
}

function normalizeUpAxis(value: unknown): UpAxisMode {
	if (value === 'y' || value === 'z') {
		return value;
	}
	return 'auto';
}

function normalizeConstraintMode(value: unknown): FusionConstraintMode {
	if (value === 'rigid' || value === 'none') {
		return value;
	}
	return 'planar';
}

function normalizeCaptureMode(value: unknown): CaptureMode {
	if (value === 'auto' || value === 'off') {
		return value;
	}
	return 'end';
}

export function normalizeOptions(raw?: Partial<FusionSyncOptions> | null): FusionSyncOptions {
	const src = raw && typeof raw === 'object' ? raw : {};
	return {
		host: normalizeHost(src.host ?? DEFAULT_OPTIONS.host),
		port: clampPort(src.port, DEFAULT_OPTIONS.port),
		exportElements: normalizeElements(src.exportElements),
		modelMode: normalizeModelMode(src.modelMode),
		autoGenerateModels: src.autoGenerateModels !== undefined
			? Boolean(src.autoGenerateModels)
			: DEFAULT_OPTIONS.autoGenerateModels,
		exportByOutline: src.exportByOutline !== undefined
			? Boolean(src.exportByOutline)
			: DEFAULT_OPTIONS.exportByOutline,
		splitMultiBoards: src.splitMultiBoards !== undefined
			? Boolean(src.splitMultiBoards)
			: DEFAULT_OPTIONS.splitMultiBoards,
		selectedBoardIds: normalizeStringArray(src.selectedBoardIds),
		autoEnableBidiAfterExport: src.autoEnableBidiAfterExport !== undefined
			? Boolean(src.autoEnableBidiAfterExport)
			: DEFAULT_OPTIONS.autoEnableBidiAfterExport,
		importMode: normalizeImportMode(src.importMode),
		upAxis: normalizeUpAxis(src.upAxis),
		constraintMode: normalizeConstraintMode(src.constraintMode),
		groundBoard: src.groundBoard !== undefined ? Boolean(src.groundBoard) : DEFAULT_OPTIONS.groundBoard,
		captureMode: normalizeCaptureMode(src.captureMode),
		captureDelay: Math.max(0.5, finiteOr(src.captureDelay, DEFAULT_OPTIONS.captureDelay)),
		singleCapture: src.singleCapture !== undefined ? Boolean(src.singleCapture) : DEFAULT_OPTIONS.singleCapture,
		replaceExisting: src.replaceExisting !== undefined ? Boolean(src.replaceExisting) : DEFAULT_OPTIONS.replaceExisting,
		askOnExport: src.askOnExport !== undefined ? Boolean(src.askOnExport) : DEFAULT_OPTIONS.askOnExport,
		offsetX: finiteOr(src.offsetX, 0),
		offsetY: finiteOr(src.offsetY, 0),
		offsetZ: finiteOr(src.offsetZ, 0),
		rotX: finiteOr(src.rotX, 0),
		rotY: finiteOr(src.rotY, 0),
		rotZ: finiteOr(src.rotZ, 0),
	};
}

export function loadOptions(): FusionSyncOptions {
	try {
		const stored = eda.sys_Storage.getExtensionUserConfig(STORAGE_KEY_OPTIONS);
		return normalizeOptions(stored as Partial<FusionSyncOptions> | null);
	}
	catch {
		return {
			...DEFAULT_OPTIONS,
			exportElements: [...DEFAULT_OPTIONS.exportElements],
			selectedBoardIds: [],
		};
	}
}

export async function saveOptions(options: Partial<FusionSyncOptions>): Promise<FusionSyncOptions> {
	const normalized = normalizeOptions({ ...loadOptions(), ...options });
	try {
		await eda.sys_Storage.setExtensionUserConfig(STORAGE_KEY_OPTIONS, normalized);
	}
	catch (err) {
		console.error('[JlcEdaMcad] Failed to persist options:', err);
	}
	return normalized;
}

export function toWireOptions(options: FusionSyncOptions): FusionWireOptions {
	return {
		importMode: options.importMode,
		upAxis: options.upAxis,
		constraintMode: options.constraintMode,
		groundBoard: options.groundBoard,
		exportByOutline: options.exportByOutline,
		splitMultiBoards: options.splitMultiBoards,
		captureMode: options.captureMode,
		captureDelay: options.captureDelay,
		singleCapture: options.singleCapture,
		replaceExisting: options.replaceExisting,
		offsetX: options.offsetX,
		offsetY: options.offsetY,
		offsetZ: options.offsetZ,
		rotX: options.rotX,
		rotY: options.rotY,
		rotZ: options.rotZ,
	};
}

export function buildWsAddress(options: Pick<FusionSyncOptions, 'host' | 'port'>): string {
	return `ws://${options.host}:${options.port}`;
}
