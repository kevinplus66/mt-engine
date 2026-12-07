import type { BackendPanelTorrentsResponse } from "@/lib/api-models";
import { formatBytes as formatDecimalBytes } from "@/lib/formatters";

export type StatusFilter = "all" | "downloading" | "seeding" | "paused";
export type PanelSortField =
  | "name"
  | "progress"
  | "download_speed"
  | "upload_speed"
  | "eta";
export type PanelTorrent = NonNullable<
  BackendPanelTorrentsResponse["torrents"]
>[number];

export const MONITOR_STATUS_QUERY_PARAM = "monitorStatus";
export const PANEL_MONITOR_PAGE_SIZE = 50;

/**
 * RADAR 下载标签。RADAR 是用户主动搜索想看的资源，区别于「声呐做种」/
 * 「PILOT」这类自动做种任务，删除时格外容易误伤，需要在面板里醒目区分。
 */
const QB_TAG_RADAR = "雷达下载";

export function isRadarTag(tag: string): boolean {
  return tag === QB_TAG_RADAR;
}

/** Order tags so the RADAR tag always renders first, keeping others stable. */
export function sortPanelTags(tags: readonly string[]): string[] {
  return [...tags].sort((a, b) => Number(isRadarTag(b)) - Number(isRadarTag(a)));
}

export const panelStatusOptions = [
  { value: "all" as const, label: "全部" },
  { value: "downloading" as const, label: "下载中" },
  { value: "seeding" as const, label: "做种中" },
  { value: "paused" as const, label: "已暂停" },
];

const statusFilterValues = panelStatusOptions.map((button) => button.value);

const byteUnits = [
  "byte",
  "kilobyte",
  "megabyte",
  "gigabyte",
  "terabyte",
] as const;

type ByteUnit = (typeof byteUnits)[number];

const byteFormatters = new Map<ByteUnit, Intl.NumberFormat>();

function getByteFormatter(unit: ByteUnit) {
  const formatter = byteFormatters.get(unit);
  if (formatter) return formatter;

  const nextFormatter = new Intl.NumberFormat(undefined, {
    maximumFractionDigits: unit === "byte" ? 0 : 2,
    style: "unit",
    unit,
    unitDisplay: "narrow",
  });
  byteFormatters.set(unit, nextFormatter);
  return nextFormatter;
}

export function formatBytes(bytes: number) {
  const safeBytes = Number.isFinite(bytes) && bytes > 0 ? bytes : 0;
  if (safeBytes === 0) return getByteFormatter("byte").format(0);

  const exponent = Math.min(
    Math.floor(Math.log(safeBytes) / Math.log(1024)),
    byteUnits.length - 1,
  );
  const unit = byteUnits[exponent];

  return getByteFormatter(unit).format(safeBytes / 1024 ** exponent);
}

export function isStatusFilter(value: string | null): value is StatusFilter {
  return statusFilterValues.includes(value as StatusFilter);
}

export function isPaused(status = "") {
  return (
    status === "pausedDL" ||
    status === "pausedUP" ||
    status === "stoppedDL" ||
    status === "stoppedUP"
  );
}

export function getStatusFromState(state = ""): StatusFilter {
  if (state.includes("downloading") || state === "stalledDL" || state === "metaDL") {
    return "downloading";
  }
  if (state.includes("uploading") || state === "stalledUP" || state === "seeding") {
    return "seeding";
  }
  if (state.includes("paused") || state.includes("stopped")) {
    return "paused";
  }
  return "all";
}

export function getPanelTorrentKey(torrent: PanelTorrent) {
  return torrent.hash || torrent.id || "";
}

export function getSizeDisplay(torrent: PanelTorrent) {
  if (typeof torrent.size === "number" && torrent.size >= 0) {
    return formatBytes(torrent.size);
  }

  if (torrent.size_display) {
    const sizeDisplay = String(torrent.size_display).trim();
    if (/[A-Za-z]/.test(sizeDisplay)) return sizeDisplay;

    const sizeInGiB = Number(sizeDisplay);
    if (Number.isFinite(sizeInGiB)) {
      return formatBytes(sizeInGiB * 1024 ** 3);
    }

    return sizeDisplay;
  }

  return formatBytes(0);
}

const ETA_INFINITY_THRESHOLD = 8640000;

export function formatTorrentSpeed(bytesPerSecond?: number | null): string {
  const safeSpeed =
    typeof bytesPerSecond === "number" &&
    Number.isFinite(bytesPerSecond) &&
    bytesPerSecond > 0
      ? bytesPerSecond
      : 0;
  return `${formatDecimalBytes(safeSpeed)}/s`;
}

export function formatTorrentEta(
  etaSeconds?: number | null,
  progress?: number | null,
): string {
  if (typeof progress === "number" && progress >= 1) {
    return "已完成";
  }

  if (
    typeof etaSeconds !== "number" ||
    !Number.isFinite(etaSeconds) ||
    etaSeconds < 0 ||
    etaSeconds >= ETA_INFINITY_THRESHOLD
  ) {
    return "—";
  }

  const totalSeconds = Math.floor(etaSeconds);
  if (totalSeconds === 0) {
    return "< 1秒";
  }

  const days = Math.floor(totalSeconds / 86400);
  const hours = Math.floor((totalSeconds % 86400) / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;

  if (days > 0) {
    return hours > 0 ? `${days}天${hours}小时` : `${days}天`;
  }
  if (hours > 0) {
    return minutes > 0 ? `${hours}小时${minutes}分` : `${hours}小时`;
  }
  if (minutes > 0) {
    return seconds > 0 ? `${minutes}分${seconds}秒` : `${minutes}分`;
  }
  return `${seconds}秒`;
}
