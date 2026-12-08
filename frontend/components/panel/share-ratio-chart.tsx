/**
 * ShareRatioChart - PANEL 分享率 / 魔力值趋势图
 * 支持分享率与魔力值双模式切换，并在分享率出现极端峰值时提供自适应聚焦刻度
 */

"use client";

import { useId, useState } from "react";
import { AlertCircle, RotateCcw, TrendingUp } from "lucide-react";
import { useReducedMotion } from "framer-motion";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ReferenceArea,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { SegmentedControl } from "@/components/common/segmented-control";
import { StateCard } from "@/components/common/state-card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { useChartZoom } from "@/hooks/use-chart-zoom";
import {
  usePanelShareRatio,
  type PanelShareRatioData,
} from "@/hooks/use-panel-share-ratio";
import {
  formatPanelTooltipDateTime,
  formatPanelXAxisTick,
} from "@/lib/formatters";
import type { TimeRange } from "@/lib/types";

interface ShareRatioChartProps {
  timeRange: TimeRange;
}

export type ShareRatioChartMode = "ratio" | "bonus";
export type ShareRatioScaleMode = "focused" | "full";

export interface ShareRatioScaleResult {
  minRatio: number;
  maxRatio: number;
  medianRatio: number;
  p90Ratio: number;
  hasOutlierSpike: boolean;
  peakValue: number;
  focusedDomain: [number, number];
  fullDomain: [number, number];
}

const CHART_MODE_OPTIONS = [
  { value: "ratio" as const, label: "分享率" },
  { value: "bonus" as const, label: "魔力值" },
] satisfies readonly { value: ShareRatioChartMode; label: string }[];

