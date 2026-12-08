/**
 * PANEL - 历史数据 Hook
 * 根据时间范围获取历史流量数据（支持 qB 实时速率与 M-Team 站内增量双口径 + FREE 下载校准）
 */

import useSWR from "swr";
import { fetcher } from "@/lib/api";
import type {
  BackendPanelDataPoint,
  BackendPanelHistoryResponse,
} from "@/lib/api-models";
import { formatPanelPointTime } from "@/lib/formatters";
import type { TimeRange } from "@/lib/types";

export type TrafficChartMode = "qb_speed" | "mteam_delta";

export interface TrafficSpeedPoint {
  timestamp: number;
  time: string;
  上传速率: number;
  下载速率: number;
}

export interface TrafficDeltaPoint {
  timestamp: number;
  time: string;
  上传: number;
  下载: number;
}

export interface PanelTrafficCalibration {
  mteamUploadDelta: number;
  mteamDownloadDelta: number;
  qbUploadDelta: number;
  qbDownloadDelta: number;
  freeDownloadDelta: number;
  hasQbData: boolean;
  hasMteamData: boolean;
}

export interface PanelHistoryData {
  qbSpeedSeries: TrafficSpeedPoint[];
  mteamDeltaSeries: TrafficDeltaPoint[];
  calibration: PanelTrafficCalibration;
  defaultMode: TrafficChartMode;
}

interface RawTrafficPoint {
  timestamp: number;
  uploaded: number;
  downloaded: number;
  uploadSpeed: number | null;
  downloadSpeed: number | null;
}

interface NormalizedDataPoint {
  timestamp: number;
  uploaded: number;
  downloaded: number;
}

type HistoryRange = "6h" | "24h" | "7d" | "30d";

function getRangeFromUrl(url: string): HistoryRange {
  const rangeMatch = url.match(/range=([^&]+)/);
  const range = rangeMatch ? rangeMatch[1] : "24h";

  if (range === "6h" || range === "7d" || range === "30d") {
    return range;
  }
  return "24h";
}

function getExpectedIntervalSeconds(range: HistoryRange): number {
  switch (range) {
    case "7d":
      return 3600; // 1 hour
    case "30d":
      return 86400; // 1 day
    case "6h":
    case "24h":
    default:
      return 60; // 1 minute
  }
}

function toOptionalSpeed(value: number | null | undefined): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return null;
  }
  return Math.max(0, value);
}

function toSafeCounter(value: number | null | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return 0;
  }
  return Math.max(0, value);
}

