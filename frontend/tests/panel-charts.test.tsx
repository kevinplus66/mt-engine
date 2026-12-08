import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ShareRatioChart,
  computeShareRatioScale,
} from "@/components/panel/share-ratio-chart";
import { StatsGrid } from "@/components/panel/stats-grid";
import { TrafficChart } from "@/components/panel/traffic-chart";
import { filterSeriesByDomain } from "@/hooks/use-chart-zoom";
import type { PanelHistoryData } from "@/hooks/use-panel-history";
import type { PanelShareRatioData } from "@/hooks/use-panel-share-ratio";
import type { PanelStats } from "@/lib/types";

const usePanelHistoryMock = vi.fn();
const usePanelShareRatioMock = vi.fn();

vi.mock("@/hooks/use-panel-history", () => ({
  usePanelHistory: (...args: unknown[]) => usePanelHistoryMock(...args),
}));

vi.mock("@/hooks/use-panel-share-ratio", () => ({
  usePanelShareRatio: (...args: unknown[]) => usePanelShareRatioMock(...args),
}));

vi.mock("recharts", () => ({
  ResponsiveContainer: ({ children }: { children: ReactNode }) => (
    <div data-testid="responsive-container">{children}</div>
  ),
  AreaChart: ({
    data,
    children,
    onMouseDown,
    onMouseMove,
    onMouseUp,
  }: {
    data: { timestamp?: number }[];
    children: ReactNode;
    onMouseDown?: (state: { activeLabel?: number }) => void;
    onMouseMove?: (state: { activeLabel?: number }) => void;
    onMouseUp?: () => void;
  }) => (
    <svg
      data-testid="area-chart"
      data-point-count={data.length}
      onMouseDown={() =>
        onMouseDown?.({ activeLabel: data[1]?.timestamp ?? data[0]?.timestamp })
      }
      onMouseMove={() =>
        onMouseMove?.({
          activeLabel: data[data.length - 2]?.timestamp ?? data[data.length - 1]?.timestamp,
        })
      }
      onMouseUp={() => onMouseUp?.()}
    >
      {children}
    </svg>
  ),
  ReferenceArea: ({
    x1,
    x2,
  }: {
    x1?: number;
    x2?: number;
  }) => <rect data-testid="reference-area" data-x1={x1} data-x2={x2} />,
  Area: ({ dataKey }: { dataKey: string }) => (
    <g data-testid={`area-${dataKey}`} />
  ),
  XAxis: () => null,
  YAxis: ({
    domain,
    allowDataOverflow,
  }: {
    domain?: [number, number];
    allowDataOverflow?: boolean;
  }) => (
    <g
      data-testid="y-axis"
      data-domain={domain ? domain.join(",") : ""}
      data-overflow={String(Boolean(allowDataOverflow))}
    />
  ),
  CartesianGrid: () => null,
  Tooltip: () => null,
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("StatsGrid", () => {
  const baseStats: PanelStats = {
    total_upload: 10 * 1024 ** 3,
    total_download: 2 * 1024 ** 3,
    share_ratio: 5,
    active_torrents: 12,
    seeding_count: 10,
    downloading_count: 2,
    upload_speed: 5 * 1024 ** 2,
    download_speed: 12 * 1024 ** 2,
  };

  it("labels M-Team billed download as 总下载（非 FREE） and shows FREE vs billed download split", () => {
    render(
      <StatsGrid
        stats={baseStats}
        calibration={{
          mteamUploadDelta: 3 * 1024 ** 3,
          mteamDownloadDelta: 512 * 1024 ** 2,
          qbUploadDelta: 3 * 1024 ** 3,
          qbDownloadDelta: 4.5 * 1024 ** 3,
          freeDownloadDelta: 4 * 1024 ** 3,
          hasQbData: true,
          hasMteamData: true,
        }}
      />,
    );

    expect(screen.getByText("总下载（非 FREE）")).toBeTruthy();
    const freeLine = screen.getByText("FREE 下载 4.00 GB");
    const billedLine = screen.getByText("计费下载（非 FREE） 512.00 MB");
    expect(freeLine.tagName).toBe("P");
    expect(billedLine.tagName).toBe("P");
    expect(freeLine).not.toBe(billedLine);
  });
});

describe("TrafficChart", () => {
  const sampleHistory: PanelHistoryData = {
    qbSpeedSeries: [
      { timestamp: 1000, time: "10:00", 上传速率: 1024 * 512, 下载速率: 1024 * 1024 * 4 },
      { timestamp: 61000, time: "10:01", 上传速率: 1024 * 1024, 下载速率: 1024 * 1024 * 8 },
    ],
    mteamDeltaSeries: [
      { timestamp: 1000, time: "10:00", 上传: 1024 ** 3, 下载: 100 * 1024 ** 2 },
      { timestamp: 61000, time: "10:01", 上传: 2 * 1024 ** 3, 下载: 200 * 1024 ** 2 },
    ],
    calibration: {
      mteamUploadDelta: 3 * 1024 ** 3,
      mteamDownloadDelta: 300 * 1024 ** 2,
      qbUploadDelta: 3 * 1024 ** 3,
      qbDownloadDelta: 2 * 1024 ** 3 + 300 * 1024 ** 2,
      freeDownloadDelta: 2 * 1024 ** 3,
      hasQbData: true,
      hasMteamData: true,
    },
    defaultMode: "qb_speed",
  };

  it("defaults to qB 实时速率 and switches cleanly to M-Team 站内增量", () => {
    usePanelHistoryMock.mockReturnValue({
      data: sampleHistory,
      isLoading: false,
      error: undefined,
    });

    render(<TrafficChart timeRange="24h" />);

    expect(screen.getByTestId("area-上传速率")).toBeTruthy();
    expect(screen.getByTestId("area-下载速率")).toBeTruthy();
    expect(screen.getByText(/\+3\.00 GB/)).toBeTruthy();
    expect(screen.getByText(/\+300\.00 MB/)).toBeTruthy();
    expect(screen.getByText(/\+2\.00 GB/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "M-Team 站内增量" }));

    expect(screen.getByTestId("area-上传")).toBeTruthy();
    expect(screen.getByTestId("area-下载")).toBeTruthy();
  });

  it("falls back to M-Team 站内增量 when no qB data points exist", () => {
    usePanelHistoryMock.mockReturnValue({
      data: {
        ...sampleHistory,
        qbSpeedSeries: [],
        calibration: {
          ...sampleHistory.calibration,
          hasQbData: false,
          freeDownloadDelta: 0,
        },
        defaultMode: "mteam_delta",
      },
      isLoading: false,
      error: undefined,
    });

    render(<TrafficChart timeRange="24h" />);

    expect(screen.getByTestId("area-上传")).toBeTruthy();
    expect(screen.getByTestId("area-下载")).toBeTruthy();
  });

  it("supports drag-to-zoom selection and reset on TrafficChart", () => {
    usePanelHistoryMock.mockReturnValue({
      data: {
        ...sampleHistory,
        qbSpeedSeries: [
          { timestamp: 1000, time: "10:00", 上传速率: 100, 下载速率: 200 },
          { timestamp: 2000, time: "10:01", 上传速率: 150, 下载速率: 250 },
          { timestamp: 3000, time: "10:02", 上传速率: 200, 下载速率: 300 },
          { timestamp: 4000, time: "10:03", 上传速率: 250, 下载速率: 350 },
        ],
      },
      isLoading: false,
      error: undefined,
    });

    render(<TrafficChart timeRange="24h" />);

    const chart = screen.getByTestId("area-chart");
    expect(chart.getAttribute("data-point-count")).toBe("4");
    expect(screen.queryByRole("button", { name: "重置缩放" })).toBeNull();

    fireEvent.mouseDown(chart);
    fireEvent.mouseMove(chart);
    expect(screen.getByTestId("reference-area")).toBeTruthy();
    fireEvent.mouseUp(chart);

    expect(screen.getByTestId("area-chart").getAttribute("data-point-count")).toBe("2");
    const resetBtn = screen.getByRole("button", { name: "重置缩放" });
    fireEvent.click(resetBtn);
    expect(screen.getByTestId("area-chart").getAttribute("data-point-count")).toBe("4");
  });
});

describe("ShareRatioChart", () => {
  const outlierData: PanelShareRatioData = {
    points: [
      { timestamp: 0, time: "08:00", 分享率: 1481, 魔力值: 10000 },
      { timestamp: 1800_000, time: "08:30", 分享率: 12.8, 魔力值: 10040 },
      { timestamp: 3600_000, time: "09:00", 分享率: 13.1, 魔力值: 10080 },
      { timestamp: 5400_000, time: "09:30", 分享率: 13.4, 魔力值: 10120 },
      { timestamp: 7200_000, time: "10:00", 分享率: 13.8, 魔力值: 10160 },
    ],
    bonusPoints: [
      { timestamp: 0, time: "08:00", 魔力值: 10000 },
      { timestamp: 1800_000, time: "08:30", 魔力值: 10040 },
      { timestamp: 3600_000, time: "09:00", 魔力值: 10080 },
      { timestamp: 5400_000, time: "09:30", 魔力值: 10120 },
      { timestamp: 7200_000, time: "10:00", 魔力值: 10160 },
    ],
    current: 13.8,
    highest: 1481,
    lowest: 12.8,
    currentBonus: 10160,
    bonusDelta: 160,
    bonusHourlyRate: 80,
  };

  it("detects extreme share-ratio spikes and focuses Y-axis on normal range", () => {
    const scale = computeShareRatioScale(
      [1481, 12.8, 13.1, 13.4, 13.8],
      "24h",
    );

    expect(scale.hasOutlierSpike).toBe(true);
    expect(scale.peakValue).toBe(1481);
    expect(scale.focusedDomain[1]).toBeLessThan(20);
    expect(scale.fullDomain[1]).toBeGreaterThan(1481);
  });

  it("toggles between focused/full scale on outlier spikes and switches to 魔力值 mode", () => {
    usePanelShareRatioMock.mockReturnValue({
      data: outlierData,
      isLoading: false,
      error: undefined,
    });

    render(<ShareRatioChart timeRange="24h" />);

    expect(screen.getByTestId("area-分享率")).toBeTruthy();
    expect(screen.getByText("聚焦常态 (峰值 1,481)")).toBeTruthy();
    expect(screen.getByTestId("y-axis").getAttribute("data-overflow")).toBe("true");

    fireEvent.click(screen.getByRole("button", { name: "全局刻度" }));
    expect(screen.getByText("全局刻度 (峰值 1,481)")).toBeTruthy();
    expect(screen.getByTestId("y-axis").getAttribute("data-overflow")).toBe("false");

    fireEvent.click(screen.getByRole("button", { name: "魔力值" }));
    expect(screen.getByTestId("area-魔力值")).toBeTruthy();
    expect(screen.getByText("10,160")).toBeTruthy();
    expect(screen.getByText("+160")).toBeTruthy();
    expect(screen.getByText("+80/时")).toBeTruthy();
  });

  it("supports drag-to-zoom and resets cleanly on ShareRatioChart", () => {
    usePanelShareRatioMock.mockReturnValue({
      data: outlierData,
      isLoading: false,
      error: undefined,
    });

    render(<ShareRatioChart timeRange="24h" />);

    const chart = screen.getByTestId("area-chart");
    expect(chart.getAttribute("data-point-count")).toBe("5");

    fireEvent.mouseDown(chart);
    fireEvent.mouseMove(chart);
    fireEvent.mouseUp(chart);

    expect(screen.getByTestId("area-chart").getAttribute("data-point-count")).toBe("3");
    fireEvent.click(screen.getByRole("button", { name: "重置缩放" }));
    expect(screen.getByTestId("area-chart").getAttribute("data-point-count")).toBe("5");

    expect(
      filterSeriesByDomain(outlierData.points, [1800_000, 1800_000]).length,
    ).toBe(5);
  });
});
