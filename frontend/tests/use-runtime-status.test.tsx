import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { SWRConfig } from "swr";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useRuntimeStatus } from "@/hooks/use-runtime-status";
import { getRuntimeStatus } from "@/lib/api";
import type { RuntimeStatus } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  getRuntimeStatus: vi.fn(),
}));

const baseRuntimeStatus: RuntimeStatus = {
  status: "ok",
  version: "6.6.2",
  commit: "abc1234",
  timestamp: "2026-12-08T06:00:00Z",
  cache: {
    last_update: "2026-12-08T06:00:00Z",
    last_success: "2026-12-08T06:00:00Z",
    next_refresh: null,
    age_seconds: 10,
    stale: false,
    stale_after_seconds: 600,
    total: 100,
    error: null,
    last_error: null,
  },
  panel_collector: {
    last_started: null,
    last_success: null,
    last_error: null,
    last_duration_seconds: null,
    next_refresh: null,
    heartbeat_age_seconds: null,
    stale: false,
    stale_after_seconds: 600,
  },
  dependencies: {},
  config: {
    debug: false,
    refresh_interval_seconds: 300,
    panel_collect_interval_seconds: 60,
    media_wall_refresh_interval_seconds: 900,
    media_wall_startup_delay_seconds: 10,
    media_wall_source_stagger_seconds: 5,
    media_wall_missing_source_stagger_max_seconds: 30,
    media_wall_metadata_ttl_seconds: 3600,
    media_wall_max_metadata_fetches: 5,
    media_wall_douban_poster_fetches: 2,
    api_delay_seconds: 1,
    qbittorrent_configured: true,
    mteam_token_configured: true,
    mteam_user_configured: true,
  },
  warnings: [],
};

function wrapper({ children }: { children: ReactNode }) {
  return (
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      {children}
    </SWRConfig>
  );
}

afterEach(() => {
  vi.clearAllMocks();
});

describe("useRuntimeStatus DNS health", () => {
  it("reports live when dns.status is ok", async () => {
    vi.mocked(getRuntimeStatus).mockResolvedValueOnce({
      ...baseRuntimeStatus,
      dns: {
        status: "ok",
        checked_at: "2026-12-08T06:00:00Z",
        targets: [],
        error: null,
      },
    });

    const { result } = renderHook(() => useRuntimeStatus(), { wrapper });

    await waitFor(() => expect(result.current.health).toBe("live"));
  });

  it("reports stale when dns.status is degraded", async () => {
    vi.mocked(getRuntimeStatus).mockResolvedValueOnce({
      ...baseRuntimeStatus,
      dns: {
        status: "degraded",
        checked_at: "2026-12-08T06:00:00Z",
        targets: [],
        error: "partial failure",
      },
    });

    const { result } = renderHook(() => useRuntimeStatus(), { wrapper });

    await waitFor(() => expect(result.current.health).toBe("stale"));
  });

  it("reports stale when dns.status is error", async () => {
    vi.mocked(getRuntimeStatus).mockResolvedValueOnce({
      ...baseRuntimeStatus,
      dns: {
        status: "error",
        checked_at: "2026-12-08T06:00:00Z",
        targets: [],
        error: "dns resolution failed",
      },
    });

    const { result } = renderHook(() => useRuntimeStatus(), { wrapper });

    await waitFor(() => expect(result.current.health).toBe("stale"));
  });
});
