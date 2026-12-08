import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConfigForm } from "@/components/pilot/config-form";
import { DEFAULT_SCHEDULE_POLICY } from "@/lib/pilot-schema";
import {
  getConfigSectionsForErrors,
  validateAutomationConfig,
} from "@/lib/pilot-validation";
import type { AutomationConfig } from "@/lib/types";

const baseConfig: AutomationConfig = {
  download: {
    enabled: true,
    max_active_tasks: 5,
    interval_seconds: 300,
    save_path: "/downloads",
    disk_usage_threshold: 85,
    rules: {
      min_size_gb: 1,
      max_size_gb: 50,
      discount_types: ["FREE"],
      include_keywords: [],
      exclude_keywords: [],
      max_seeders: 20,
      min_leechers: 0,
      prefer_scarce_upload_window: false,
      min_upload_window_score: 0,
      weight_size: 1,
      weight_free_time: 2,
      weight_age: 0,
      weight_seeders: -1,
    },
  },
  cleanup: {
    enabled: true,
    min_share_ratio: 2,
    min_seed_time_hours: 24,
    max_download_time_hours: 12,
    dead_seed_minutes: 30,
    dead_seed_max_ratio: 0.2,
    min_current_users: 1,
    min_upload_speed_kbps: 16,
    require_low_upload_speed_for_activity_cleanup: false,
    use_connected_peers_for_activity: false,
    allow_ratio_safe_early_cleanup: false,
    recently_cleaned_cooldown_hours: 0,
    elimination_ratio: 10,
    disk_pressure_elimination_ratio: 5,
  },
  enable_notification: true,
  cleanup_before_download: false,
};

afterEach(() => {
  cleanup();
});

describe("ScheduleSection in ConfigForm", () => {
  it("renders default schedule values when config.schedule is omitted", () => {
    render(
      <ConfigForm
        config={baseConfig}
        openSections={["schedule-settings"]}
        onOpenSectionsChange={vi.fn()}
        onConfigChange={vi.fn()}
      />,
    );

    expect(screen.getByText("时段与动态限速")).toBeTruthy();

    const quietSwitch = screen.getByRole("switch", {
      name: "启用静默休眠时段（北京时间）",
    });
    const dynamicSwitch = screen.getByRole("switch", {
      name: "启用非高峰动态上传限速",
    });

    expect(quietSwitch.getAttribute("aria-checked")).toBe("false");
    expect(dynamicSwitch.getAttribute("aria-checked")).toBe("false");

    expect(
      (screen.getByLabelText("开始小时（北京时间）") as HTMLInputElement).value,
    ).toBe("18");
    expect(
      (screen.getByLabelText("结束小时（北京时间）") as HTMLInputElement).value,
    ).toBe("2");
    expect(
      (screen.getByLabelText("最小上传速率（MiB/s）") as HTMLInputElement).value,
    ).toBe("2");
    expect(
      (screen.getByLabelText("最大上传速率（MiB/s）") as HTMLInputElement).value,
    ).toBe("5");
    expect(
      (screen.getByLabelText("波动间隔最小值（分钟）") as HTMLInputElement).value,
    ).toBe("5");
    expect(
      (screen.getByLabelText("波动间隔最大值（分钟）") as HTMLInputElement).value,
    ).toBe("15");
  });

  it("emits updated schedule config when toggling quiet hours and dynamic upload limit", () => {
    const onConfigChange = vi.fn();

    render(
      <ConfigForm
        config={baseConfig}
        openSections={["schedule-settings"]}
        onOpenSectionsChange={vi.fn()}
        onConfigChange={onConfigChange}
      />,
    );

    fireEvent.click(
      screen.getByRole("switch", { name: "启用静默休眠时段（北京时间）" }),
    );
    expect(onConfigChange).toHaveBeenCalledWith(
      expect.objectContaining({
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          quiet_hours_enabled: true,
        },
      }),
      "quiet-hours-enabled",
    );

    fireEvent.click(
      screen.getByRole("switch", { name: "启用非高峰动态上传限速" }),
    );
    expect(onConfigChange).toHaveBeenCalledWith(
      expect.objectContaining({
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          dynamic_upload_limit_enabled: true,
        },
      }),
      "dynamic-upload-limit-enabled",
    );
  });

  it("shows inline cross-field errors when min values exceed max values", () => {
    render(
      <ConfigForm
        config={{
          ...baseConfig,
          schedule: {
            ...DEFAULT_SCHEDULE_POLICY,
            min_upload_mib: 12,
            max_upload_mib: 4,
            jitter_min_minutes: 30,
            jitter_max_minutes: 10,
          },
        }}
        openSections={["schedule-settings"]}
        onOpenSectionsChange={vi.fn()}
        onConfigChange={vi.fn()}
      />,
    );

    expect(screen.getByText("最大上传速率不能小于最小上传速率")).toBeTruthy();
    expect(screen.getByText("最大波动间隔不能小于最小波动间隔")).toBeTruthy();
  });

  it("renders validation errors passed from the form state", () => {
    render(
      <ConfigForm
        config={{
          ...baseConfig,
          schedule: {
            ...DEFAULT_SCHEDULE_POLICY,
            quiet_start_hour: 25,
          },
        }}
        errors={{
          "quiet-start-hour": "不能大于 23",
        }}
        openSections={["schedule-settings"]}
        onOpenSectionsChange={vi.fn()}
        onConfigChange={vi.fn()}
      />,
    );

    expect(screen.getByText("不能大于 23")).toBeTruthy();
  });
});

