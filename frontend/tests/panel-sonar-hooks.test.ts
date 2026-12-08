import { act, renderHook } from "@testing-library/react";
import type { KeyedMutator } from "swr";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "@/lib/toast";
import { deletePanelTorrents } from "@/lib/api";
import { historyFetcher } from "../hooks/use-panel-history";
import { usePanelTorrentActions } from "../hooks/use-panel-torrent-actions";
import { shareRatioFetcher } from "../hooks/use-panel-share-ratio";
import { torrentsFetcher } from "../hooks/use-panel-torrents";
import { fetcher } from "../lib/api";
import { CONFIG } from "../lib/constants";
import type { PanelTorrent } from "../lib/panel-torrents";
import { matchesSonarFilters } from "../hooks/use-sonar-torrent-view";
import type { Torrent } from "../lib/types";

vi.mock("@/lib/toast", () => ({
  toast: {
    error: vi.fn(),
    success: vi.fn(),
  },
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("../lib/api")>("../lib/api");
  return {
    ...actual,
    deletePanelTorrents: vi.fn(),
  };
});

const panelError = "PANEL collector unavailable";
const originalApiBase = CONFIG.API_BASE;

function setApiBase(apiBase: string) {
  (CONFIG as { API_BASE: string }).API_BASE = apiBase;
}

function stubPanelResponse(body: unknown) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () =>
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    ),
  );
}

afterEach(() => {
  setApiBase(originalApiBase);
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("PANEL fetchers", () => {
  it("prefixes relative API SWR keys without changing already-prefixed or non-API URLs", async () => {
    setApiBase("/panel-base");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      void input;
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);

    await fetcher("/api/panel/torrents");
    await fetcher("/panel-base/api/panel/torrents");
    await fetcher("https://example.test/api/panel/torrents");
    await fetcher("/health");

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/panel-base/api/panel/torrents",
      "/panel-base/api/panel/torrents",
      "https://example.test/api/panel/torrents",
      "/health",
    ]);
  });

  it("propagates torrent response errors to SWR", async () => {
    stubPanelResponse({ error: panelError, torrents: [] });

    await expect(torrentsFetcher("/api/panel/torrents")).rejects.toThrow(
      panelError,
    );
  });

  it("propagates history response errors to SWR", async () => {
    stubPanelResponse({ error: panelError, data_points: [] });

    await expect(
      historyFetcher("/api/panel/history?range=24h"),
    ).rejects.toThrow(panelError);
  });

  it("propagates share-ratio response errors to SWR", async () => {
    stubPanelResponse({ error: panelError, data_points: [] });

    await expect(
      shareRatioFetcher("/api/panel/share-ratio?range=24h"),
    ).rejects.toThrow(panelError);
  });

  it("stops carrying traffic after cumulative counters go flat", async () => {
    stubPanelResponse({
      range: "24h",
      aggregation: "none",
      data_points: [
        { timestamp: 0, mteam: { uploaded: 100, downloaded: 200 } },
        { timestamp: 60, mteam: { uploaded: 160, downloaded: 260 } },
        { timestamp: 120, mteam: { uploaded: 160, downloaded: 260 } },
        { timestamp: 180, mteam: { uploaded: 160, downloaded: 260 } },
        { timestamp: 240, mteam: { uploaded: 160, downloaded: 260 } },
        { timestamp: 300, mteam: { uploaded: 160, downloaded: 260 } },
        { timestamp: 360, mteam: { uploaded: 160, downloaded: 260 } },
        { timestamp: 420, mteam: { uploaded: 160, downloaded: 260 } },
      ],
    });

    const result = await historyFetcher("/api/panel/history?range=24h");

    expect(result.defaultMode).toBe("mteam_delta");
    expect(result.qbSpeedSeries).toEqual([]);
    expect(result.mteamDeltaSeries[result.mteamDeltaSeries.length - 1]).toMatchObject({
      上传: 0,
      下载: 0,
    });
    expect(result.calibration).toMatchObject({
      mteamUploadDelta: 60,
      mteamDownloadDelta: 60,
      freeDownloadDelta: 0,
      hasQbData: false,
      hasMteamData: true,
    });
  });

  it("builds qB minute-level speed series, M-Team calibration, and FREE download delta", async () => {
    stubPanelResponse({
      range: "6h",
      aggregation: "none",
      data_points: [
        {
          timestamp: 0,
          mteam: { uploaded: 1000, downloaded: 500 },
          qbittorrent: {
            uploaded: 1000,
            downloaded: 2000,
            upload_speed: 2048,
            download_speed: 1048576,
          },
        },
        {
          timestamp: 60,
          mteam: { uploaded: 2000, downloaded: 700 },
          qbittorrent: {
            uploaded: 2500,
            downloaded: 5000,
            upload_speed: 4096,
            download_speed: 2097152,
          },
        },
        {
          timestamp: 120,
          mteam: { uploaded: 2500, downloaded: 700 },
          qbittorrent: {
            uploaded: 1000, // 模拟 qB 删种/重启后计数器回落
            downloaded: 1000,
            upload_speed: 1024,
            download_speed: 524288,
          },
        },
        {
          timestamp: 180,
          mteam: { uploaded: 3000, downloaded: 900 },
          qbittorrent: {
            uploaded: 1600,
            downloaded: 3000,
            upload_speed: 3072,
            download_speed: 1572864,
          },
        },
      ],
    });

    const result = await historyFetcher("/api/panel/history?range=6h");

    expect(result.defaultMode).toBe("qb_speed");
    expect(result.qbSpeedSeries.map((p) => [p.timestamp, p.上传速率, p.下载速率])).toEqual([
      [0, 2048, 1048576],
      [60000, 4096, 2097152],
      [120000, 1024, 524288],
      [180000, 3072, 1572864],
    ]);
    // qB positive download deltas: (5000 - 2000) + (3000 - 1000) = 5000
    // M-Team billed download delta: 900 - 500 = 400
    // FREE download delta: 5000 - 400 = 4600
    expect(result.calibration).toEqual({
      mteamUploadDelta: 2000,
      mteamDownloadDelta: 400,
      qbUploadDelta: 2100,
      qbDownloadDelta: 5000,
      freeDownloadDelta: 4600,
      hasQbData: true,
      hasMteamData: true,
    });
  });

  it("preserves true low share-ratio dips, null bonus gaps, and computes bonus stats", async () => {
    stubPanelResponse({
      range: "24h",
      current: 3,
      highest: 3,
      lowest: 0.4,
      current_bonus: 1250.5,
      bonus_delta: 50.5,
      data_points: [
        { timestamp: 0, share_ratio: 0, bonus: 1200 },
        { timestamp: 1800, share_ratio: 0.4, bonus: null },
        { timestamp: 3600, share_ratio: 1, bonus: 1240 },
        { timestamp: 7200, share_ratio: 3, bonus: 1250.5 },
      ],
    });

    const result = await shareRatioFetcher("/api/panel/share-ratio?range=24h");

    expect(result.points.map((point) => [point.timestamp, point.分享率])).toEqual([
      [1800000, 0.4],
      [3600000, 1],
      [7200000, 3],
    ]);
    expect(result.bonusPoints.map((point) => point.魔力值)).toEqual([
      1200,
      null,
      1240,
      1250.5,
    ]);
    expect(result.currentBonus).toBe(1250.5);
    expect(result.bonusDelta).toBe(50.5);
    // 50.5 over 2 hours => 25.3/h
    expect(result.bonusHourlyRate).toBe(25.3);
  });
});

