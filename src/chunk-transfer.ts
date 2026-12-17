import type { EdaComponentPose, FusionWireOptions, WireBoardRegion } from './types';
import { CHUNK_SIZE } from './types';

export function uint8ArrayToBase64(bytes: Uint8Array): string {
	const sliceLen = 8192;
	const parts: Array<string> = [];
	for (let i = 0; i < bytes.length; i += sliceLen) {
		const end = Math.min(i + sliceLen, bytes.length);
		const sub = bytes.subarray(i, end);
		parts.push(String.fromCharCode.apply(null, sub as unknown as Array<number>));
	}
	return btoa(parts.join(''));
}

export function arrayBufferToBase64(buffer: ArrayBuffer): string {
	return uint8ArrayToBase64(new Uint8Array(buffer));
}

export async function readBlobAsArrayBuffer(blob: Blob): Promise<ArrayBuffer> {
	if (typeof blob.arrayBuffer === 'function') {
		return await blob.arrayBuffer();
	}
	return await new Promise<ArrayBuffer>((resolve, reject) => {
		const reader = new FileReader();
		reader.onload = () => {
			if (reader.result instanceof ArrayBuffer) {
				resolve(reader.result);
			}
			else {
				reject(new Error('FileReader did not return an ArrayBuffer'));
			}
		};
		reader.onerror = () => reject(reader.error || new Error('Failed to read STEP file'));
		reader.readAsArrayBuffer(blob);
	});
}

export function sanitizeStepFilename(rawName: string): string {
	const cleaned = rawName.trim().replace(/[^\w.-]+/g, '_');
	const base = cleaned || 'pcbModel';
	return base.toLowerCase().endsWith('.step') || base.toLowerCase().endsWith('.stp')
		? base
		: `${base}.step`;
}

export interface ChunkSendTelemetry {
	index: number;
	totalChunks: number;
	rawBytes: number;
	base64Len: number;
	windowWaitMs: number;
	encodeMs: number;
	sendMs: number;
	elapsedTotalMs: number;
	sentBytesTotal: number;
}

export interface ChunkUploadSummary {
	sessionId: string;
	totalBytes: number;
	totalChunks: number;
	elapsedMs: number;
	sumWindowWaitMs: number;
	sumEncodeMs: number;
	sumSendMs: number;
	avgKBps: number;
	avgMBps: number;
	slowChunks: Array<{ index: number; windowWaitMs: number; encodeMs: number; sendMs: number }>;
}

export interface ChunkTransferContext {
	buffer: ArrayBuffer;
	filename: string;
	options: FusionWireOptions;
	componentDesignators?: Array<string>;
	componentPoses?: Array<EdaComponentPose>;
	boardRegions?: Array<WireBoardRegion>;
	isConnected: () => boolean;
	isCancelled?: () => boolean;
	sendJson: (payload: Record<string, unknown>) => boolean;
	waitForWindow?: (sentCount: number) => Promise<void>;
	onSessionStarted?: (sessionId: string, totalChunks: number) => void;
	onChunkSent?: (index: number, totalChunks: number) => void;
	onChunkTelemetry?: (stats: ChunkSendTelemetry) => void;
	onUploadSummary?: (summary: ChunkUploadSummary) => void;
}

export async function sendStepFileChunked(ctx: ChunkTransferContext): Promise<string> {
	const sessionId = `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
	const totalSize = ctx.buffer.byteLength;
	const totalChunks = Math.max(1, Math.ceil(totalSize / CHUNK_SIZE));
	const tStart = Date.now();
	let sumWindowWaitMs = 0;
	let sumEncodeMs = 0;
	let sumSendMs = 0;
	let sentBytesTotal = 0;
	const slowChunks: Array<{ index: number; windowWaitMs: number; encodeMs: number; sendMs: number }> = [];

	ctx.onSessionStarted?.(sessionId, totalChunks);

	const startedOk = ctx.sendJson({
		type: 'file_upload_start',
		sessionId,
		filename: ctx.filename,
		totalSize,
		totalChunks,
		options: ctx.options,
		componentDesignators: ctx.componentDesignators ?? [],
		componentPoses: ctx.componentPoses ?? [],
		boardRegions: ctx.boardRegions ?? [],
	});
	if (!startedOk) {
		throw new Error('WebSocket 发送 file_upload_start 失败');
	}

	await new Promise<void>(resolve => setTimeout(resolve, 25));

	for (let i = 0; i < totalChunks; i++) {
		if (ctx.isCancelled?.()) {
			throw new Error('导出已被用户取消');
		}
		if (!ctx.isConnected()) {
			throw new Error('WebSocket 在分片上传过程中断开连接');
		}
		let windowWaitMs = 0;
		if (ctx.waitForWindow) {
			const tW0 = Date.now();
			await ctx.waitForWindow(i);
			windowWaitMs = Date.now() - tW0;
		}
		if (ctx.isCancelled?.()) {
			throw new Error('导出已被用户取消');
		}
		const start = i * CHUNK_SIZE;
		const end = Math.min(start + CHUNK_SIZE, totalSize);
		const rawBytes = end - start;
		// Zero-copy Uint8Array view over ArrayBuffer
		const tEnc0 = Date.now();
		const chunkView = new Uint8Array(ctx.buffer, start, rawBytes);
		const data = uint8ArrayToBase64(chunkView);
		const encodeMs = Date.now() - tEnc0;

		const tSend0 = Date.now();
		const sentOk = ctx.sendJson({
			type: 'file_upload_chunk',
			sessionId,
			index: i,
			data,
		});
		const sendMs = Date.now() - tSend0;
		if (!sentOk) {
			throw new Error(`分片 ${i + 1}/${totalChunks} 发送失败（WebSocket 已断开）`);
		}

		sumWindowWaitMs += windowWaitMs;
		sumEncodeMs += encodeMs;
		sumSendMs += sendMs;
		sentBytesTotal += rawBytes;
		if ((windowWaitMs >= 200 || encodeMs >= 100 || sendMs >= 100) && slowChunks.length < 20) {
			slowChunks.push({ index: i + 1, windowWaitMs, encodeMs, sendMs });
		}

		ctx.onChunkTelemetry?.({
			index: i,
			totalChunks,
			rawBytes,
			base64Len: data.length,
			windowWaitMs,
			encodeMs,
			sendMs,
			elapsedTotalMs: Math.max(1, Date.now() - tStart),
			sentBytesTotal,
		});
		ctx.onChunkSent?.(i, totalChunks);

		if (i % 2 === 1) {
			await new Promise<void>(resolve => setTimeout(resolve, 0));
		}
	}

	const elapsedMs = Math.max(1, Date.now() - tStart);
	const elapsedSec = elapsedMs / 1000;
	ctx.onUploadSummary?.({
		sessionId,
		totalBytes: totalSize,
		totalChunks,
		elapsedMs,
		sumWindowWaitMs,
		sumEncodeMs,
		sumSendMs,
		avgKBps: (totalSize / 1024) / elapsedSec,
		avgMBps: (totalSize / 1048576) / elapsedSec,
		slowChunks,
	});

	return sessionId;
}
