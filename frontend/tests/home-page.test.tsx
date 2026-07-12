import { cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import Home from "@/app/page";

const mocks = vi.hoisted(() => ({ useHomeMediaWall: vi.fn() }));

vi.mock("@/hooks/use-home-media-wall", () => ({
  useHomeMediaWall: mocks.useHomeMediaWall,
}));

vi.mock("@/components/common/page-scaffold", () => ({
  PageScaffold: ({ children }: { children: ReactNode }) => <main>{children}</main>,
}));

vi.mock("@/components/common/state-card", () => ({
  StateCard: ({ title, description }: { title: string; description: string }) => (
    <section>
      <h2>{title}</h2>
      <p>{description}</p>
    </section>
  ),
}));

vi.mock("@/components/home/media-wall", () => ({
  EmptyMediaWall: () => <div>empty-media-wall</div>,
  HomeMediaWall: () => <div>home-media-wall</div>,
  HomeMediaWallLoading: () => <div>loading-media-wall</div>,
}));

const emptyData = {
  stale: false,
  refresh_status: "empty" as const,
  rails: [
    {
      id: "western_series" as const,
      title: "英美剧更新",
      description: "4K 美剧、英剧和英语剧集更新",
      items: [],
    },
  ],
};

describe("Home page media wall states", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("shows the request error instead of the ordinary empty state", () => {
    mocks.useHomeMediaWall.mockReturnValue({
      data: emptyData,
      error: new Error("media wall request failed"),
      isLoading: false,
      mutate: vi.fn(),
      isValidating: false,
    });

    render(<Home />);

    expect(screen.getByText("加载媒体墙失败")).toBeTruthy();
    expect(screen.getByText("media wall request failed")).toBeTruthy();
    expect(screen.queryByText("empty-media-wall")).toBeNull();
  });

  it("keeps the ordinary empty state when the request succeeds", () => {
    mocks.useHomeMediaWall.mockReturnValue({
      data: emptyData,
      error: undefined,
      isLoading: false,
      mutate: vi.fn(),
      isValidating: false,
    });

    render(<Home />);

    expect(screen.getByText("empty-media-wall")).toBeTruthy();
    expect(screen.queryByText("加载媒体墙失败")).toBeNull();
  });

  it("shows a structured refresh failure instead of the ordinary empty state", () => {
    mocks.useHomeMediaWall.mockReturnValue({
      data: {
        ...emptyData,
        stale: true,
        refresh_status: "error",
        last_error: "M-Team source returned no items",
      },
      error: undefined,
      isLoading: false,
      mutate: vi.fn(),
      isValidating: false,
    });

    render(<Home />);

    expect(screen.getByText("媒体墙刷新失败")).toBeTruthy();
    expect(screen.getByText(/M-Team source returned no items.*后台会在下一轮重试/)).toBeTruthy();
    expect(screen.queryByText("empty-media-wall")).toBeNull();
  });

  it("shows incomplete source diagnostics instead of the ordinary empty state", () => {
    mocks.useHomeMediaWall.mockReturnValue({
      data: {
        ...emptyData,
        stale: true,
        refresh_status: "ok",
        diagnostics: {
          missing_sources: ["hot"],
          stale_sources: ["movies"],
        },
      },
      error: undefined,
      isLoading: false,
      mutate: vi.fn(),
      isValidating: false,
    });

    render(<Home />);

    expect(screen.getByText("媒体来源尚未就绪")).toBeTruthy();
    expect(screen.getByText(/hot、movies.*后台会继续分批刷新/)).toBeTruthy();
    expect(screen.queryByText("empty-media-wall")).toBeNull();
  });
});