const ratioFormatter = new Intl.NumberFormat("zh-CN", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const peakFormatter = new Intl.NumberFormat("zh-CN", {
  maximumFractionDigits: 1,
});

const bonusFormatter = new Intl.NumberFormat("zh-CN", {
  maximumFractionDigits: 1,
});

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

function getMinPadding(timeRange: TimeRange) {
  switch (timeRange) {
    case "6h":
      return 0.02;
    case "24h":
      return 0.04;
    case "7d":
      return 0.08;
    case "30d":
      return 0.12;
    default:
      return 0.05;
  }
}

function percentile(sortedValues: number[], p: number): number {
  if (sortedValues.length === 0) return 0;
  const index = Math.min(
    sortedValues.length - 1,
    Math.max(0, Math.floor((sortedValues.length - 1) * p)),
  );
  return sortedValues[index];
}

export function computeShareRatioScale(
  ratios: number[],
  timeRange: TimeRange,
): ShareRatioScaleResult {
  if (ratios.length === 0) {
    return {
      minRatio: 0,
      maxRatio: 1,
      medianRatio: 0,
      p90Ratio: 0,
      hasOutlierSpike: false,
      peakValue: 0,
      focusedDomain: [0, 1],
      fullDomain: [0, 1],
    };
  }

  const sorted = [...ratios].sort((a, b) => a - b);
  const minRatio = sorted[0];
  const maxRatio = sorted[sorted.length - 1];
  const medianRatio = percentile(sorted, 0.5);
  const p90Ratio = percentile(sorted, 0.9);
  const minPad = getMinPadding(timeRange);

  const fullRange = Math.max(0, maxRatio - minRatio);
  const fullPad = Math.max(minPad, fullRange * 0.2);
  const fullDomain: [number, number] = [
    Math.max(0, minRatio - fullPad),
    maxRatio + fullPad,
  ];

  const referenceLevel = Math.max(medianRatio, p90Ratio);
  const hasOutlierSpike =
    ratios.length >= 4 &&
    referenceLevel > 0 &&
    maxRatio > referenceLevel * 5;

  if (!hasOutlierSpike) {
    const standardPad = Math.max(minPad, fullRange * 0.45);
    const domain: [number, number] = [
      Math.max(0, minRatio - standardPad),
      maxRatio + standardPad,
    ];
    return {
      minRatio,
      maxRatio,
      medianRatio,
      p90Ratio,
      hasOutlierSpike: false,
      peakValue: maxRatio,
      focusedDomain: domain,
      fullDomain: domain,
    };
  }

  const normalCap = referenceLevel * 3;
  const normalValues = sorted.filter((value) => value <= normalCap);
  const baseValues = normalValues.length > 0 ? normalValues : [minRatio, p90Ratio];
  const normalMin = baseValues[0];
  const normalMax = baseValues[baseValues.length - 1];
  const normalRange = Math.max(0, normalMax - normalMin);
  const normalPad = Math.max(minPad, normalRange * 0.35, normalMax * 0.04);

  return {
    minRatio,
    maxRatio,
    medianRatio,
    p90Ratio,
    hasOutlierSpike: true,
    peakValue: maxRatio,
    focusedDomain: [
      Math.max(0, Number((normalMin - normalPad).toFixed(2))),
      Number((normalMax + normalPad).toFixed(2)),
    ],
    fullDomain,
  };
}

function formatSignedBonus(value: number) {
  const formatted = bonusFormatter.format(Math.abs(value));
  if (value > 0) return `+${formatted}`;
  if (value < 0) return `-${formatted}`;
  return "0";
}

export function ShareRatioChart({ timeRange }: ShareRatioChartProps) {
  const { data, isLoading, error } = usePanelShareRatio(timeRange);

  if (isLoading) {
    return (
      <StateCard
        icon={TrendingUp}
        iconClassName="motion-safe:animate-pulse"
        title="加载图表数据…"
        description="正在读取分享率与魔力值趋势…"
      />
    );
  }

  if (error) {
    return (
      <StateCard
        icon={AlertCircle}
        title="加载分享率趋势失败"
        description={`${error.message} 请稍后重试，或检查 PANEL 历史采集是否正常。`}
      />
    );
  }

  if (!data || (data.points.length === 0 && data.bonusPoints.length === 0)) {
    return (
      <StateCard
        icon={TrendingUp}
        title="暂无分享率趋势数据"
        description="当前时间范围内没有可绘制的分享率或魔力值历史点。"
      />
    );
  }

  return <ChartContent data={data} timeRange={timeRange} />;
}

function ChartContent({
  data,
  timeRange,
}: {
  data: PanelShareRatioData;
  timeRange: TimeRange;
}) {
  const [mode, setMode] = useState<ShareRatioChartMode>(
    data.points.length > 0 ? "ratio" : "bonus",
  );
  const [scaleMode, setScaleMode] = useState<ShareRatioScaleMode>("focused");

  const titleId = useId();
  const summaryId = useId();
  const ratioGradientId = `${titleId}-colorRatio`;
  const bonusGradientId = `${titleId}-colorBonus`;
  const shouldReduceMotion = useReducedMotion();

  const formatRatio = (ratio: number) => ratioFormatter.format(ratio);
  const isBonusMode = mode === "bonus";

  const ratioZoom = useChartZoom(data.points, `${timeRange}:ratio`);
  const bonusZoom = useChartZoom(data.bonusPoints, `${timeRange}:bonus`);
  const activeZoom = isBonusMode ? bonusZoom : ratioZoom;

  const visibleRatioPoints = ratioZoom.visibleSeries;
  const visibleBonusPoints = bonusZoom.visibleSeries;

  const ratios = visibleRatioPoints.map((point) => point.分享率);
  const ratioScale = computeShareRatioScale(ratios, timeRange);
  const activeRatioDomain =
    ratioScale.hasOutlierSpike && scaleMode === "focused"
      ? ratioScale.focusedDomain
      : ratioScale.fullDomain;

  const bonusValues = visibleBonusPoints
    .map((point) => point.魔力值)
    .filter((value): value is number => value !== null);
  const minBonus = bonusValues.length > 0 ? Math.min(...bonusValues) : 0;
  const maxBonus = bonusValues.length > 0 ? Math.max(...bonusValues) : 1;
  const bonusRange = Math.max(0, maxBonus - minBonus);
  const bonusPadding = Math.max(1, bonusRange * 0.25);
  const bonusDomain: [number, number] = [
    Math.max(0, minBonus - bonusPadding),
    maxBonus + bonusPadding,
  ];

  const latestRatioPoint =
    data.points.length > 0 ? data.points[data.points.length - 1] : null;
  const latestBonusPoint =
    [...data.bonusPoints].reverse().find((point) => point.魔力值 !== null) ??
    null;

  const summary = isBonusMode
    ? latestBonusPoint && latestBonusPoint.魔力值 !== null
      ? `魔力值趋势图，共 ${bonusValues.length} 个数据点。当前魔力值 ${bonusFormatter.format(data.currentBonus ?? latestBonusPoint.魔力值)}，时间 ${formatPanelTooltipDateTime(latestBonusPoint.timestamp)}${data.bonusDelta !== null ? `；区间变化 ${formatSignedBonus(data.bonusDelta)}` : ""}${data.bonusHourlyRate !== null ? `；约 ${formatSignedBonus(data.bonusHourlyRate)}/时` : ""}。`
      : "当前时间范围内暂无魔力值数据。"
    : latestRatioPoint
      ? `分享率趋势图，共 ${data.points.length} 个数据点。最新分享率 ${formatRatio(latestRatioPoint.分享率)}，时间 ${formatPanelTooltipDateTime(latestRatioPoint.timestamp)}；区间最低 ${formatRatio(ratioScale.minRatio)}，最高 ${formatRatio(ratioScale.maxRatio)}。`
      : "当前时间范围内暂无分享率数据。";

  return (
    <Card>
      <CardContent className="p-4 md:p-6">
        <div className="mb-3 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
          <h3
            id={titleId}
            className="font-heading text-sm font-semibold md:text-base"
          >
            {isBonusMode ? "魔力值变化趋势" : "分享率变化趋势"}
          </h3>
          <div className="flex flex-wrap items-center gap-2">
            {activeZoom.isZoomed && (
              <Button
                type="button"
                variant="outline"
                size="xs"
                className="h-7 gap-1 px-2 text-xs"
                onClick={activeZoom.resetZoom}
              >
                <RotateCcw className="size-3" aria-hidden="true" />
                重置缩放
              </Button>
            )}
            <SegmentedControl
              ariaLabel="分享率与魔力值切换"
              value={mode}
              options={CHART_MODE_OPTIONS}
              onValueChange={setMode}
              itemClassName="h-7 px-2.5 text-xs"
            />
          </div>
        </div>

        <div className="mb-4 flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          {isBonusMode ? (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 tabular-nums">
              {data.currentBonus !== null && (
                <span>
                  当前魔力{" "}
                  <strong className="font-medium text-foreground">
                    {bonusFormatter.format(data.currentBonus)}
                  </strong>
                </span>
              )}
              {data.bonusDelta !== null && (
                <span>
                  区间变化{" "}
                  <strong className="font-medium text-foreground">
                    {formatSignedBonus(data.bonusDelta)}
                  </strong>
                </span>
              )}
              {data.bonusHourlyRate !== null && (
                <span>
                  估算速率{" "}
                  <strong className="font-medium text-foreground">
                    {formatSignedBonus(data.bonusHourlyRate)}/时
                  </strong>
                </span>
              )}
            </div>
          ) : (
            <div className="flex flex-wrap items-center gap-2 tabular-nums">
              {latestRatioPoint && (
                <span>
                  当前{" "}
                  <strong className="font-medium text-foreground">
                    {formatRatio(latestRatioPoint.分享率)}
                  </strong>
                </span>
              )}
              {ratioScale.hasOutlierSpike && (
                <div className="inline-flex items-center gap-1.5">
                  <Badge variant="outline" className="h-6 px-2 text-[11px]">
                    {scaleMode === "focused"
                      ? `聚焦常态 (峰值 ${peakFormatter.format(ratioScale.peakValue)})`
                      : `全局刻度 (峰值 ${peakFormatter.format(ratioScale.peakValue)})`}
                  </Badge>
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    className="h-6 px-2 text-[11px]"
                    onClick={() =>
                      setScaleMode((prev) =>
                        prev === "focused" ? "full" : "focused",
                      )
                    }
                  >
                    {scaleMode === "focused" ? "全局刻度" : "聚焦常态"}
                  </Button>
                </div>
              )}
            </div>
          )}

          <div className="flex flex-wrap gap-3 text-xs text-foreground">
            <span className="flex items-center gap-1">
              <span
                className={
                  isBonusMode
                    ? "size-2 rounded-full bg-[var(--chart-4)]"
                    : "size-2 rounded-full bg-[var(--chart-3)]"
                }
                aria-hidden="true"
              />{" "}
              {isBonusMode ? "魔力值" : "分享率"}
            </span>
          </div>
        </div>

        <p id={summaryId} className="sr-only">
          {summary}
        </p>

        {isBonusMode && data.bonusPoints.length === 0 ? (
          <div className="flex h-[250px] w-full items-center justify-center rounded-lg border border-dashed text-xs text-muted-foreground md:h-[300px]">
            当前时间范围内暂无魔力值历史样本。
          </div>
        ) : !isBonusMode && data.points.length === 0 ? (
          <div className="flex h-[250px] w-full items-center justify-center rounded-lg border border-dashed text-xs text-muted-foreground md:h-[300px]">
            当前时间范围内暂无分享率历史样本。
          </div>
        ) : (
          <div className="h-[250px] w-full md:h-[300px]">
            <div
              role="img"
              aria-labelledby={titleId}
              aria-describedby={summaryId}
              onDoubleClick={activeZoom.resetZoom}
              className="h-full w-full select-none cursor-crosshair"
            >
              <ResponsiveContainer width="100%" height="100%">
                {isBonusMode ? (
                  <AreaChart
                    data={visibleBonusPoints}
                    onMouseDown={bonusZoom.handleMouseDown}
                    onMouseMove={bonusZoom.handleMouseMove}
                    onMouseUp={bonusZoom.handleMouseUp}
                    onMouseLeave={bonusZoom.handleMouseLeave}
                  >
                    <defs>
                      <linearGradient
                        id={bonusGradientId}
                        x1="0"
                        y1="0"
                        x2="0"
                        y2="1"
                      >
                        <stop
                          offset="5%"
                          stopColor="var(--chart-4)"
                          stopOpacity={0.2}
                        />
                        <stop
                          offset="95%"
                          stopColor="var(--chart-4)"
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
                      domain={bonusDomain}
                      tickFormatter={(value: number) =>
                        bonusFormatter.format(value)
                      }
                      width={56}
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
                      formatter={(value: number) => bonusFormatter.format(value)}
                    />
                    <Area
                      type="monotone"
                      dataKey="魔力值"
                      stroke="var(--chart-4)"
                      strokeWidth={2}
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      fillOpacity={1}
                      fill={`url(#${bonusGradientId})`}
                      isAnimationActive={!shouldReduceMotion}
                    />
                    {bonusZoom.refAreaLeft !== null &&
                      bonusZoom.refAreaRight !== null && (
                        <ReferenceArea
                          x1={bonusZoom.refAreaLeft}
                          x2={bonusZoom.refAreaRight}
                          strokeOpacity={0.35}
                          fill="var(--primary)"
                          fillOpacity={0.14}
                        />
                      )}
                  </AreaChart>
                ) : (
                  <AreaChart
                    data={visibleRatioPoints}
                    onMouseDown={ratioZoom.handleMouseDown}
                    onMouseMove={ratioZoom.handleMouseMove}
                    onMouseUp={ratioZoom.handleMouseUp}
                    onMouseLeave={ratioZoom.handleMouseLeave}
                  >
                    <defs>
                      <linearGradient
                        id={ratioGradientId}
                        x1="0"
                        y1="0"
                        x2="0"
                        y2="1"
                      >
                        <stop
                          offset="5%"
                          stopColor="var(--chart-3)"
                          stopOpacity={0.18}
                        />
                        <stop
                          offset="95%"
                          stopColor="var(--chart-3)"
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
                      domain={activeRatioDomain}
                      allowDataOverflow={
                        ratioScale.hasOutlierSpike && scaleMode === "focused"
                      }
                      tickFormatter={(value: number) => formatRatio(value)}
                      width={52}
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
                      formatter={(value: number) => formatRatio(value)}
                    />
                    <Area
                      type="monotone"
                      dataKey="分享率"
                      stroke="var(--chart-3)"
                      strokeWidth={2}
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      fillOpacity={1}
                      fill={`url(#${ratioGradientId})`}
                      isAnimationActive={!shouldReduceMotion}
                    />
                    {ratioZoom.refAreaLeft !== null &&
                      ratioZoom.refAreaRight !== null && (
                        <ReferenceArea
                          x1={ratioZoom.refAreaLeft}
                          x2={ratioZoom.refAreaRight}
                          strokeOpacity={0.35}
                          fill="var(--primary)"
                          fillOpacity={0.14}
                        />
                      )}
                  </AreaChart>
                )}
              </ResponsiveContainer>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
