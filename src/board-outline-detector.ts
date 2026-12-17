/**
 * PCB 板框识别模块（基于官方 easyeda/eext-board-outline-splitter 核心算法重写）
 *
 * 官方实测采集链路（详见 eext-board-outline-splitter/src/core/eda/outline-read.ts）：
 * 1. 通过 `eda.pcb_PrimitivePolyline.getAll(undefined, 11)` 枚举板框层 (Layer 11) 全部图元 ID
 *    （`pcb_PrimitiveRegion.getAll` 取不到板框 Region，且 `getAll` 视图下的代理对象缺少 `getState_ComplexPolygon`）；
 * 2. 通过 `pcb_SelectControl.doSelectPrimitives(ids)` -> `getAllSelectedPrimitives()` 获取真实图元对象
 *    （并在 finally 中恢复用户原选区，不干扰画布操作）；
 * 3. 真实对象按 `getState_PrimitiveType()` 与 `getState_RegionName()` 精确区分：
 *    - `Region` + `'Board Outline'` -> 外轮廓，使用 `getState_ComplexPolygon().getSource()` + `getPrimitivesBBox([id])`；
 *    - `Region` + `'Board Cutout'` -> 内部挖孔，归属到最小包含它的板框；
 *    - 非 Region 的 `Polyline`/`Arc`/`Line` -> 交给线条闭合判定与端点图拟合 (`recognizeLoops`, 5 mil 容差)；
 * 4. 必要时补充顶层 (Layer 1) 无网络线条（使用 `getAll()` 后手动过滤 `layer === 1 && !net`）拟合手绘板框；
 * 5. `parsePolygonSource` 严格采用官方实测几何规则：`R` 的 height 沿 `-y`、`ARC`/`CARC` 参数序 `(arcAngle, endX, endY)` 与 `+sgn` 圆心侧。
 */
import type { DetectedBoardRegion, EdaComponentPose } from './types';
import { MIL_TO_MM } from './types';

const BOARD_OUTLINE_LAYER = 11 as TPCB_LayersOfLine;
const TOP_LAYER = 1;
const EPS_MIL = 0.01;
const SINGLE_POLYLINE_CLOSE_TOL_MIL = 15;
const MULTI_SEGMENT_SNAP_TOL_MIL = 5;
const MIN_LOOP_AREA_MM2 = 1.0;
const EDGE_COMPONENT_MARGIN_MM = 6.0;

type Point2D = [number, number];

export interface MilPoint {
	x: number;
	y: number;
}

export interface MilBBox {
	minX: number;
	minY: number;
	maxX: number;
	maxY: number;
}

export type PolygonSource = Array<string | number>;

export interface OutlineLoop {
	points: Array<MilPoint>;
	bbox: MilBBox;
	sourceIds: Array<string>;
	origin: 'region_outline' | 'region_cutout' | 'layer11_line' | 'layer1_line';
}

export interface FitSegment {
	id: string;
	points: Array<MilPoint>;
}

interface RawBoardRegion {
	id: string;
	kind: 'outline' | 'cutout';
	source: PolygonSource;
	bbox: MilBBox;
}

interface RawLineSeg {
	id: string;
	src?: PolygonSource;
	points: Array<MilPoint>;
}

export interface PolylineScanDebugItem {
	primitiveId: string;
	method: 'region_select' | 'layer11_line' | 'layer1_line' | 'cutout' | 'skipped';
	pointCount: number;
	officialSizeMm?: string;
	parsedSizeMm?: string;
	rawSourcePreview: string;
}

export interface BoardOutlineScanResult {
	regions: Array<DetectedBoardRegion>;
	components: Array<EdaComponentPose>;
	yCoordMode: 'official_splitter_mil';
	rawCounts: {
		lines: number;
		arcs: number;
		polylines: number;
		regions: number;
		fills: number;
		usedFullFallback: boolean;
		cutouts: number;
		warnings: Array<string>;
	};
	polylineDebug: Array<PolylineScanDebugItem>;
}

interface DynamicSelectedPrimitive {
	getState_PrimitiveId?: () => string;
	getState_PrimitiveType?: () => string;
	getState_RegionName?: () => string;
	getState_ComplexPolygon?: () => { getSource?: () => unknown } | undefined;
	getState_Polygon?: () => { getSource?: () => unknown; polygon?: unknown } | undefined;
	getState_StartX?: () => number;
	getState_StartY?: () => number;
	getState_EndX?: () => number;
	getState_EndY?: () => number;
	getState_ArcAngle?: () => number;
	getState_Layer?: () => number;
	getState_Net?: () => string | undefined;
}

function round2(v: number): number {
	return Math.round(v * 100) / 100;
}

function asNum(v: unknown): number {
	return typeof v === 'number' && Number.isFinite(v) ? v : Number.NaN;
}

function isNum(v: unknown): v is number {
	return typeof v === 'number' && Number.isFinite(v);
}

// ==================== Geometry Helpers (eext-board-outline-splitter/src/core/geometry.ts) ====================

export function bboxOf(points: Array<MilPoint>): MilBBox {
	if (points.length === 0) {
		return { minX: 0, minY: 0, maxX: 0, maxY: 0 };
	}
	let minX = points[0].x;
	let minY = points[0].y;
	let maxX = points[0].x;
	let maxY = points[0].y;
	for (const p of points) {
		if (p.x < minX) {
			minX = p.x;
		}
		if (p.x > maxX) {
			maxX = p.x;
		}
		if (p.y < minY) {
			minY = p.y;
		}
		if (p.y > maxY) {
			maxY = p.y;
		}
	}
	return { minX, minY, maxX, maxY };
}

function bboxCenter(b: MilBBox): MilPoint {
	return { x: (b.minX + b.maxX) / 2, y: (b.minY + b.maxY) / 2 };
}

function bboxContainsBox(outer: MilBBox, inner: MilBBox, eps = EPS_MIL): boolean {
	return (
		inner.minX > outer.minX + eps
		&& inner.maxX < outer.maxX - eps
		&& inner.minY > outer.minY + eps
		&& inner.maxY < outer.maxY - eps
	);
}