function extractSourceSeries(dataPoints: BackendPanelDataPoint[]): {
  qbPoints: RawTrafficPoint[];
  mteamPoints: RawTrafficPoint[];
} {
  const flatQbPoints: RawTrafficPoint[] = [];
  const flatMteamPoints: RawTrafficPoint[] = [];
  const nestedQbPoints: RawTrafficPoint[] = [];
  const nestedMteamPoints: RawTrafficPoint[] = [];

  let hasMeaningfulNestedQb = false;
  let hasMeaningfulNestedMteam = false;

  for (const point of dataPoints) {
    const timestamp = point.timestamp * 1000;

    if (point.source === "qbittorrent" || point.source === "mteam") {
      const extracted: RawTrafficPoint = {
        timestamp,
        uploaded: toSafeCounter(point.uploaded),
        downloaded: toSafeCounter(point.downloaded),
        uploadSpeed: toOptionalSpeed(point.upload_speed),
        downloadSpeed: toOptionalSpeed(point.download_speed),
      };
      if (point.source === "qbittorrent") {
        flatQbPoints.push(extracted);
      } else {
        flatMteamPoints.push(extracted);
      }
      continue;
    }

    if (point.qbittorrent) {
      const qbUploaded = toSafeCounter(point.qbittorrent.uploaded);
      const qbDownloaded = toSafeCounter(point.qbittorrent.downloaded);
      const qbUpSpeed = toOptionalSpeed(point.qbittorrent.upload_speed);
      const qbDownSpeed = toOptionalSpeed(point.qbittorrent.download_speed);

      if (
        qbUploaded > 0 ||
        qbDownloaded > 0 ||
        qbUpSpeed !== null ||
        qbDownSpeed !== null
      ) {
        hasMeaningfulNestedQb = true;
      }

      nestedQbPoints.push({
        timestamp,
        uploaded: qbUploaded,
        downloaded: qbDownloaded,
        uploadSpeed: qbUpSpeed,
        downloadSpeed: qbDownSpeed,
      });
    }

    if (point.mteam) {
      const mtUploaded = toSafeCounter(point.mteam.uploaded);
      const mtDownloaded = toSafeCounter(point.mteam.downloaded);
      const mtUpSpeed = toOptionalSpeed(point.mteam.upload_speed);
      const mtDownSpeed = toOptionalSpeed(point.mteam.download_speed);

      if (
        mtUploaded > 0 ||
        mtDownloaded > 0 ||
        mtUpSpeed !== null ||
        mtDownSpeed !== null
      ) {
        hasMeaningfulNestedMteam = true;
      }

      nestedMteamPoints.push({
        timestamp,
        uploaded: mtUploaded,
        downloaded: mtDownloaded,
        uploadSpeed: mtUpSpeed,
        downloadSpeed: mtDownSpeed,
      });
    }
  }

  const qbPoints =
    flatQbPoints.length > 0
      ? flatQbPoints
      : hasMeaningfulNestedQb
        ? nestedQbPoints
        : [];
  const mteamPoints =
    flatMteamPoints.length > 0
      ? flatMteamPoints
      : hasMeaningfulNestedMteam
        ? nestedMteamPoints
        : [];

  qbPoints.sort((a, b) => a.timestamp - b.timestamp);
  mteamPoints.sort((a, b) => a.timestamp - b.timestamp);

  return { qbPoints, mteamPoints };
}

/**
 * 移动平均平滑函数
 * 对 M-Team 阶梯增量应用移动平均算法，消除尖峰同时保留整体趋势
 */
function smoothData(
  data: TrafficDeltaPoint[],
  windowSize: number = 5,
): TrafficDeltaPoint[] {
  if (data.length === 0 || windowSize <= 1) {
    return data;
  }

  const result = new Array<TrafficDeltaPoint>(data.length);
  const halfWindow = Math.floor(windowSize / 2);
  let start = 0;
  let end = 0;
  let uploadSum = 0;
  let downloadSum = 0;

  for (let i = 0; i < data.length; i++) {
    const nextStart = Math.max(0, i - halfWindow);
    const nextEnd = Math.min(data.length, i + halfWindow + 1);

    while (end < nextEnd) {
      uploadSum += data[end].上传;
      downloadSum += data[end].下载;
      end++;
    }

    while (start < nextStart) {
      uploadSum -= data[start].上传;
      downloadSum -= data[start].下载;
      start++;
    }

    const windowLength = end - start;
    result[i] = {
      ...data[i],
      上传: Math.round(uploadSum / windowLength),
      下载: Math.round(downloadSum / windowLength),
    };
  }

  return result;
}

function distributeMetricDelta(
  normalizedData: NormalizedDataPoint[],
  key: "uploaded" | "downloaded",
  expectedIntervalSeconds: number,
) {
  const values = new Array(normalizedData.length).fill(0);
  if (normalizedData.length < 2) return values;

  let anchorIndex = 0;
  let anchorValue = normalizedData[0][key];

  for (let i = 1; i < normalizedData.length; i++) {
    const currentValue = normalizedData[i][key];
    if (currentValue <= anchorValue) continue;

    const elapsedSeconds = Math.max(
      1,
      Math.round(
        (normalizedData[i].timestamp - normalizedData[anchorIndex].timestamp) /
          1000,
      ),
    );
    const visualDelta = Math.round(
      ((currentValue - anchorValue) * expectedIntervalSeconds) / elapsedSeconds,
    );
    const startIndex = anchorIndex === 0 ? anchorIndex : anchorIndex + 1;

    for (let j = startIndex; j <= i; j++) {
      values[j] = visualDelta;
    }

    anchorIndex = i;
    anchorValue = currentValue;
  }

  return values;
}