describe("validateAutomationConfig schedule rules", () => {
  it("accepts valid boundary schedule values", () => {
    const errors = validateAutomationConfig({
      ...baseConfig,
      schedule: {
        quiet_hours_enabled: true,
        quiet_start_hour: 0,
        quiet_end_hour: 23,
        dynamic_upload_limit_enabled: true,
        min_upload_mib: 0.1,
        max_upload_mib: 500,
        jitter_min_minutes: 1,
        jitter_max_minutes: 120,
      },
    });

    expect(errors).toEqual({});
  });

  it("rejects out-of-range and non-integer schedule fields", () => {
    const errors = validateAutomationConfig({
      ...baseConfig,
      schedule: {
        quiet_hours_enabled: true,
        quiet_start_hour: 24,
        quiet_end_hour: -1,
        dynamic_upload_limit_enabled: true,
        min_upload_mib: 0.05,
        max_upload_mib: 501,
        jitter_min_minutes: 0,
        jitter_max_minutes: 120.5,
      },
    });

    expect(errors["quiet-start-hour"]).toBe("不能大于 23");
    expect(errors["quiet-end-hour"]).toBe("不能小于 0");
    expect(errors["min-upload-mib"]).toBe("不能小于 0.1");
    expect(errors["max-upload-mib"]).toBe("不能大于 500");
    expect(errors["jitter-min-minutes"]).toBe("不能小于 1");
    expect(errors["jitter-max-minutes"]).toBe("请输入整数");
    expect(getConfigSectionsForErrors(errors)).toEqual(["schedule-settings"]);
  });

  it("rejects min > max for upload rate and jitter interval", () => {
    const errors = validateAutomationConfig({
      ...baseConfig,
      schedule: {
        ...DEFAULT_SCHEDULE_POLICY,
        min_upload_mib: 8,
        max_upload_mib: 3,
        jitter_min_minutes: 20,
        jitter_max_minutes: 10,
      },
    });

    expect(errors["max-upload-mib"]).toBe("最大上传速率不能小于最小上传速率");
    expect(errors["jitter-max-minutes"]).toBe("最大波动间隔不能小于最小波动间隔");
    expect(getConfigSectionsForErrors(errors)).toEqual(["schedule-settings"]);
  });
});