function isPointOnSegment(p: MilPoint, a: MilPoint, b: MilPoint, eps = EPS_MIL): boolean {
	const cross = (b.x - a.x) * (p.y - a.y) - (b.y - a.y) * (p.x - a.x);
	if (Math.abs(cross) > eps * Math.max(1, Math.hypot(b.x - a.x, b.y - a.y))) {
		return false;
	}
	const dot = (p.x - a.x) * (b.x - a.x) + (p.y - a.y) * (b.y - a.y);
	if (dot < -eps) {
		return false;
	}
	const len2 = (b.x - a.x) ** 2 + (b.y - a.y) ** 2;
	return dot <= len2 + eps;
}

function pointInRing(p: MilPoint, ring: Array<MilPoint>): boolean {
	const n = ring.length;
	if (n < 3) {
		return false;
	}
	let inside = false;
	for (let i = 0, j = n - 1; i < n; j = i++) {
		const pi = ring[i];
		const pj = ring[j];
		if (isPointOnSegment(p, pj, pi)) {
			return true;
		}
		if ((pi.y > p.y) !== (pj.y > p.y)) {
			const xCross = ((pj.x - pi.x) * (p.y - pi.y)) / (pj.y - pi.y) + pi.x;
			if (p.x < xCross) {
				inside = !inside;
			}
		}
	}
	return inside;
}

function pointInBoardMil(p: MilPoint, outer: Array<MilPoint>, holes: Array<Array<MilPoint>>): boolean {
	if (!pointInRing(p, outer)) {
		return false;
	}
	for (const h of holes) {
		if (pointInRing(p, h)) {
			return false;
		}
	}
	return true;
}

function polygonContainsPolygon(outer: Array<MilPoint>, inner: Array<MilPoint>): boolean {
	if (inner.length === 0) {
		return false;
	}
	for (const p of inner) {
		if (!pointInRing(p, outer)) {
			return false;
		}
	}
	return true;
}

function ringArea(points: Array<MilPoint>): number {
	let a = 0;
	for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
		a += (points[j].x + points[i].x) * (points[j].y - points[i].y);
	}
	return Math.abs(a / 2);
}

/** 独立 Arc 图元离散（含起终点），与 eext-board-outline-splitter/src/core/geometry.ts 一致 */
export function discretizeArcWithEnds(
	start: MilPoint,
	end: MilPoint,
	angleDeg: number,
	segmentsPerCircle = 36,
): Array<MilPoint> {
	const chordDx = end.x - start.x;
	const chordDy = end.y - start.y;
	const chord = Math.hypot(chordDx, chordDy);
	if (chord < EPS_MIL) {
		return [start];
	}
	const absAng = (Math.abs(angleDeg) * Math.PI) / 180;
	if (absAng < EPS_MIL) {
		return [start, end];
	}
	const sinHalf = Math.sin(absAng / 2);
	if (Math.abs(sinHalf) < 1e-6) {
		return [start, end];
	}

	const radius = chord / (2 * sinHalf);
	const mx = (start.x + end.x) / 2;
	const my = (start.y + end.y) / 2;
	const perpX = -chordDy / chord;
	const perpY = chordDx / chord;
	const centerDist = radius * Math.cos(absAng / 2);
	const sign = angleDeg > 0 ? 1 : -1;
	const cx = mx + sign * perpX * centerDist;
	const cy = my + sign * perpY * centerDist;

	const sa = Math.atan2(start.y - cy, start.x - cx);
	const n = Math.max(2, Math.ceil((absAng / (2 * Math.PI)) * segmentsPerCircle));
	const pts: Array<MilPoint> = [];
	for (let i = 0; i <= n; i++) {
		const t = i / n;
		const a = sa + sign * absAng * t;
		pts.push({ x: cx + radius * Math.cos(a), y: cy + radius * Math.sin(a) });
	}
	return pts;
}

// ==================== Polygon Source Parser (eext-board-outline-splitter/src/core/polygon-parse.ts) ====================

function discretizePathArc(start: MilPoint, end: MilPoint, sweepDeg: number): Array<MilPoint> {
	if (!start || [start.x, start.y, end?.x, end?.y, sweepDeg].some(v => typeof v !== 'number' || Number.isNaN(v))) {
		return [];
	}
	const sweep = (sweepDeg * Math.PI) / 180;
	if (Math.abs(sweep) < 1e-9) {
		return [end];
	}
	const dx = end.x - start.x;
	const dy = end.y - start.y;
	const chord = Math.hypot(dx, dy);
	if (chord < 1e-9) {
		return [end];
	}
	const half = sweep / 2;
	const sinHalf = Math.sin(half);
	if (Math.abs(sinHalf) < 1e-6) {
		return [end];
	}
	const r = Math.abs(chord / (2 * sinHalf));
	const mx = (start.x + end.x) / 2;
	const my = (start.y + end.y) / 2;
	const nx = -dy / chord;
	const ny = dx / chord;
	const off = r * Math.cos(half);
	const sgn = sweep >= 0 ? 1 : -1;
	const cx = mx + nx * off * sgn;
	const cy = my + ny * off * sgn;
	const a0 = Math.atan2(start.y - cy, start.x - cx);
	const nSteps = Math.max(4, Math.ceil(Math.abs(sweepDeg) / 10));
	const pts: Array<MilPoint> = [];
	for (let k = 1; k <= nSteps; k++) {
		const a = a0 + sweep * (k / nSteps);
		pts.push({ x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) });
	}
	return pts;
}

function discretizeBezier(p0: MilPoint, c1: MilPoint, c2: MilPoint, p3: MilPoint): Array<MilPoint> {
	const nSteps = 16;
	const pts: Array<MilPoint> = [];
	for (let k = 1; k <= nSteps; k++) {
		const t = k / nSteps;
		const mt = 1 - t;
		pts.push({
			x: mt * mt * mt * p0.x + 3 * mt * mt * t * c1.x + 3 * mt * t * t * c2.x + t * t * t * p3.x,
			y: mt * mt * mt * p0.y + 3 * mt * mt * t * c1.y + 3 * mt * t * t * c2.y + t * t * t * p3.y,
		});
	}
	return pts;
}

