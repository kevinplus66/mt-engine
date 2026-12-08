import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import packageInfo from "@/package.json";
import { AppShell } from "@/components/layout/navbar";
import type { RuntimeHealth } from "@/hooks/use-runtime-status";
import type { DnsHealthStatus, RuntimeStatus } from "@/lib/types";

let mockHealth: RuntimeHealth | null = "live";
let mockRuntimeStatus: Partial<RuntimeStatus> | undefined = undefined;

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
}));

vi.mock("next-themes", () => ({
  useTheme: () => ({
    resolvedTheme: "light",
    setTheme: vi.fn(),
  }),
}));

vi.mock("@/hooks/use-runtime-status", () => ({
  useRuntimeStatus: () => ({
    data: mockRuntimeStatus,
    error: undefined,
    isLoading: false,
    health: mockHealth,
  }),
}));

describe("AppShell", () => {
  beforeEach(() => {
    mockHealth = "live";
    mockRuntimeStatus = undefined;
  });

  afterEach(() => {
    cleanup();
  });

  it("shows the app version under the logo instead of Coss Console copy", () => {
    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.getByText(`v${packageInfo.version}`)).toBeTruthy();
    expect(screen.queryByText("Coss Console")).toBeNull();
  });

  it("reflects runtime health in the status badge", () => {
    mockHealth = "offline";
    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.getByText("offline")).toBeTruthy();
    expect(screen.queryByText("live")).toBeNull();
  });

  it("hides the status badge before the first status response", () => {
    mockHealth = null;
    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.queryByText("live")).toBeNull();
    expect(screen.queryByText("offline")).toBeNull();
  });

  it("labels the theme toggle with the target mode", () => {
    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.getByLabelText("切换到深色模式")).toBeTruthy();
  });

  it("renders a compact DNS indicator without an alert banner when dns.status is ok", () => {
    const dns: DnsHealthStatus = {
      status: "ok",
      checked_at: "2026-12-08T06:00:00Z",
      targets: [
        {
          host: "api.m-team.cc",
          status: "ok",
          ips: ["104.26.10.1"],
          latency_ms: 12.4,
          error: null,
        },
      ],
      error: null,
    };
    mockRuntimeStatus = { dns };

    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    const badge = screen.getByText("DNS");
    expect(badge).toBeTruthy();
    expect(
      screen.getByLabelText("DNS 正常 | api.m-team.cc: 104.26.10.1 (12ms)"),
    ).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders a warning badge and alert banner when dns.status is degraded", () => {
    const dns: DnsHealthStatus = {
      status: "degraded",
      checked_at: "2026-12-08T06:00:00Z",
      targets: [
        {
          host: "api.m-team.cc",
          status: "ok",
          ips: ["104.26.10.1"],
          latency_ms: 15,
          error: null,
        },
        {
          host: "tracker.m-team.cc",
          status: "error",
          ips: [],
          latency_ms: 0,
          error: "Name or service not known",
        },
      ],
      error: "部分域名解析失败",
    };
    mockHealth = "stale";
    mockRuntimeStatus = { dns };

    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.getByText("DNS 降级")).toBeTruthy();
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("DNS 解析降级");
    expect(alert.textContent).toContain("部分域名解析失败");
    expect(alert.textContent).toContain("tracker.m-team.cc");
    expect(alert.textContent).toContain("Name or service not known");
  });

  it("renders an error badge and alert banner when dns.status is error", () => {
    const dns: DnsHealthStatus = {
      status: "error",
      checked_at: "2026-12-08T06:00:00Z",
      targets: [
        {
          host: "api.m-team.cc",
          status: "error",
          ips: [],
          latency_ms: 0,
          error: "Temporary failure in name resolution",
        },
      ],
      error: "所有目标域名解析失败",
    };
    mockHealth = "stale";
    mockRuntimeStatus = { dns };

    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.getByText("DNS 异常")).toBeTruthy();
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain("DNS 解析异常");
    expect(alert.textContent).toContain("所有目标域名解析失败");
    expect(alert.textContent).toContain("api.m-team.cc");
    expect(alert.textContent).toContain("Temporary failure in name resolution");
  });

  it("renders fallback alert guidance when dns.status is error without details", () => {
    mockRuntimeStatus = {
      dns: {
        status: "error",
        checked_at: null,
        targets: [],
        error: null,
      },
    };

    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain(
      "检测到 DNS 健康检查异常，请检查容器 DNS 或代理配置。",
    );
  });

  it("hides DNS badge and alert banner when dns.status is unknown", () => {
    mockRuntimeStatus = {
      dns: {
        status: "unknown",
        checked_at: null,
        targets: [],
        error: null,
      },
    };

    render(
      <AppShell>
        <div>content</div>
      </AppShell>,
    );

    expect(screen.queryByText("DNS")).toBeNull();
    expect(screen.queryByText("DNS 异常")).toBeNull();
    expect(screen.queryByText("DNS 降级")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
