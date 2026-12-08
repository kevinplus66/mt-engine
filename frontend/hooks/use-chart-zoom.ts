/**
 * useChartZoom - Recharts 鼠标拖拽框选时间区间缩放 Hook
 */

import { useState } from "react";

export interface ChartZoomMouseEvent {
  activeLabel?: string | number;
}

export interface TimestampPoint {
  timestamp: number;
}

function parseTimestamp(label?: string | number): number | null {
  if (typeof label === "number" && Number.isFinite(label)) {
    return label;
  }
  if (typeof label === "string" && label.trim() !== "") {
    const parsed = Number(label);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
}

export function filterSeriesByDomain<T extends TimestampPoint>(
  series: readonly T[],
  domain: readonly [number, number] | null,
): T[] {
  if (!domain) {
    return [...series];
  }
  const [start, end] = domain;
  const filtered = series.filter(
    (point) => point.timestamp >= start && point.timestamp <= end,
  );
  return filtered.length >= 2 ? filtered : [...series];
}

export function useChartZoom<T extends TimestampPoint>(
  series: readonly T[],
  resetKey: string,
) {
  const [zoomState, setZoomState] = useState<{
    key: string;
    domain: [number, number];
  } | null>(null);
  const [dragState, setDragState] = useState<{
    key: string;
    start: number;
    end: number | null;
  } | null>(null);

  const zoomDomain =
    zoomState && zoomState.key === resetKey ? zoomState.domain : null;
  const activeDrag =
    dragState && dragState.key === resetKey ? dragState : null;

  const visibleSeries = filterSeriesByDomain(series, zoomDomain);
  const isZoomed = zoomDomain !== null && visibleSeries.length < series.length;

  const refAreaLeft =
    activeDrag && activeDrag.end !== null && activeDrag.start !== activeDrag.end
      ? Math.min(activeDrag.start, activeDrag.end)
      : null;
  const refAreaRight =
    activeDrag && activeDrag.end !== null && activeDrag.start !== activeDrag.end
      ? Math.max(activeDrag.start, activeDrag.end)
      : null;

  const handleMouseDown = (state?: ChartZoomMouseEvent) => {
    const ts = parseTimestamp(state?.activeLabel);
    if (ts === null) return;
    setDragState({ key: resetKey, start: ts, end: null });
  };

  const handleMouseMove = (state?: ChartZoomMouseEvent) => {
    if (!activeDrag) return;
    const ts = parseTimestamp(state?.activeLabel);
    if (ts === null) return;
    setDragState({ key: resetKey, start: activeDrag.start, end: ts });
  };

  const handleMouseUp = () => {
    if (!activeDrag) return;
    const { start, end } = activeDrag;
    setDragState(null);
    if (end === null || start === end) return;

    const left = Math.min(start, end);
    const right = Math.max(start, end);
    const selectedCount = series.filter(
      (point) => point.timestamp >= left && point.timestamp <= right,
    ).length;

    if (selectedCount >= 2) {
      setZoomState({ key: resetKey, domain: [left, right] });
    }
  };

  const handleMouseLeave = () => {
    if (activeDrag) {
      setDragState(null);
    }
  };

  const resetZoom = () => {
    setZoomState(null);
    setDragState(null);
  };

  return {
    visibleSeries,
    zoomDomain: isZoomed ? zoomDomain : null,
    isZoomed,
    refAreaLeft,
    refAreaRight,
    handleMouseDown,
    handleMouseMove,
    handleMouseUp,
    handleMouseLeave,
    resetZoom,
  };
}
