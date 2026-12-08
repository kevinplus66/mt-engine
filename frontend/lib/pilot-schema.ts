import { z } from "zod";
import type { AutomationConfig, SchedulePolicy } from "./types";

export const DEFAULT_SCHEDULE_POLICY: SchedulePolicy = {
  quiet_hours_enabled: false,
  quiet_start_hour: 18,
  quiet_end_hour: 2,
  dynamic_upload_limit_enabled: false,
  min_upload_mib: 2.0,
  max_upload_mib: 5.0,
  jitter_min_minutes: 5,
  jitter_max_minutes: 15,
};

export function resolveSchedulePolicy(
  schedule?: Partial<SchedulePolicy>,
): SchedulePolicy {
  return {
    ...DEFAULT_SCHEDULE_POLICY,
    ...schedule,
  };
}

const ruleConfigSchema = z.object({
  min_size_gb: z.number().min(0),
  max_size_gb: z.number().min(0),
  discount_types: z.array(z.string()),
  include_keywords: z.array(z.string()),
  exclude_keywords: z.array(z.string()),
  max_seeders: z.number().int().min(0),
  min_leechers: z.number().int().min(0),
  prefer_scarce_upload_window: z.boolean(),
  min_upload_window_score: z.number().min(0).max(1),
  weight_size: z.number().min(-10).max(10),
  weight_free_time: z.number().min(-10).max(10),
  weight_age: z.number().min(-10).max(10),
  weight_seeders: z.number().min(-10).max(10),
});

const downloadPolicySchema = z.object({
  enabled: z.boolean(),
  max_active_tasks: z.number().int().min(1).max(50),
  interval_seconds: z.number().int().min(60),
  save_path: z
    .string()
    .refine((value) => value.trim().length > 0, "save_path is required"),
  disk_usage_threshold: z.number().int().min(50).max(95),
  rules: ruleConfigSchema,
});

const cleanupPolicySchema = z.object({
  enabled: z.boolean(),
  min_share_ratio: z.number().min(0),
  min_seed_time_hours: z.number().int().min(0),
  max_download_time_hours: z.number().int().min(0),
  dead_seed_minutes: z.number().int().min(5),
  dead_seed_max_ratio: z.number().min(0),
  min_current_users: z.number().int().min(0),
  min_upload_speed_kbps: z.number().int().min(0),
  require_low_upload_speed_for_activity_cleanup: z.boolean(),
  use_connected_peers_for_activity: z.boolean(),
  allow_ratio_safe_early_cleanup: z.boolean(),
  recently_cleaned_cooldown_hours: z.number().int().min(0).max(168),
  elimination_ratio: z.number().int().min(0).max(50),
  disk_pressure_elimination_ratio: z.number().int().min(0).max(50),
});

const schedulePolicySchema = z
  .object({
    quiet_hours_enabled: z.boolean().default(DEFAULT_SCHEDULE_POLICY.quiet_hours_enabled),
    quiet_start_hour: z.number().int().min(0).max(23).default(DEFAULT_SCHEDULE_POLICY.quiet_start_hour),
    quiet_end_hour: z.number().int().min(0).max(23).default(DEFAULT_SCHEDULE_POLICY.quiet_end_hour),
    dynamic_upload_limit_enabled: z
      .boolean()
      .default(DEFAULT_SCHEDULE_POLICY.dynamic_upload_limit_enabled),
    min_upload_mib: z.number().min(0.1).max(500).default(DEFAULT_SCHEDULE_POLICY.min_upload_mib),
    max_upload_mib: z.number().min(0.1).max(500).default(DEFAULT_SCHEDULE_POLICY.max_upload_mib),
    jitter_min_minutes: z
      .number()
      .int()
      .min(1)
      .max(120)
      .default(DEFAULT_SCHEDULE_POLICY.jitter_min_minutes),
    jitter_max_minutes: z
      .number()
      .int()
      .min(1)
      .max(120)
      .default(DEFAULT_SCHEDULE_POLICY.jitter_max_minutes),
  })
  .refine((value) => value.min_upload_mib <= value.max_upload_mib, {
    message: "min_upload_mib must be <= max_upload_mib",
    path: ["max_upload_mib"],
  })
  .refine((value) => value.jitter_min_minutes <= value.jitter_max_minutes, {
    message: "jitter_min_minutes must be <= jitter_max_minutes",
    path: ["jitter_max_minutes"],
  });

export const pilotConfigSchema = z.object({
  download: downloadPolicySchema,
  cleanup: cleanupPolicySchema,
  schedule: schedulePolicySchema.default(DEFAULT_SCHEDULE_POLICY),
  enable_notification: z.boolean(),
  cleanup_before_download: z.boolean(),
});

export type PilotConfig = z.infer<typeof pilotConfigSchema>;

export function parsePilotConfig(config: unknown): AutomationConfig {
  return pilotConfigSchema.parse(config);
}
