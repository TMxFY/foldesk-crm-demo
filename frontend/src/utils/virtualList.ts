export const DEFAULT_DIALOG_ROW_HEIGHT = 96;
export const DIALOG_OVERSCAN = 12;
export const DIALOG_WINDOW_THRESHOLD = 40;

export interface VirtualWindowParams {
  ids: readonly number[];
  measuredHeights: ReadonlyMap<number, number>;
  scrollTop: number;
  viewportHeight: number;
  overscan?: number;
  defaultHeight?: number;
  threshold?: number;
}

export interface VirtualWindowResult {
  useWindowing: boolean;
  offsets: Float64Array;
  totalHeight: number;
  firstVisibleIdx: number;
  winStart: number;
  winEnd: number;
  padTopPx: number;
  padBottomPx: number;
}

export function buildRowOffsets(
  ids: readonly number[],
  measuredHeights: ReadonlyMap<number, number>,
  defaultHeight = DEFAULT_DIALOG_ROW_HEIGHT,
): Float64Array {
  const count = ids.length;
  const offsets = new Float64Array(count + 1);
  offsets[0] = 0;
  for (let i = 0; i < count; i += 1) {
    const measured = measuredHeights.get(ids[i]);
    const h =
      typeof measured === "number" && Number.isFinite(measured) && measured > 0
        ? measured
        : defaultHeight;
    offsets[i + 1] = offsets[i] + h;
  }
  return offsets;
}

export function findOffsetIndex(
  offsets: ArrayLike<number>,
  count: number,
  offsetPx: number,
): number {
  if (count <= 0) return 0;
  if (offsetPx <= 0) return 0;
  if (offsetPx >= offsets[count]) return count - 1;

  let lo = 0;
  let hi = count - 1;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (offsets[mid] <= offsetPx) {
      lo = mid;
    } else {
      hi = mid - 1;
    }
  }
  return lo;
}

export function computeVirtualWindow({
  ids,
  measuredHeights,
  scrollTop,
  viewportHeight,
  overscan = DIALOG_OVERSCAN,
  defaultHeight = DEFAULT_DIALOG_ROW_HEIGHT,
  threshold = DIALOG_WINDOW_THRESHOLD,
}: VirtualWindowParams): VirtualWindowResult {
  const count = ids.length;
  const offsets = buildRowOffsets(ids, measuredHeights, defaultHeight);
  const totalHeight = offsets[count] ?? 0;

  if (count <= threshold) {
    return {
      useWindowing: false,
      offsets,
      totalHeight,
      firstVisibleIdx: 0,
      winStart: 0,
      winEnd: count,
      padTopPx: 0,
      padBottomPx: 0,
    };
  }

  const effViewport = Math.max(320, viewportHeight);
  const clampedScrollTop = Math.max(0, Math.min(scrollTop, Math.max(0, totalHeight - 1)));
  const firstVisibleIdx = findOffsetIndex(offsets, count, clampedScrollTop);
  const lastVisibleIdx = findOffsetIndex(offsets, count, clampedScrollTop + effViewport);
  const winStart = Math.max(0, firstVisibleIdx - overscan);
  const winEnd = Math.min(count, lastVisibleIdx + 1 + overscan);
  const padTopPx = Math.round(offsets[winStart]);
  const padBottomPx = Math.round(Math.max(0, totalHeight - offsets[winEnd]));

  return {
    useWindowing: true,
    offsets,
    totalHeight,
    firstVisibleIdx,
    winStart,
    winEnd,
    padTopPx,
    padBottomPx,
  };
}
