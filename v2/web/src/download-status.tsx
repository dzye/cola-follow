import { date, percent } from "./client";
import Badge from "./sera/badge";

export type DownloadEvidence = {
  pack: boolean;
  sample: boolean;
  cleaned?: number;
  selectionProgress: number | null;
  wholeProgress: number | null;
  stationStatus:
    "confirmed" | "inactive" | "partial" | "history" | "unknown" | "stale";
  stationChecked: number | null;
};

const labels = {
  confirmed: "站方已认可做种",
  inactive: "站方未确认做种",
  partial: "站方仅记录部分下载",
  history: "站方有历史做种记录",
  unknown: "站方做种待核实",
  stale: "站方回执已过期",
};

export function DownloadStatus({ row }: { row: DownloadEvidence }) {
  if (row.sample || row.cleaned) return null;
  const state = row.stationStatus || "unknown";
  const whole = row.wholeProgress;
  return (
    <span className="tag-list">
      {row.pack && (
        <Badge
          variant={
            row.selectionProgress === 1
              ? "success"
              : row.selectionProgress == null
                ? "warning"
                : "default"
          }
        >
          {row.selectionProgress === 1
            ? "选集已完成"
            : row.selectionProgress == null
              ? "选集待核实"
              : "选集未完成 · " + percent(row.selectionProgress)}
        </Badge>
      )}
      <Badge
        variant={
          whole === 1 ? "success" : whole == null ? "warning" : "secondary"
        }
      >
        {whole === 1
          ? "整包已完成"
          : whole == null
            ? "整包待核实"
            : "整包未完成 · " + percent(whole)}
      </Badge>
      <Badge
        size="sm"
        variant={
          state === "confirmed"
            ? "success"
            : ["partial", "unknown", "stale"].includes(state)
              ? "warning"
              : "secondary"
        }
      >
        {labels[state]}
      </Badge>
      {row.stationChecked && (
        <span className="text-xs">站方核对 {date(row.stationChecked)}</span>
      )}
    </span>
  );
}
