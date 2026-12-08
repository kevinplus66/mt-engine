import { describe, expect, it } from "vitest";
import {
  DEFAULT_SCHEDULE_POLICY,
  parsePilotConfig,
  resolveSchedulePolicy,
} from "../lib/pilot-schema";

const productionPilotConfig = {
  download: {
    enabled: true,
    max_active_tasks: 20,
    interval_seconds: 300,
    save_path: "/downloads/mt_free_farm",
    disk_usage_threshold: 90,
    rules: {
      min_size_gb: 20,
      max_size_gb: 500,
      discount_types: ["FREE", "_2X_FREE"],
      include_keywords: [],
      exclude_keywords: ["AUDIOBOOK"],
      max_seeders: 10,
      min_leechers: 100,
      prefer_scarce_upload_window: false,
      min_upload_window_score: 0,
      weight_size: -1,
      weight_free_time: 2,
      weight_age: 0.5,
      weight_seeders: 1,
    },
  },
  cleanup: {
    enabled: true,
    min_share_ratio: 0,
    min_seed_time_hours: 1,
    max_download_time_hours: 12,
    dead_seed_minutes: 30,
    dead_seed_max_ratio: 0.01,
    min_current_users: 5,
    min_upload_speed_kbps: 200,
    require_low_upload_speed_for_activity_cleanup: false,
    use_connected_peers_for_activity: false,
    allow_ratio_safe_early_cleanup: false,
    recently_cleaned_cooldown_hours: 0,
    elimination_ratio: 0,
    disk_pressure_elimination_ratio: 0,
  },
  enable_notification: true,
  cleanup_before_download: false,
};

describe("pilotConfigSchema", () => {
  it("accepts the current production PILOT config shape", () => {
    expect(parsePilotConfig(productionPilotConfig)).toEqual({
      ...productionPilotConfig,
      schedule: DEFAULT_SCHEDULE_POLICY,
    });
  });

  it("rejects unsafe low download intervals", () => {
    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        download: {
          ...productionPilotConfig.download,
          interval_seconds: 30,
        },
      })
    ).toThrow(/interval_seconds/);
  });

  it("rejects an empty save path", () => {
    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        download: {
          ...productionPilotConfig.download,
          save_path: "",
        },
      })
    ).toThrow(/save_path/);
  });

  it("rejects disk pressure cleanup ratios above the allowed range", () => {
    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        cleanup: {
          ...productionPilotConfig.cleanup,
          disk_pressure_elimination_ratio: 51,
        },
      })
    ).toThrow(/disk_pressure_elimination_ratio/);
  });

  it("applies default values for partial schedule policy", () => {
    const parsed = parsePilotConfig({
      ...productionPilotConfig,
      schedule: {},
    });

    expect(parsed.schedule).toEqual(DEFAULT_SCHEDULE_POLICY);
    expect(resolveSchedulePolicy(undefined)).toEqual(DEFAULT_SCHEDULE_POLICY);
  });

  it("rejects schedule when min_upload_mib exceeds max_upload_mib", () => {
    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          min_upload_mib: 10,
          max_upload_mib: 5,
        },
      })
    ).toThrow(/min_upload_mib must be <= max_upload_mib/);
  });

  it("rejects schedule when jitter_min_minutes exceeds jitter_max_minutes", () => {
    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          jitter_min_minutes: 30,
          jitter_max_minutes: 10,
        },
      })
    ).toThrow(/jitter_min_minutes must be <= jitter_max_minutes/);
  });

  it("rejects out-of-range schedule hours, upload rates, and jitter minutes", () => {
    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          quiet_start_hour: 24,
        },
      })
    ).toThrow(/quiet_start_hour/);

    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          min_upload_mib: 0.05,
        },
      })
    ).toThrow(/min_upload_mib/);

    expect(() =>
      parsePilotConfig({
        ...productionPilotConfig,
        schedule: {
          ...DEFAULT_SCHEDULE_POLICY,
          jitter_max_minutes: 121,
        },
      })
    ).toThrow(/jitter_max_minutes/);
  });
});