function dedupeClose(pts: Array<MilPoint>): Array<MilPoint> {
	if (pts.length > 1) {
		const a = pts[0];
		const b = pts[pts.length - 1];
		if (Math.abs(a.x - b.x) < 1e-6 && Math.abs(a.y - b.y) < 1e-6) {
			pts.pop();
		}
	}
	return pts;
}

function rectPoints(src: PolygonSource): Array<MilPoint> {
	const x = asNum(src[1]);
	const y = asNum(src[2]);
	const w = asNum(src[3]);
	const h = asNum(src[4]);
	const rot = asNum(src[5]);
	if ([x, y, w, h].some(Number.isNaN)) {
		return [];
	}
	// 官方实测确定：R 的 height 沿 -y 方向
	let pts: Array<MilPoint> = [
		{ x, y },
		{ x: x + w, y },
		{ x: x + w, y: y - h },
		{ x, y: y - h },
	];
	if (!Number.isNaN(rot) && Math.abs(rot) > 1e-6) {
		const cx = x + w / 2;
		const cy = y - h / 2;
		const rad = (rot * Math.PI) / 180;
		const cos = Math.cos(rad);
		const sin = Math.sin(rad);
		pts = pts.map(p => ({
			x: cx + (p.x - cx) * cos - (p.y - cy) * sin,
			y: cy + (p.x - cx) * sin + (p.y - cy) * cos,
		}));
	}
	return pts;
}

function circlePoints(src: PolygonSource): Array<MilPoint> {
	const cx = asNum(src[1]);
	const cy = asNum(src[2]);
	const r = asNum(src[3]);
	if ([cx, cy, r].some(Number.isNaN) || r <= 0) {
		return [];
	}
	const nSteps = 72;
	const pts: Array<MilPoint> = [];
	for (let i = 0; i < nSteps; i++) {
		const a = (i / nSteps) * Math.PI * 2;
		pts.push({ x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) });
	}
	return pts;
}

function pathPoints(src: PolygonSource): Array<MilPoint> {
	const pts: Array<MilPoint> = [];
	let i = 0;
	const x0 = asNum(src[0]);
	const y0 = asNum(src[1]);
	if (!Number.isNaN(x0) && !Number.isNaN(y0)) {
		pts.push({ x: x0, y: y0 });
		i = 2;
	}
	const last = (): MilPoint => pts[pts.length - 1];

	while (i < src.length) {
		const cmd = src[i];
		i += 1;
		if (cmd === 'L') {
			while (i + 1 < src.length && isNum(src[i]) && isNum(src[i + 1])) {
				pts.push({ x: src[i] as number, y: src[i + 1] as number });
				i += 2;
			}
		}
		else if (cmd === 'ARC' || cmd === 'CARC') {
			// 官方实测确定：参数顺序 = (arcAngle, endX, endY)
			const ang = src[i];
			const ex = src[i + 1];
			const ey = src[i + 2];
			i += 3;
			if (isNum(ang) && isNum(ex) && isNum(ey) && pts.length > 0) {
				pts.push(...discretizePathArc(last(), { x: ex, y: ey }, ang));
			}
		}
		else if (cmd === 'C') {
			while (i + 5 < src.length && [0, 1, 2, 3, 4, 5].every(k => isNum(src[i + k]))) {
				const c1 = { x: src[i] as number, y: src[i + 1] as number };
				const c2 = { x: src[i + 2] as number, y: src[i + 3] as number };
				const end = { x: src[i + 4] as number, y: src[i + 5] as number };
				i += 6;
				if (pts.length > 0) {
					pts.push(...discretizeBezier(last(), c1, c2, end));
				}
			}
		}
		else {
			break;
		}
	}
	return dedupeClose(pts);
}

/** 将 TPCB_PolygonSourceArray 命令流解析为有序顶点环（首尾不重复，mil 坐标） */
export function parsePolygonSource(src: unknown): Array<MilPoint> {
	if (!Array.isArray(src) || src.length === 0) {
		return [];
	}
	if (Array.isArray(src[0])) {
		// ComplexPolygon 偶发嵌套数组时取首个有效子环
		for (const sub of src) {
			const parsed = parsePolygonSource(sub);
			if (parsed.length >= 3) {
				return parsed;
			}
		}
		return [];
	}
	const flat = src as PolygonSource;
	const head = flat[0];
	if (head === 'R') {
		return rectPoints(flat);
	}
	if (head === 'CIRCLE') {
		return circlePoints(flat);
	}
	return pathPoints(flat);
}

function flattenPolygonSources(src: unknown): Array<PolygonSource> {
	if (!Array.isArray(src) || src.length === 0) {
		return [];
	}
	if (Array.isArray(src[0])) {
		const out: Array<PolygonSource> = [];
		for (const sub of src) {
			out.push(...flattenPolygonSources(sub));
		}
		return out;
	}
	return [src as PolygonSource];
}

// ==================== Multi-Segment Loop Fitting (eext-board-outline-splitter/src/core/outline-fit.ts) ====================

interface GraphEdge {
	segId: string;
	from: number;
	to: number;
	mid: Array<MilPoint>;
}

function sameSnapMil(a: MilPoint, b: MilPoint): boolean {
	return Math.hypot(a.x - b.x, a.y - b.y) < MULTI_SEGMENT_SNAP_TOL_MIL;
}

