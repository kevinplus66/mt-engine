import { cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  getMediaWallRefreshInterval,
  useHomeMediaWall,
} from "@/hooks/use-home-media-wall";
import type { MediaWallResponse } from "@/lib/types";

const mocks = vi.hoisted(() => ({ useSWR: vi.fn() }));

vi.mock("swr", () => ({ default: mocks.useSWR }));

describe("useHomeMediaWall", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.useRealTimers();
  });

  it("polls at next_refresh with a one-minute retry floor", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-07-13T00:00:00Z"));

    expect(
      getMediaWallRefreshInterval({
        next_refresh: "2026-07-13T02:00:00Z",
      } as MediaWallResponse),
    ).toBe(2 * 60 * 60 * 1000);
    expect(
      getMediaWallRefreshInterval({
        next_refresh: "2026-07-12T23:00:00Z",
      } as MediaWallResponse),
    ).toBe(60 * 1000);
    expect(getMediaWallRefreshInterval()).toBe(10 * 60 * 1000);
  });

  it("revalidates on focus and delegates polling to the adaptive interval", () => {
    renderHook(() => useHomeMediaWall());

    expect(mocks.useSWR).toHaveBeenCalledWith(
      "/api/home/media-wall",
      expect.any(Function),
      {
        refreshInterval: getMediaWallRefreshInterval,
        revalidateOnFocus: true,
      },
    );
  });
});
