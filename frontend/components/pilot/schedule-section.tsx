"use client";

import {
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion";
import { Fieldset, FieldsetLegend } from "@/components/ui/fieldset";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { NumericField, SectionHeader } from "@/components/pilot/config-fields";
import type { ConfigValidationErrors } from "@/lib/pilot-validation";
import type { SchedulePolicy } from "@/lib/types";

interface ScheduleSectionProps {
  schedule: SchedulePolicy;
  errors: ConfigValidationErrors;
  onUpdate: (key: keyof SchedulePolicy, value: unknown, changedFieldId?: string) => void;
}

export function ScheduleSection({
  schedule,
  errors,
  onUpdate,
}: ScheduleSectionProps) {
  const maxUploadError =
    errors["max-upload-mib"] ??
    (schedule.max_upload_mib < schedule.min_upload_mib
      ? "最大上传速率不能小于最小上传速率"
      : undefined);

  const jitterMaxError =
    errors["jitter-max-minutes"] ??
    (schedule.jitter_max_minutes < schedule.jitter_min_minutes
      ? "最大波动间隔不能小于最小波动间隔"
      : undefined);

  return (
    <AccordionItem value="schedule-settings">
      <AccordionTrigger className="px-4 py-4">
        <SectionHeader title="时段与动态限速" />
      </AccordionTrigger>
      <AccordionContent className="px-4 pb-5">
        <div className="space-y-6">
          <Fieldset className="space-y-4">
            <FieldsetLegend>静默休眠时段</FieldsetLegend>
            <div className="space-y-2">
              <div className="flex items-center gap-3">
                <Switch
                  id="quiet-hours-enabled"
                  checked={schedule.quiet_hours_enabled}
                  onCheckedChange={(checked) =>
                    onUpdate("quiet_hours_enabled", checked, "quiet-hours-enabled")
                  }
                />
                <Label htmlFor="quiet-hours-enabled">
                  启用静默休眠时段（北京时间）
                </Label>
              </div>
              <p className="text-muted-foreground text-xs leading-5">
                静默时段内 PILOT 将停止拉取新种，并暂停带有 PILOT 标签的任务；未托管或保种任务不受影响、继续运行。支持跨午夜时段（如 18:00 至次日 02:00）。
              </p>
            </div>
            <div className="grid gap-4 sm:grid-cols-2">
              <NumericField
                id="quiet-start-hour"
                label="开始小时（北京时间）"
                min={0}
                max={23}
                value={schedule.quiet_start_hour}
                onChange={(value) =>
                  onUpdate("quiet_start_hour", value, "quiet-start-hour")
                }
                description="0-23（例如 18 表示 18:00）"
                error={errors["quiet-start-hour"]}
              />
              <NumericField
                id="quiet-end-hour"
                label="结束小时（北京时间）"
                min={0}
                max={23}
                value={schedule.quiet_end_hour}
                onChange={(value) =>
                  onUpdate("quiet_end_hour", value, "quiet-end-hour")
                }
                description="0-23（例如 2 表示 02:00）"
                error={errors["quiet-end-hour"]}
              />
            </div>
          </Fieldset>

          <Separator />

          <Fieldset className="space-y-4">
            <FieldsetLegend>非高峰动态上传限速</FieldsetLegend>
            <div className="space-y-2">
              <div className="flex items-center gap-3">
                <Switch
                  id="dynamic-upload-limit-enabled"
                  checked={schedule.dynamic_upload_limit_enabled}
                  onCheckedChange={(checked) =>
                    onUpdate(
                      "dynamic_upload_limit_enabled",
                      checked,
                      "dynamic-upload-limit-enabled",
                    )
                  }
                />
                <Label htmlFor="dynamic-upload-limit-enabled">
                  启用非高峰动态上传限速
                </Label>
              </div>
              <p className="text-muted-foreground text-xs leading-5">
                在非静默时段内按设定的时间间隔随机波动上传限速（MiB/s），避免长时间固定满速上传。
              </p>
            </div>
            <div className="grid gap-4 sm:grid-cols-2">
              <NumericField
                id="min-upload-mib"
                label="最小上传速率（MiB/s）"
                min={0.1}
                max={500}
                step={0.1}
                value={schedule.min_upload_mib}
                onChange={(value) =>
                  onUpdate("min_upload_mib", value, "min-upload-mib")
                }
                description="0.1-500 MiB/s"
                error={errors["min-upload-mib"]}
              />
              <NumericField
                id="max-upload-mib"
                label="最大上传速率（MiB/s）"
                min={0.1}
                max={500}
                step={0.1}
                value={schedule.max_upload_mib}
                onChange={(value) =>
                  onUpdate("max_upload_mib", value, "max-upload-mib")
                }
                description="0.1-500 MiB/s，需不小于最小上传速率"
                error={maxUploadError}
              />
              <NumericField
                id="jitter-min-minutes"
                label="波动间隔最小值（分钟）"
                min={1}
                max={120}
                value={schedule.jitter_min_minutes}
                onChange={(value) =>
                  onUpdate("jitter_min_minutes", value, "jitter-min-minutes")
                }
                description="1-120 分钟"
                error={errors["jitter-min-minutes"]}
              />
              <NumericField
                id="jitter-max-minutes"
                label="波动间隔最大值（分钟）"
                min={1}
                max={120}
                value={schedule.jitter_max_minutes}
                onChange={(value) =>
                  onUpdate("jitter_max_minutes", value, "jitter-max-minutes")
                }
                description="1-120 分钟，需不小于最小值"
                error={jitterMaxError}
              />
            </div>
          </Fieldset>
        </div>
      </AccordionContent>
    </AccordionItem>
  );
}
