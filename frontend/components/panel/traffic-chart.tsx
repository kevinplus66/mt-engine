/**
 * TrafficChart - PANEL 流量趋势图
 * 支持 qB 实时速率（默认）与 M-Team 站内增量双视图，并展示窗口内 M-Team 校准与 FREE 下载拆分
 */

"use client";

import { useId, useState } from "react";
import { AlertCircle, BarChart3 } from "lucide-react";
import { useReducedMotion } from "framer-motion";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { SegmentedControl } from "@/components/common/segmented-control";
import { StateCard } from "@/components/common/state-card";
import { Card, CardContent } from "@/components/ui/card";
import {
  usePanelHistory,
  type TrafficChartMode,
} from "@/hooks/use-panel-history";
import {
  formatBytes,
  formatPanelTooltipDateTime,
  formatPanelXAxisTick,
  formatSpeed,
} from "@/lib/formatters";
import type { TimeRange } from "@/lib/types";

interface TrafficChartProps {
  timeRange: TimeRange;
}

const TRAFFIC_MODE_OPTIONS = [
  { value: "qb_speed" as const, label: "qB 实时速率" },
  { value: "mteam_delta" as const, label: "M-Team 站内增量" },
] satisfies readonly { value: TrafficChartMode; label: string }[];

function getTickCount(range: TimeRange) {
  switch (range) {
    case "6h":
      return 7;
    case "24h":
      return 8;
    case "7d":
      return 8;
    case "30d":
      return 10;
    default:
      return 8;
  }
}