function traceRing(
	start: number,
	adj: Map<number, Array<GraphEdge>>,
	vPts: Array<MilPoint>,
): { points: Array<MilPoint>; usedEdges: Array<GraphEdge> } {
	const usedEdges: Array<GraphEdge> = [];
	const usedSet = new Set<GraphEdge>();
	const pts: Array<MilPoint> = [vPts[start]];
	let cur = start;
	for (let guard = 0; guard < 100000; guard++) {
		const edges = adj.get(cur) ?? [];
		const e = edges.find(x => !usedSet.has(x));
		if (!e) {
			break;
		}
		usedSet.add(e);
		usedEdges.push(e);
		const forward = e.from === cur;
		const next = forward ? e.to : e.from;
		const mid = forward ? e.mid : [...e.mid].reverse();
		pts.push(...mid, vPts[next]);
		cur = next;
		if (cur === start) {
			break;
		}
	}
	if (pts.length > 1 && sameSnapMil(pts[0], pts[pts.length - 1])) {
		pts.pop();
	}
	return { points: pts, usedEdges };
}

/** 端点吸附（5 mil）+ 无向图全度数=2 连通分量拟合闭合环 */
export function recognizeLoops(
	segments: Array<FitSegment>,
	origin: OutlineLoop['origin'] = 'layer11_line',
): { loops: Array<OutlineLoop>; warnings: Array<string> } {
	const warnings: Array<string> = [];
	const loops: Array<OutlineLoop> = [];
	if (segments.length === 0) {
		return { loops, warnings };
	}

	const vPts: Array<MilPoint> = [];
	const getV = (p: MilPoint): number => {
		for (let i = 0; i < vPts.length; i++) {
			if (Math.hypot(vPts[i].x - p.x, vPts[i].y - p.y) < MULTI_SEGMENT_SNAP_TOL_MIL) {
				return i;
			}
		}
		vPts.push(p);
		return vPts.length - 1;
	};

	const adj = new Map<number, Array<GraphEdge>>();
	const addAdj = (v: number, e: GraphEdge): void => {
		const list = adj.get(v);
		if (list) {
			list.push(e);
		}
		else {
			adj.set(v, [e]);
		}
	};

	for (const seg of segments) {
		if (seg.points.length < 2) {
			warnings.push(`线段 ${seg.id} 点数不足，已跳过`);
			continue;
		}
		const from = getV(seg.points[0]);
		const to = getV(seg.points[seg.points.length - 1]);
		const e: GraphEdge = { segId: seg.id, from, to, mid: seg.points.slice(1, -1) };
		addAdj(from, e);
		addAdj(to, e);
	}

	const visited = new Set<number>();
	for (let start = 0; start < vPts.length; start++) {
		if (visited.has(start)) {
			continue;
		}
		const comp: Array<number> = [];
		const queue = [start];
		visited.add(start);
		while (queue.length > 0) {
			const v = queue.shift()!;
			comp.push(v);
			for (const e of adj.get(v) ?? []) {
				const nb = e.from === v ? e.to : e.from;
				if (!visited.has(nb)) {
					visited.add(nb);
					queue.push(nb);
				}
			}
		}
		const allDeg2 = comp.every(v => (adj.get(v)?.length ?? 0) === 2);
		if (!allDeg2 || comp.length < 2) {
			continue;
		}
		const traced = traceRing(start, adj, vPts);
		if (traced.points.length >= 3) {
			loops.push({
				points: traced.points,
				bbox: bboxOf(traced.points),
				sourceIds: traced.usedEdges.map(e => e.segId),
				origin,
			});
		}
	}
	return { loops, warnings };
}

function rawEnds(src: PolygonSource | undefined | null): { first: MilPoint; last: MilPoint } | null {
	if (!Array.isArray(src)) {
		return null;
	}
	const nums: Array<number> = [];
	for (const t of src) {
		if (typeof t === 'number' && Number.isFinite(t)) {
			nums.push(t);
		}
	}
	if (nums.length < 4) {
		return null;
	}
	return {
		first: { x: nums[0], y: nums[1] },
		last: { x: nums[nums.length - 2], y: nums[nums.length - 1] },
	};
}

function classifyLineGraphic(
	id: string,
	src: PolygonSource | undefined,
	points: Array<MilPoint>,
	origin: OutlineLoop['origin'],
	loops: Array<OutlineLoop>,
	segs: Array<FitSegment>,
): void {
	if (points.length < 2) {
		return;
	}
	const ends = rawEnds(src);
	const endsMeet = ends
		? Math.hypot(ends.first.x - ends.last.x, ends.first.y - ends.last.y) < SINGLE_POLYLINE_CLOSE_TOL_MIL
		: false;
	const isWholeShape = Array.isArray(src) && (src[0] === 'CIRCLE' || src[0] === 'R');
	if (endsMeet || isWholeShape) {
		if (points.length >= 3) {
			loops.push({
				points,
				bbox: bboxOf(points),
				sourceIds: [id],
				origin,
			});
		}
	}
	else {
		segs.push({ id, points });
	}
}

// ==================== EDA Layer-11 & Layer-1 Collection (eext-board-outline-splitter/src/core/eda/outline-read.ts) ====================

async function getPrimitivesBBoxSafe(ids: Array<string>): Promise<MilBBox | undefined> {
	try {
		const bb = await eda.pcb_Primitive.getPrimitivesBBox(ids);
		if (
			bb
			&& typeof bb.minX === 'number'
			&& typeof bb.maxX === 'number'
			&& typeof bb.minY === 'number'
			&& typeof bb.maxY === 'number'
		) {
			return bb;
		}
	}
	catch {
		// Fallback to parsed polygon bbox
	}
	return undefined;
}