describe("SONAR remaining-time filters", () => {
  const unknownRemainingTorrent: Torrent = {
    id: "unknown-remaining",
    name: "Unknown remaining torrent",
    size: 5 * 1024 ** 3,
    size_display: "5 GB",
    seeders: 8,
    leechers: 0,
    discount: "FREE",
    discount_label: "FREE",
    created_date: "2026-06-03",
    detail_url: "https://example.test/torrents/unknown-remaining",
    user_status: "none",
    category: 401,
    mode: "normal",
  };

  const baseFilters = {
    statusFilter: "all",
    search: "",
    sizeFilter: "all",
    seederFilter: "all",
    modeFilter: "all",
  } as const;

  it("keeps unknown remaining times in the all bucket", () => {
    expect(
      matchesSonarFilters(unknownRemainingTorrent, {
        ...baseFilters,
        remainingFilter: "all",
      }),
    ).toBe(true);
  });

  it("excludes unknown remaining times from every concrete bucket", () => {
    const concreteRemainingFilters = [
      "critical",
      "danger",
      "warning",
      "safe",
      "plenty",
    ] as const;

    for (const remainingFilter of concreteRemainingFilters) {
      expect(
        matchesSonarFilters(unknownRemainingTorrent, {
          ...baseFilters,
          remainingFilter,
        }),
      ).toBe(false);
    }
  });
});

describe("PANEL torrent actions", () => {
  it("sends explicit delete_files true and keeps the dialog open when delete fails", async () => {
    vi.mocked(deletePanelTorrents).mockResolvedValue({
      success: false,
      deleted_count: 0,
      failed: ["hash-1"],
      error: "qBittorrent refused delete",
    });
    const mutate = vi.fn() as unknown as KeyedMutator<PanelTorrent[]>;
    const { result } = renderHook(() =>
      usePanelTorrentActions(undefined, mutate),
    );

    act(() => {
      result.current.requestDelete("hash-1", "Ubuntu ISO");
    });

    await act(async () => {
      await result.current.confirmDelete();
    });

    expect(deletePanelTorrents).toHaveBeenCalledWith({
      hashes: ["hash-1"],
      delete_files: true,
    });
    expect(toast.error).toHaveBeenCalledWith("qBittorrent refused delete");
    expect(toast.success).not.toHaveBeenCalled();
    expect(mutate).not.toHaveBeenCalled();
    expect(result.current.deleteTarget).toEqual({
      hash: "hash-1",
      name: "Ubuntu ISO",
    });
    expect(result.current.isDeleting).toBe(false);
  });
});