function softenTail(data: TrafficDeltaPoint[], range: HistoryRange) {
  const windowSize = range === "30d" ? 3 : range === "7d" ? 5 : 7;
  return smoothData(data, windowSize);
}

function normalizeMonotonicCounters(
  rawPoints: RawTrafficPoint[],
): NormalizedDataPoint[] {
  const normalized: NormalizedDataPoint[] = [];

  let lastUploaded: number | undefined;
  let lastDownloaded: number | undefined;

  for (const point of rawPoints) {
    const rawUploaded = point.uploaded;
    const rawDownloaded = point.downloaded;

    let uploaded = rawUploaded;
    let downloaded = rawDownloaded;

    // 处理异常值：
    // 1) API 偶发返回 0（沿用上一点）
    // 2) 计数器倒退（视为脏数据，沿用上一点）
    if (lastUploaded !== undefined) {
      if (rawUploaded === 0 || rawUploaded < lastUploaded) {
        uploaded = lastUploaded;
      }
    }

    if (lastDownloaded !== undefined) {
      if (rawDownloaded === 0 || rawDownloaded < lastDownloaded) {
        downloaded = lastDownloaded;
      }
    }

    normalized.push({
      timestamp: point.timestamp,
      uploaded,
      downloaded,
    });

    lastUploaded = uploaded;
    lastDownloaded = downloaded;
  }

  return normalized;
}

function buildMteamDeltaSeries(
  normalizedData: NormalizedDataPoint[],
  expectedIntervalSeconds: number,
  range: HistoryRange,
): TrafficDeltaPoint[] {
  if (normalizedData.length === 0) {
    return [];
  }

  const uploadDeltas = distributeMetricDelta(
    normalizedData,
    "uploaded",
    expectedIntervalSeconds,
  );
  const downloadDeltas = distributeMetricDelta(
    normalizedData,
    "downloaded",
    expectedIntervalSeconds,
  );

  const result = normalizedData.map((point, index) => ({
    timestamp: point.timestamp,
    time: formatPanelPointTime(point.timestamp),
    上传: uploadDeltas[index],
    下载: downloadDeltas[index],
  }));

  return softenTail(result, range);
}

function sumPositiveCounterDeltas(
  points: RawTrafficPoint[],
  key: "uploaded" | "downloaded",
): number {
  if (points.length < 2) return 0;

  let total = 0;
  let prev: number | undefined;

  for (const point of points) {
    const value = point[key];
    if (prev === undefined) {
      if (value > 0) {
        prev = value;
      }
      continue;
    }

    // 忽略偶发归零
    if (value === 0) {
      continue;
    }

    if (value > prev) {
      total += value - prev;
      prev = value;
    } else if (value < prev) {
      // qB 删种或重启可能导致累计计数回落，重新锚定后续增量
      prev = value;
    }
  }

  return total;
}

function integrateSpeedDeltas(
  points: RawTrafficPoint[],
  key: "uploadSpeed" | "downloadSpeed",
): number {
  if (points.length < 2) return 0;

  let total = 0;
  for (let i = 1; i < points.length; i++) {
    const speed = points[i][key];
    if (speed === null || speed <= 0) continue;

    const elapsedSeconds = Math.max(
      0,
      Math.round((points[i].timestamp - points[i - 1].timestamp) / 1000),
    );
    total += Math.round(speed * elapsedSeconds);
  }

  return total;
}