async function collectBoardOutlineRegions(): Promise<{
	regions: Array<RawBoardRegion>;
	lineSegs: Array<RawLineSeg>;
	warnings: Array<string>;
	debug: Array<PolylineScanDebugItem>;
	enumeratedIdsCount: number;
}> {
	const warnings: Array<string> = [];
	const lineSegs: Array<RawLineSeg> = [];
	const regions: Array<RawBoardRegion> = [];
	const debug: Array<PolylineScanDebugItem> = [];

	// 1. 枚举 Layer 11 全部图元 ID（官方链路：pcb_PrimitivePolyline.getAll(undefined, 11) 为主，补充 Line/Arc）
	const idSet = new Set<string>();
	const collectIds = (list: unknown): void => {
		if (!Array.isArray(list)) {
			return;
		}
		for (const item of list) {
			try {
				const pid = (item as DynamicSelectedPrimitive)?.getState_PrimitiveId?.();
				if (typeof pid === 'string' && pid.length > 0) {
					idSet.add(pid);
				}
			}
			catch {
				// Ignore invalid item
			}
		}
	};

	try {
		const [polys, lines, arcs] = await Promise.all([
			eda.pcb_PrimitivePolyline.getAll(undefined, BOARD_OUTLINE_LAYER).catch(() => []),
			eda.pcb_PrimitiveLine.getAll(undefined, BOARD_OUTLINE_LAYER).catch(() => []),
			eda.pcb_PrimitiveArc.getAll(undefined, BOARD_OUTLINE_LAYER).catch(() => []),
		]);
		collectIds(polys);
		collectIds(lines);
		collectIds(arcs);
	}
	catch (err) {
		warnings.push(`枚举板框层图元失败: ${String(err)}`);
		return { regions, lineSegs, warnings, debug, enumeratedIdsCount: 0 };
	}

	const ids = [...idSet];
	if (ids.length === 0) {
		return { regions, lineSegs, warnings, debug, enumeratedIdsCount: 0 };
	}

	// 2. 通过 doSelectPrimitives -> getAllSelectedPrimitives 获取真实对象，并在 finally 恢复原选区
	let prevSelectedIds: Array<string> = [];
	try {
		prevSelectedIds = (await eda.pcb_SelectControl.getAllSelectedPrimitives_PrimitiveId().catch(() => [])) ?? [];
	}
	catch {
		prevSelectedIds = [];
	}

	try {
		await eda.pcb_SelectControl.clearSelected();
		await eda.pcb_SelectControl.doSelectPrimitives(ids);
		const selectedRaw = await eda.pcb_SelectControl.getAllSelectedPrimitives();
		const selectedArr: Array<DynamicSelectedPrimitive> = Array.isArray(selectedRaw)
			? (selectedRaw as unknown as Array<DynamicSelectedPrimitive>)
			: selectedRaw
				? [selectedRaw as unknown as DynamicSelectedPrimitive]
				: [];

		for (const p of selectedArr) {
			try {
				const id = String(p.getState_PrimitiveId?.() ?? '');
				const ptype = String(p.getState_PrimitiveType?.() ?? '');
				const ptypeLower = ptype.toLowerCase();

				if (ptypeLower !== 'region') {
					if (ptypeLower === 'polyline' || ptypeLower === 'arc' || ptypeLower === 'line') {
						const poly = p.getState_Polygon?.();
						const rawSrc = poly?.getSource?.() ?? poly?.polygon;
						const subs = flattenPolygonSources(rawSrc);
						if (subs.length > 0) {
							for (let idx = 0; idx < subs.length; idx++) {
								const sub = subs[idx];
								const pts = parsePolygonSource(sub);
								const subId = subs.length > 1 ? `${id}#${idx + 1}` : id;
								if (pts.length >= 2) {
									lineSegs.push({ id: subId, src: sub, points: pts });
									const bb = bboxOf(pts);
									debug.push({
										primitiveId: subId,
										method: 'layer11_line',
										pointCount: pts.length,
										parsedSizeMm: `${round2((bb.maxX - bb.minX) * MIL_TO_MM)}x${round2((bb.maxY - bb.minY) * MIL_TO_MM)}`,
										rawSourcePreview: JSON.stringify(sub).slice(0, 180),
									});
								}
							}
						}
						else if (typeof p.getState_StartX === 'function' && typeof p.getState_StartY === 'function'
							&& typeof p.getState_EndX === 'function' && typeof p.getState_EndY === 'function') {
							const start: MilPoint = { x: p.getState_StartX(), y: p.getState_StartY() };
							const end: MilPoint = { x: p.getState_EndX(), y: p.getState_EndY() };
							const pts = typeof p.getState_ArcAngle === 'function'
								? discretizeArcWithEnds(start, end, p.getState_ArcAngle())
								: [start, end];
							if (pts.length >= 2) {
								lineSegs.push({ id, points: pts });
								const bb = bboxOf(pts);
								debug.push({
									primitiveId: id,
									method: 'layer11_line',
									pointCount: pts.length,
									parsedSizeMm: `${round2((bb.maxX - bb.minX) * MIL_TO_MM)}x${round2((bb.maxY - bb.minY) * MIL_TO_MM)}`,
									rawSourcePreview: `${ptype}(${round2(start.x)},${round2(start.y)} -> ${round2(end.x)},${round2(end.y)})`,
								});
							}
						}
					}
					continue;
				}

				// 真实 Region 对象：按 getState_RegionName() 区分 Board Outline / Board Cutout
				const regionName = String(p.getState_RegionName?.() ?? '');
				const kind: 'outline' | 'cutout' | null = regionName === 'Board Outline'
					? 'outline'
					: regionName === 'Board Cutout'
						? 'cutout'
						: null;
				if (!kind) {
					warnings.push(`跳过未识别的板框层 Region (regionName=${regionName || 'empty'})`);
					debug.push({
						primitiveId: id,
						method: 'skipped',
						pointCount: 0,
						rawSourcePreview: `Region(name=${regionName})`,
					});
					continue;
				}

				const cp = p.getState_ComplexPolygon?.();
				const rawSource = cp?.getSource?.();
				const subs = flattenPolygonSources(rawSource);
				const source: PolygonSource = subs[0] ?? [];
				const parsedPts = parsePolygonSource(source);
				const officialBBox = await getPrimitivesBBoxSafe([id]);
				const parsedBBox = parsedPts.length >= 3 ? bboxOf(parsedPts) : undefined;
				const bbox = officialBBox ?? parsedBBox;
				if (!bbox) {
					warnings.push(`读取板框包围盒失败: ${id}`);
					continue;
				}

				regions.push({ id, kind, source, bbox });
				debug.push({
					primitiveId: id,
					method: kind === 'cutout' ? 'cutout' : 'region_select',
					pointCount: parsedPts.length,
					officialSizeMm: officialBBox
						? `${round2((officialBBox.maxX - officialBBox.minX) * MIL_TO_MM)}x${round2((officialBBox.maxY - officialBBox.minY) * MIL_TO_MM)}`
						: undefined,
					parsedSizeMm: parsedBBox
						? `${round2((parsedBBox.maxX - parsedBBox.minX) * MIL_TO_MM)}x${round2((parsedBBox.maxY - parsedBBox.minY) * MIL_TO_MM)}`
						: undefined,
					rawSourcePreview: `${regionName}: ${JSON.stringify(source).slice(0, 180)}`,
				});
			}
			catch (err) {
				warnings.push(`读取板框图元失败: ${String(err)}`);
			}
		}
	}
	catch (err) {
		warnings.push(`选中并读取板框失败: ${String(err)}`);
	}
	finally {
		try {
			await eda.pcb_SelectControl.clearSelected();
			if (prevSelectedIds.length > 0) {
				await eda.pcb_SelectControl.doSelectPrimitives(prevSelectedIds);
			}
		}
		catch {
			// Ignore selection restore failure
		}
	}

	return { regions, lineSegs, warnings, debug, enumeratedIdsCount: ids.length };
}

