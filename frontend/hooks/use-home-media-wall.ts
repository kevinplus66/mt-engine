"use client";

import useSWR from "swr";
import { getHomeMediaWall } from "@/lib/api";
import type { MediaWallResponse } from "@/lib/types";

const DEFAULT_REFRESH_INTERVAL_MS = 10 * 60 * 1000;
const MIN_REFRESH_INTERVAL_MS = 60 * 1000;

export function getMediaWallRefreshInterval(data?: MediaWallResponse) {
  const nextRefresh = data?.next_refresh ? Date.parse(data.next_refresh) : Number.NaN;
  return Number.isFinite(nextRefresh)
    ? Math.max(MIN_REFRESH_INTERVAL_MS, nextRefresh - Date.now())
    : DEFAULT_REFRESH_INTERVAL_MS;
}

export function useHomeMediaWall() {
  return useSWR<MediaWallResponse>("/api/home/media-wall", getHomeMediaWall, {
    refreshInterval: getMediaWallRefreshInterval,
    revalidateOnFocus: true,
  });
}
