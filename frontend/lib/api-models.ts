import type { components } from "@/lib/api/generated";

export type BackendPanelMetricPoint =
  components["schemas"]["PanelMetricPoint"] & {
    upload_speed?: number | null;
    download_speed?: number | null;
  };

export type BackendPanelDataPoint = Omit<
  components["schemas"]["PanelTrafficDataPoint"],
  "mteam" | "qbittorrent"
> & {
  mteam?: BackendPanelMetricPoint;
  qbittorrent?: BackendPanelMetricPoint;
  source?: "qbittorrent" | "mteam";
  uploaded?: number;
  downloaded?: number;
  upload_speed?: number | null;
  download_speed?: number | null;
};

export type BackendPanelHistoryResponse = Omit<
  components["schemas"]["PanelHistoryResponse"],
  "data_points"
> & {
  data_points?: BackendPanelDataPoint[];
};

export type BackendPanelShareRatioDataPoint =
  components["schemas"]["PanelShareRatioDataPoint"] & {
    bonus?: number | null;
  };

export type BackendPanelShareRatioResponse = Omit<
  components["schemas"]["PanelShareRatioResponse"],
  "data_points"
> & {
  data_points?: BackendPanelShareRatioDataPoint[];
  current_bonus?: number | null;
  bonus_delta?: number | null;
};

export type BackendPanelStatsResponse =
  components["schemas"]["PanelStatsResponse"];
export type BackendPanelTorrentsResponse =
  components["schemas"]["PanelTorrentsResponse"];
export type BackendPanelDeleteTorrentsResponse =
  components["schemas"]["PanelDeleteTorrentsResponse"];
export type BackendPanelPauseTorrentsResponse =
  components["schemas"]["PanelPauseTorrentsResponse"];
export type BackendPanelResumeTorrentsResponse =
  components["schemas"]["PanelResumeTorrentsResponse"];