async function collectTopLayerLineLoops(): Promise<{
	loops: Array<OutlineLoop>;
	warnings: Array<string>;
	debug: Array<PolylineScanDebugItem>;
}> {
	const warnings: Array<string> = [];
	const loops: Array<OutlineLoop> = [];
	const segs: Array<FitSegment> = [];
	const debug: Array<PolylineScanDebugItem> = [];

	// 官方实测注意：顶层 Polyline/Arc 必须用 getAll() 不带 layer 再手动过滤 layer === 1 && !net
	const [polys, arcs] = await Promise.all([
		eda.pcb_PrimitivePolyline.getAll().catch(() => []),
		eda.pcb_PrimitiveArc.getAll().catch(() => []),
	]);

	for (const rawP of polys) {
		const p = rawP as unknown as DynamicSelectedPrimitive;
		try {
			if (Number(p.getState_Layer?.()) !== TOP_LAYER) {
				continue;
			}
			if (p.getState_Net?.()) {
				continue;
			}
			const id = String(p.getState_PrimitiveId?.() ?? '');
			const poly = p.getState_Polygon?.();
			const rawSrc = poly?.getSource?.() ?? poly?.polygon;
			const subs = flattenPolygonSources(rawSrc);
			for (let i = 0; i < subs.length; i++) {
				const src = subs[i];
				const pts = parsePolygonSource(src);
				classifyLineGraphic(subs.length > 1 ? `${id}#${i + 1}` : id, src, pts, 'layer1_line', loops, segs);
			}
		}
		catch (err) {
			warnings.push(`读取顶层 Polyline 失败: ${String(err)}`);
		}
	}

	for (const rawA of arcs) {
		const a = rawA as unknown as DynamicSelectedPrimitive;
		try {
			if (Number(a.getState_Layer?.()) !== TOP_LAYER) {
				continue;
			}
			if (a.getState_Net?.()) {
				continue;
			}
			const id = String(a.getState_PrimitiveId?.() ?? '');
			if (
				typeof a.getState_StartX === 'function'
				&& typeof a.getState_StartY === 'function'
				&& typeof a.getState_EndX === 'function'
				&& typeof a.getState_EndY === 'function'
				&& typeof a.getState_ArcAngle === 'function'
			) {
				const pts = discretizeArcWithEnds(
					{ x: a.getState_StartX(), y: a.getState_StartY() },
					{ x: a.getState_EndX(), y: a.getState_EndY() },
					a.getState_ArcAngle(),
				);
				if (pts.length >= 2) {
					segs.push({ id, points: pts });
				}
			}
		}
		catch (err) {
			warnings.push(`读取顶层 Arc 失败: ${String(err)}`);
		}
	}

	const fitted = recognizeLoops(segs, 'layer1_line');
	warnings.push(...fitted.warnings);
	loops.push(...fitted.loops);
	for (const lp of loops) {
		debug.push({
			primitiveId: lp.sourceIds[0] || 'layer1_fit',
			method: 'layer1_line',
			pointCount: lp.points.length,
			parsedSizeMm: `${round2((lp.bbox.maxX - lp.bbox.minX) * MIL_TO_MM)}x${round2((lp.bbox.maxY - lp.bbox.minY) * MIL_TO_MM)}`,
			rawSourcePreview: `Layer1 fit (${lp.sourceIds.length} segs)`,
		});
	}
	return { loops, warnings, debug };
}

// ==================== Public Point-in-Polygon (mm) & Component Assignment ====================

export function pointInPolygon(x: number, y: number, polygon: Array<Point2D>): boolean {
	let inside = false;
	for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
		const [xi, yi] = polygon[i];
		const [xj, yj] = polygon[j];
		const intersects = ((yi > y) !== (yj > y)) && (x < ((xj - xi) * (y - yi)) / ((yj - yi) || 1e-12) + xi);
		if (intersects) {
			inside = !inside;
		}
	}
	return inside;
}

function distToSegment(px: number, py: number, a: Point2D, b: Point2D): number {
	const dx = b[0] - a[0];
	const dy = b[1] - a[1];
	const lenSq = dx * dx + dy * dy;
	if (lenSq < 1e-12) {
		return Math.hypot(px - a[0], py - a[1]);
	}
	const t = Math.max(0, Math.min(1, ((px - a[0]) * dx + (py - a[1]) * dy) / lenSq));
	return Math.hypot(px - (a[0] + t * dx), py - (a[1] + t * dy));
}

function distToPolygonBoundary(px: number, py: number, polygon: Array<Point2D>): number {
	let best = Infinity;
	for (let i = 0; i < polygon.length; i++) {
		const d = distToSegment(px, py, polygon[i], polygon[(i + 1) % polygon.length]);
		if (d < best) {
			best = d;
		}
	}
	return best;
}