export function TrafficChart({ timeRange }: TrafficChartProps) {
  const { data, isLoading, error } = usePanelHistory(timeRange);
  const [selectedMode, setSelectedMode] = useState<TrafficChartMode | null>(null);
  const titleId = useId();
  const uploadGradientId = `${titleId}-colorUpload`;
  const downloadGradientId = `${titleId}-colorDownload`;
  const shouldReduceMotion = useReducedMotion();
  const summaryId = useId();

  if (error) {
    return (
      <StateCard
        icon={AlertCircle}
        title="加载图表失败"
        description={error.message}
      />
    );
  }

  if (isLoading) {
    return (
      <StateCard
        icon={BarChart3}
        iconClassName="animate-pulse"
        title="加载图表数据"
        description="正在读取流量趋势"
      />
    );
  }

  const hasAnyData =
    data &&
    (data.qbSpeedSeries.length > 0 || data.mteamDeltaSeries.length > 0);

  if (!hasAnyData || !data) {
    return (
      <StateCard
        icon={BarChart3}
        title="暂无流量趋势数据"
        description="当前时间范围内没有可绘制的历史流量点。"
      />
    );
  }

  const activeMode: TrafficChartMode = selectedMode ?? data.defaultMode;
  const isSpeedMode = activeMode === "qb_speed";
  const series = isSpeedMode ? data.qbSpeedSeries : data.mteamDeltaSeries;
  const uploadKey = isSpeedMode ? "上传速率" : "上传";
  const downloadKey = isSpeedMode ? "下载速率" : "下载";
  const formatValue = isSpeedMode ? formatSpeed : formatBytes;

  const maxTraffic =
    series.length > 0
      ? Math.max(
          0,
          ...series.flatMap((point) =>
            isSpeedMode
              ? [
                  (point as (typeof data.qbSpeedSeries)[number]).上传速率,
                  (point as (typeof data.qbSpeedSeries)[number]).下载速率,
                ]
              : [
                  (point as (typeof data.mteamDeltaSeries)[number]).上传,
                  (point as (typeof data.mteamDeltaSeries)[number]).下载,
                ],
          ),
        )
      : 0;
  const yAxisMax = maxTraffic > 0 ? maxTraffic * 1.25 : 1;

  const { calibration } = data;
  const latestPoint = series.length > 0 ? series[series.length - 1] : null;
  const summary = latestPoint
    ? isSpeedMode
      ? `流量变化趋势图（qB 实时速率），共 ${series.length} 个数据点。最新一点（${formatPanelTooltipDateTime(latestPoint.timestamp)}）：上传速率 ${formatSpeed((latestPoint as (typeof data.qbSpeedSeries)[number]).上传速率)}，下载速率 ${formatSpeed((latestPoint as (typeof data.qbSpeedSeries)[number]).下载速率)}；区间峰值 ${formatSpeed(maxTraffic)}。`
      : `流量变化趋势图（M-Team 站内增量），共 ${series.length} 个数据点。最新一点（${formatPanelTooltipDateTime(latestPoint.timestamp)}）：上传增量 ${formatBytes((latestPoint as (typeof data.mteamDeltaSeries)[number]).上传)}，下载增量 ${formatBytes((latestPoint as (typeof data.mteamDeltaSeries)[number]).下载)}；区间单点峰值 ${formatBytes(maxTraffic)}。`
    : "当前视图暂无可绘制的数据点。";

  return (
    <Card>
      <CardContent className="p-4 md:p-6">
        <div className="mb-3 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0">
            <h3
              id={titleId}
              className="font-heading text-sm font-semibold md:text-base"
            >
              流量变化趋势
            </h3>
          </div>
          <SegmentedControl
            ariaLabel="流量趋势数据源"
            value={activeMode}
            options={TRAFFIC_MODE_OPTIONS}
            onValueChange={setSelectedMode}
            itemClassName="h-7 px-2.5 text-xs"
          />
        </div>

        <div className="mb-4 flex flex-wrap items-center justify-between gap-x-4 gap-y-2 text-xs text-muted-foreground">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 tabular-nums">
            <span>
              站内上传{" "}
              <strong className="font-medium text-foreground">
                +{formatBytes(calibration.mteamUploadDelta)}
              </strong>
            </span>
            <span>
              计费下载（非 FREE）{" "}
              <strong className="font-medium text-foreground">
                +{formatBytes(calibration.mteamDownloadDelta)}
              </strong>
            </span>
            {calibration.hasQbData && calibration.hasMteamData && (
              <span>
                FREE 下载{" "}
                <strong className="font-medium text-foreground">
                  +{formatBytes(calibration.freeDownloadDelta)}
                </strong>
              </span>
            )}
          </div>
          <div className="flex flex-wrap gap-3 text-xs text-foreground">
            <span className="flex items-center gap-1">
              <span
                className="size-2 rounded-full bg-[var(--chart-1)]"
                aria-hidden="true"
              />{" "}
              {isSpeedMode ? "上传速率" : "上传增量"}
            </span>
            <span className="flex items-center gap-1">
              <span
                className="size-2 rounded-full bg-[var(--chart-2)]"
                aria-hidden="true"
              />{" "}
              {isSpeedMode ? "下载速率" : "下载增量（非 FREE）"}
            </span>
          </div>
        </div>

        <p id={summaryId} className="sr-only">
          {summary}
        </p>

        {series.length === 0 ? (
          <div className="flex h-[250px] w-full items-center justify-center rounded-lg border border-dashed text-xs text-muted-foreground md:h-[300px]">
            {isSpeedMode
              ? "当前时间范围内暂无 qBittorrent 实时速率样本，可切换至 M-Team 站内增量查看。"
              : "当前时间范围内暂无 M-Team 站内增量样本。"}
          </div>
        ) : (
          <div
            role="img"
            aria-labelledby={titleId}
            aria-describedby={summaryId}
            className="h-[250px] w-full md:h-[300px]"
          >
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={series}>
                <defs>
                  <linearGradient
                    id={uploadGradientId}
                    x1="0"
                    y1="0"
                    x2="0"
                    y2="1"
                  >
                    <stop
                      offset="5%"
                      stopColor="var(--chart-1)"
                      stopOpacity={0.18}
                    />
                    <stop
                      offset="95%"
                      stopColor="var(--chart-1)"
                      stopOpacity={0}
                    />
                  </linearGradient>
                  <linearGradient
                    id={downloadGradientId}
                    x1="0"
                    y1="0"
                    x2="0"
                    y2="1"
                  >
                    <stop
                      offset="5%"
                      stopColor="var(--chart-2)"
                      stopOpacity={0.14}
                    />
                    <stop
                      offset="95%"
                      stopColor="var(--chart-2)"
                      stopOpacity={0}
                    />
                  </linearGradient>
                </defs>
                <CartesianGrid
                  strokeDasharray="3 3"
                  vertical={false}
                  stroke="var(--border)"
                />
                <XAxis
                  dataKey="timestamp"
                  type="number"
                  scale="time"
                  domain={["dataMin", "dataMax"]}
                  tickCount={getTickCount(timeRange)}
                  minTickGap={24}
                  tick={{ fontSize: 11, fill: "var(--muted-foreground)" }}
                  axisLine={false}
                  tickLine={false}
                  tickFormatter={(value: number) =>
                    formatPanelXAxisTick(value, timeRange)
                  }
                />
                <YAxis
                  tick={{ fontSize: 11, fill: "var(--muted-foreground)" }}
                  axisLine={false}
                  tickLine={false}
                  domain={[0, yAxisMax]}
                  tickFormatter={(value: number) => formatValue(value)}
                  width={isSpeedMode ? 72 : 64}
                />
                <Tooltip
                  contentStyle={{
                    backgroundColor: "var(--popover)",
                    color: "var(--popover-foreground)",
                    border: "1px solid var(--border)",
                    borderRadius: "10px",
                    boxShadow: "0 12px 30px rgba(0,0,0,0.08)",
                  }}
                  itemStyle={{ fontSize: "12px", color: "var(--foreground)" }}
                  labelFormatter={(label: number) =>
                    formatPanelTooltipDateTime(label)
                  }
                  formatter={(value: number) => formatValue(value)}
                />
                <Area
                  type="monotone"
                  dataKey={uploadKey}
                  stroke="var(--chart-1)"
                  strokeWidth={2}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  fillOpacity={1}
                  fill={`url(#${uploadGradientId})`}
                  isAnimationActive={!shouldReduceMotion}
                />
                <Area
                  type="monotone"
                  dataKey={downloadKey}
                  stroke="var(--chart-2)"
                  strokeWidth={2}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  fillOpacity={1}
                  fill={`url(#${downloadGradientId})`}
                  isAnimationActive={!shouldReduceMotion}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
