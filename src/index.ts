/**
 * 嘉立创EDA-Fusion360机电协同扩展入口文件
 *
 * 导出的方法名与 `extension.json` 中 `headerMenus[].menuItems[].registerFn` 一一对应。
 */
import { syncController } from './sync-controller';

// eslint-disable-next-line unused-imports/no-unused-vars
export function activate(status?: 'onStartupFinished', arg?: string): void {
	syncController.init();
}

export async function exportToFusion360(): Promise<void> {
	await syncController.exportToFusion360();
}

export async function openControlPanel(): Promise<void> {
	await syncController.openPanel('panel');
}

export async function openSettingsPanel(): Promise<void> {
	await syncController.openPanel('settings');
}

export async function enableBidirectional(): Promise<void> {
	await syncController.enableBidirectional();
}

export function disableBidirectional(): void {
	syncController.disableBidirectional(false);
}

export async function connectFusion360(): Promise<void> {
	await syncController.connect(false);
}

export function disconnectFusion360(): void {
	syncController.disconnect(false);
}

export async function downloadFusionScript(): Promise<void> {
	await syncController.downloadFusionScript();
}

export async function exportLogs(): Promise<void> {
	await syncController.exportDiagnosticLogs();
}

export function about(): void {
	syncController.showAbout();
}