function isDuplicateLoop(a: OutlineLoop, b: OutlineLoop): boolean {
	const tolMil = 8; // ~0.2 mm
	return (
		Math.abs(a.bbox.minX - b.bbox.minX) < tolMil
		&& Math.abs(a.bbox.maxX - b.bbox.maxX) < tolMil
		&& Math.abs(a.bbox.minY - b.bbox.minY) < tolMil
		&& Math.abs(a.bbox.maxY - b.bbox.maxY) < tolMil
	);
}

export function buildDetectedRegionsFromLoops(
	rawOutlines: Array<OutlineLoop>,
	rawCutouts: Array<OutlineLoop>,
	components: Array<EdaComponentPose>,
	offsetX: number,
	offsetY: number,
): { regions: Array<DetectedBoardRegion>; warnings: Array<string> } {
	const warnings: Array<string> = [];
	const minAreaMil2 = MIN_LOOP_AREA_MM2 / (MIL_TO_MM * MIL_TO_MM);

	// 1. 过滤极小退化环并按面积降序去重
	const validOutlines = rawOutlines
		.filter(lp => lp.points.length >= 3 && ringArea(lp.points) >= minAreaMil2)
		.sort((a, b) => ringArea(b.points) - ringArea(a.points));

	const dedupedOutlines: Array<OutlineLoop> = [];
	for (const lp of validOutlines) {
		if (!dedupedOutlines.some(existing => isDuplicateLoop(existing, lp))) {
			dedupedOutlines.push(lp);
		}
	}

	// 2. 分离被其他更大板框完全包含的内部闭合环（视为挖孔，避免将板内槽孔误识别为独立板）
	const outerLoops: Array<OutlineLoop> = [];
	const extraHoles: Array<OutlineLoop> = [...rawCutouts.filter(c => c.points.length >= 3)];
	for (const cand of dedupedOutlines) {
		const enclosing = outerLoops.find(
			parent => bboxContainsBox(parent.bbox, cand.bbox) && polygonContainsPolygon(parent.points, cand.points),
		);
		if (enclosing) {
			extraHoles.push(cand);
			warnings.push(`内部闭合轮廓 ${cand.sourceIds[0] || ''} 位于更大板框内部，已按挖孔处理`);
		}
		else {
			outerLoops.push(cand);
		}
	}

	// 3. 挖孔归属到最小包含它的外框（与 eext-board-outline-splitter/src/core/nesting.ts 一致）
	const holesOf = new Map<number, Array<Array<MilPoint>>>();
	for (const hole of extraHoles) {
		let bestIdx = -1;
		let bestArea = Infinity;
		for (let i = 0; i < outerLoops.length; i++) {
			const o = outerLoops[i];
			if (bboxContainsBox(o.bbox, hole.bbox) && polygonContainsPolygon(o.points, hole.points)) {
				const area = (o.bbox.maxX - o.bbox.minX) * (o.bbox.maxY - o.bbox.minY);
				if (area < bestArea) {
					bestArea = area;
					bestIdx = i;
				}
			}
		}
		if (bestIdx >= 0) {
			const arr = holesOf.get(bestIdx) ?? [];
			arr.push(hole.points);
			holesOf.set(bestIdx, arr);
		}
	}

	// 4. 排序定序号：上->下（优先高 Y），同行则左->右（小 X）
	const indexed = outerLoops.map((loop, idx) => ({
		loop,
		holes: holesOf.get(idx) ?? [],
		center: bboxCenter(loop.bbox),
	}));
	indexed.sort((a, b) => {
		const dyMm = (b.loop.bbox.maxY - a.loop.bbox.maxY) * MIL_TO_MM;
		if (Math.abs(dyMm) > 5.0) {
			return b.loop.bbox.maxY - a.loop.bbox.maxY;
		}
		return a.center.x - b.center.x;
	});

	// 5. 转换为相对画布原点的 mm 坐标并归属元器件
	const regions: Array<DetectedBoardRegion> = indexed.map((entry, idx) => {
		const { loop } = entry;
		const minX = round2((loop.bbox.minX - offsetX) * MIL_TO_MM);
		const minY = round2((loop.bbox.minY - offsetY) * MIL_TO_MM);
		const maxX = round2((loop.bbox.maxX - offsetX) * MIL_TO_MM);
		const maxY = round2((loop.bbox.maxY - offsetY) * MIL_TO_MM);
		const polygonMm: Array<Point2D> = loop.points.map(p => [
			round2((p.x - offsetX) * MIL_TO_MM),
			round2((p.y - offsetY) * MIL_TO_MM),
		]);
		const areaMm2 = round2(ringArea(loop.points) * MIL_TO_MM * MIL_TO_MM);
		return {
			id: `board-${idx + 1}`,
			label: `板框 #${idx + 1}`,
			minX,
			minY,
			maxX,
			maxY,
			widthMm: round2(maxX - minX),
			heightMm: round2(maxY - minY),
			centerX: round2((minX + maxX) / 2),
			centerY: round2((minY + maxY) / 2),
			areaMm2,
			polygon: polygonMm,
			designators: [],
			componentCount: 0,
		};
	});

	if (regions.length === 0) {
		return { regions, warnings };
	}

	for (const comp of components) {
		if (!comp.designator) {
			continue;
		}
		const compMil: MilPoint = {
			x: comp.x / MIL_TO_MM + offsetX,
			y: comp.y / MIL_TO_MM + offsetY,
		};
		let ownerIdx = -1;
		for (let i = 0; i < indexed.length; i++) {
			if (pointInBoardMil(compMil, indexed[i].loop.points, indexed[i].holes)) {
				ownerIdx = i;
				break;
			}
		}
		if (ownerIdx < 0) {
			let bestDist = EDGE_COMPONENT_MARGIN_MM;
			for (let i = 0; i < regions.length; i++) {
				const r = regions[i];
				if (
					comp.x >= r.minX - EDGE_COMPONENT_MARGIN_MM
					&& comp.x <= r.maxX + EDGE_COMPONENT_MARGIN_MM
					&& comp.y >= r.minY - EDGE_COMPONENT_MARGIN_MM
					&& comp.y <= r.maxY + EDGE_COMPONENT_MARGIN_MM
				) {
					const d = distToPolygonBoundary(comp.x, comp.y, r.polygon);
					if (d < bestDist) {
						bestDist = d;
						ownerIdx = i;
					}
				}
			}
		}
		if (ownerIdx >= 0 && !regions[ownerIdx].designators.includes(comp.designator)) {
			regions[ownerIdx].designators.push(comp.designator);
			regions[ownerIdx].componentCount = regions[ownerIdx].designators.length;
		}
	}

	return { regions, warnings };
}

