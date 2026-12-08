/**
 * PANEL - 分享率与魔力值历史数据 Hook
 * 根据时间范围获取分享率与魔力值历史数据
 */

import useSWR from "swr";
import { fetcher } from "@/lib/api";
import type { BackendPanelShareRatioResponse } from "@/lib/api-models";
import { formatPanelPointTime } from "@/lib/formatters";
import type { TimeRange } from "@/lib/types";

export interface ShareRatioChartPoint {
  timestamp: number;
  time: string;
  分享率: number;
  魔力值: number | null;
}

export interface BonusChartPoint {
  timestamp: number;
  time: string;
  魔力值: number | null;
}

export interface PanelShareRatioData {
  points: ShareRatioChartPoint[];
  bonusPoints: BonusChartPoint[];
  current: number;
  highest: number;
  lowest: number;
  currentBonus: number | null;
  bonusDelta: number | null;
  bonusHourlyRate: number | null;
}

const MIN_HOURLY_RATE_SPAN_MS = 30 * 60 * 1000;

function toOptionalBonus(value: number | null | undefined): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return null;
  }
  return value;
}

export async function shareRatioFetcher(
  url: string,
): Promise<PanelShareRatioData> {
  const data = await fetcher<BackendPanelShareRatioResponse>(url);
  if (data.error) {
    throw new Error(data.error);
  }

  const dataPoints = data.data_points ?? [];
  const points: ShareRatioChartPoint[] = [];
  const rawBonusPoints: BonusChartPoint[] = [];
  const validBonusPoints: Array<{ timestamp: number; value: number }> = [];

  for (let i = 0; i < dataPoints.length; i++) {
    const point = dataPoints[i];
    const timestamp = point.timestamp * 1000;
    const timeLabel = formatPanelPointTime(timestamp);
    const ratio = point.share_ratio ?? 0;
    const bonus = toOptionalBonus(point.bonus);

    if (Number.isFinite(ratio) && ratio > 0) {
      points.push({
        timestamp,
        time: timeLabel,
        分享率: ratio,
        魔力值: bonus,
      });
    }

    rawBonusPoints.push({
      timestamp,
      time: timeLabel,
      魔力值: bonus,
    });
    if (bonus !== null) {
      validBonusPoints.push({ timestamp, value: bonus });
    }
  }

  // Only emit bonusPoints (preserving null gaps for line breaks) when at least one valid sample exists.
  const bonusPoints: BonusChartPoint[] =
    validBonusPoints.length > 0 ? rawBonusPoints : [];

  const currentBonus =
    toOptionalBonus(data.current_bonus) ??
    (validBonusPoints.length > 0
      ? validBonusPoints[validBonusPoints.length - 1].value
      : null);

  const computedBonusDelta =
    validBonusPoints.length >= 2
      ? Number(
          (
            validBonusPoints[validBonusPoints.length - 1].value -
            validBonusPoints[0].value
          ).toFixed(1),
        )
      : null;
  const bonusDelta = toOptionalBonus(data.bonus_delta) ?? computedBonusDelta;

  let bonusHourlyRate: number | null = null;
  if (validBonusPoints.length >= 2) {
    const spanMs =
      validBonusPoints[validBonusPoints.length - 1].timestamp -
      validBonusPoints[0].timestamp;
    if (spanMs >= MIN_HOURLY_RATE_SPAN_MS) {
      const hours = spanMs / (3600 * 1000);
      const delta =
        validBonusPoints[validBonusPoints.length - 1].value -
        validBonusPoints[0].value;
      bonusHourlyRate = Number((delta / hours).toFixed(1));
    }
  }

  const ratios = points.map((point) => point.分享率);
  const current =
    typeof data.current === "number" && Number.isFinite(data.current)
      ? data.current
      : ratios.length > 0
        ? ratios[ratios.length - 1]
        : 0;
  const highest =
    typeof data.highest === "number" && Number.isFinite(data.highest)
      ? data.highest
      : ratios.length > 0
        ? Math.max(...ratios)
        : 0;
  const lowest =
    typeof data.lowest === "number" && Number.isFinite(data.lowest)
      ? data.lowest
      : ratios.length > 0
        ? Math.min(...ratios)
        : 0;

  return {
    points,
    bonusPoints,
    current,
    highest,
    lowest,
    currentBonus,
    bonusDelta,
    bonusHourlyRate,
  };
}

export function usePanelShareRatio(range: TimeRange) {
  return useSWR<PanelShareRatioData>(
    `/api/panel/share-ratio?range=${range}`,
    shareRatioFetcher,
    {
      refreshInterval: 300000, // 5分钟刷新
      revalidateOnFocus: false,
    },
  );
}