function buildQbSpeedSeries(qbPoints: RawTrafficPoint[]): TrafficSpeedPoint[] {
  if (qbPoints.length === 0) {
    return [];
  }

  const hasExplicitSpeeds = qbPoints.some(
    (point) => point.uploadSpeed !== null || point.downloadSpeed !== null,
  );

  if (hasExplicitSpeeds) {
    return qbPoints.map((point) => ({
      timestamp: point.timestamp,
      time: formatPanelPointTime(point.timestamp),
      上传速率: Math.round(point.uploadSpeed ?? 0),
      下载速率: Math.round(point.downloadSpeed ?? 0),
    }));
  }

  const result: TrafficSpeedPoint[] = [];
  let prevUploaded: number | undefined;
  let prevDownloaded: number | undefined;
  let prevTimestamp: number | undefined;

  for (const point of qbPoints) {
    let uploadSpeed = 0;
    let downloadSpeed = 0;

    if (prevTimestamp !== undefined) {
      const elapsedSeconds = Math.max(
        1,
        Math.round((point.timestamp - prevTimestamp) / 1000),
      );

      if (prevUploaded !== undefined && point.uploaded > prevUploaded) {
        uploadSpeed = Math.round((point.uploaded - prevUploaded) / elapsedSeconds);
      }

      if (prevDownloaded !== undefined && point.downloaded > prevDownloaded) {
        downloadSpeed = Math.round(
          (point.downloaded - prevDownloaded) / elapsedSeconds,
        );
      }
    }

    result.push({
      timestamp: point.timestamp,
      time: formatPanelPointTime(point.timestamp),
      上传速率: uploadSpeed,
      下载速率: downloadSpeed,
    });

    if (point.uploaded > 0 || prevUploaded === undefined) {
      prevUploaded = point.uploaded;
    }
    if (point.downloaded > 0 || prevDownloaded === undefined) {
      prevDownloaded = point.downloaded;
    }
    prevTimestamp = point.timestamp;
  }

  return result;
}

export async function historyFetcher(url: string): Promise<PanelHistoryData> {
  const data = await fetcher<BackendPanelHistoryResponse>(url);
  if (data.error) {
    throw new Error(data.error);
  }

  const range = getRangeFromUrl(url);
  const expectedIntervalSeconds = getExpectedIntervalSeconds(range);
  const { qbPoints, mteamPoints } = extractSourceSeries(data.data_points ?? []);

  const normalizedMteam = normalizeMonotonicCounters(mteamPoints);
  const mteamDeltaSeries = buildMteamDeltaSeries(
    normalizedMteam,
    expectedIntervalSeconds,
    range,
  );
  const qbSpeedSeries = buildQbSpeedSeries(qbPoints);

  const mteamUploadDelta =
    normalizedMteam.length >= 2
      ? Math.max(
          0,
          normalizedMteam[normalizedMteam.length - 1].uploaded -
            normalizedMteam[0].uploaded,
        )
      : 0;
  const mteamDownloadDelta =
    normalizedMteam.length >= 2
      ? Math.max(
          0,
          normalizedMteam[normalizedMteam.length - 1].downloaded -
            normalizedMteam[0].downloaded,
        )
      : 0;

  const hasQbCounters = qbPoints.some(
    (point) => point.uploaded > 0 || point.downloaded > 0,
  );
  const qbUploadDelta = hasQbCounters
    ? sumPositiveCounterDeltas(qbPoints, "uploaded")
    : integrateSpeedDeltas(qbPoints, "uploadSpeed");
  const qbDownloadDelta = hasQbCounters
    ? sumPositiveCounterDeltas(qbPoints, "downloaded")
    : integrateSpeedDeltas(qbPoints, "downloadSpeed");

  const freeDownloadDelta = Math.max(0, qbDownloadDelta - mteamDownloadDelta);
  const hasQbData = qbSpeedSeries.length > 0;
  const hasMteamData = mteamDeltaSeries.length > 0;

  return {
    qbSpeedSeries,
    mteamDeltaSeries,
    calibration: {
      mteamUploadDelta,
      mteamDownloadDelta,
      qbUploadDelta,
      qbDownloadDelta,
      freeDownloadDelta,
      hasQbData,
      hasMteamData,
    },
    defaultMode: hasQbData ? "qb_speed" : "mteam_delta",
  };
}

export function usePanelHistory(range: TimeRange) {
  return useSWR<PanelHistoryData>(
    `/api/panel/history?range=${range}`,
    historyFetcher,
    {
      refreshInterval: 300000, // 5分钟刷新
      revalidateOnFocus: false,
    },
  );
}