export async function scanCurrentPcbBoardOutlines(): Promise<BoardOutlineScanResult> {
	const { offsetX, offsetY } = await eda.pcb_Document.getCanvasOrigin();
	const rawComponents = await eda.pcb_PrimitiveComponent.getAll().catch(() => []);

	const components: Array<EdaComponentPose> = [];
	for (const comp of rawComponents) {
		const designator = comp.getState_Designator();
		if (!designator) {
			continue;
		}
		components.push({
			designator,
			x: (comp.getState_X() - offsetX) * MIL_TO_MM,
			y: (comp.getState_Y() - offsetY) * MIL_TO_MM,
			rotation: comp.getState_Rotation(),
		});
	}

	// 1. 按 eext-board-outline-splitter 官方链路读取板框层 (Layer 11) 真实 Region 与非 Region 线条
	const {
		regions: rawBoardRegions,
		lineSegs: layer11LineSegs,
		warnings,
		debug,
		enumeratedIdsCount,
	} = await collectBoardOutlineRegions();

	const outlines: Array<OutlineLoop> = [];
	const cutouts: Array<OutlineLoop> = [];

	for (const r of rawBoardRegions) {
		const pts = parsePolygonSource(r.source);
		if (pts.length < 3) {
			warnings.push(`板框/挖孔 ${r.id} 解析后顶点不足（${pts.length}），使用包围盒兜底`);
			const fallbackPts: Array<MilPoint> = [
				{ x: r.bbox.minX, y: r.bbox.minY },
				{ x: r.bbox.maxX, y: r.bbox.minY },
				{ x: r.bbox.maxX, y: r.bbox.maxY },
				{ x: r.bbox.minX, y: r.bbox.maxY },
			];
			(r.kind === 'outline' ? outlines : cutouts).push({
				points: fallbackPts,
				bbox: r.bbox,
				sourceIds: [r.id],
				origin: r.kind === 'outline' ? 'region_outline' : 'region_cutout',
			});
			continue;
		}
		(r.kind === 'outline' ? outlines : cutouts).push({
			points: pts,
			bbox: r.bbox,
			sourceIds: [r.id],
			origin: r.kind === 'outline' ? 'region_outline' : 'region_cutout',
		});
	}

	// 2. 板框层非 Region 的 Polyline/Arc/Line 线条拟合闭合环
	const layer11Loops: Array<OutlineLoop> = [];
	const layer11Segs: Array<FitSegment> = [];
	for (const seg of layer11LineSegs) {
		if (seg.src) {
			classifyLineGraphic(seg.id, seg.src, seg.points, 'layer11_line', layer11Loops, layer11Segs);
		}
		else if (seg.points.length >= 2) {
			layer11Segs.push({ id: seg.id, points: seg.points });
		}
	}
	const layer11Fitted = recognizeLoops(layer11Segs, 'layer11_line');
	warnings.push(...layer11Fitted.warnings);
	outlines.push(...layer11Loops, ...layer11Fitted.loops);

	// 3. 若板框层未识别到板框，或仍有未被覆盖的外部元件区域，补充顶层 (Layer 1) 无网络线条拟合板框
	let usedTopLayerFallback = false;
	const preBuilt = buildDetectedRegionsFromLoops(outlines, cutouts, components, offsetX, offsetY);
	const coveredBefore = preBuilt.regions.reduce((acc, r) => acc + r.componentCount, 0);
	const shouldCheckTopLayer = outlines.length === 0 || (components.length >= 2 && coveredBefore < components.length);

	if (shouldCheckTopLayer) {
		const topRes = await collectTopLayerLineLoops();
		warnings.push(...topRes.warnings);
		const candidateTopLoops = topRes.loops.filter((tlp) => {
			if (outlines.length === 0) {
				return true;
			}
			// 仅接纳位于现有板框外部（防止把板内顶层装饰框误判为子板）且包含元件或面积较大的独立闭环
			const insideExisting = outlines.some(
				ex => bboxContainsBox(ex.bbox, tlp.bbox) && polygonContainsPolygon(ex.points, tlp.points),
			);
			if (insideExisting) {
				return false;
			}
			const hasComp = components.some(c => pointInRing({ x: c.x / MIL_TO_MM + offsetX, y: c.y / MIL_TO_MM + offsetY }, tlp.points));
			return hasComp;
		});
		if (candidateTopLoops.length > 0) {
			outlines.push(...candidateTopLoops);
			debug.push(...topRes.debug);
			usedTopLayerFallback = true;
		}
	}

	const finalBuilt = buildDetectedRegionsFromLoops(outlines, cutouts, components, offsetX, offsetY);
	warnings.push(...finalBuilt.warnings);

	return {
		regions: finalBuilt.regions,
		components,
		yCoordMode: 'official_splitter_mil',
		rawCounts: {
			lines: layer11LineSegs.length,
			arcs: 0,
			polylines: enumeratedIdsCount,
			regions: rawBoardRegions.filter(r => r.kind === 'outline').length,
			fills: 0,
			usedFullFallback: usedTopLayerFallback,
			cutouts: cutouts.length,
			warnings: warnings.slice(0, 20),
		},
		polylineDebug: debug.slice(0, 20),
	};
}
