import type { TaskEvent } from "./protocol";

type Counts = {
  succeeded: number;
  succeededWithWarnings: number;
  skipped: number;
  skippedWithWarnings: number;
  failed: number;
};

export type RunState = {
  running: boolean;
  total: number | null;
  currentItem: string | null;
  counts: Counts;
  warnings: Array<{ code: string; message: string }>;
  cleanTempSummary: null | { deleted_count: number; skipped_active_count: number; skipped_uncertain_count: number; failed_count: number };
  sequence: number;
  error: null | { code: string; message: string };
};

export const initialRunState: RunState = {
  running: false,
  total: null,
  currentItem: null,
  counts: { succeeded: 0, succeededWithWarnings: 0, skipped: 0, skippedWithWarnings: 0, failed: 0 },
  warnings: [],
  cleanTempSummary: null,
  sequence: 0,
  error: null,
};

export function describeCleanTempSummary(summary: NonNullable<RunState["cleanTempSummary"]>): string {
  return `已删除 ${summary.deleted_count}，跳过活动目录 ${summary.skipped_active_count}，跳过不确定目录 ${summary.skipped_uncertain_count}，失败 ${summary.failed_count}`;
}

export type RunAction =
  | { type: "protocol_event"; event: TaskEvent }
  | { type: "process_closed"; exitCode: number | null }
  | { type: "run_failed" | "terminal_missing" | "duplicate_terminal" | "invalid_json" }
  | { type: "reset" };

const errorFor = (type: Exclude<RunAction["type"], "protocol_event" | "reset">): { code: string; message: string } => {
  const codes = {
    process_closed: "CLI_PROCESS_EXITED",
    run_failed: "CLI_RUN_FAILED",
    terminal_missing: "CLI_PROTOCOL_TERMINAL_MISSING",
    duplicate_terminal: "CLI_PROTOCOL_DUPLICATE_TERMINAL",
    invalid_json: "CLI_PROTOCOL_INVALID_JSON",
  } as const;
  return { code: codes[type], message: type.replaceAll("_", " ") };
};

export function reduceRunState(state: RunState, action: RunAction): RunState {
  if (action.type === "reset") return { ...initialRunState, running: true };
  if (action.type !== "protocol_event") return { ...state, running: false, error: errorFor(action.type) };
  const { event } = action;
  let next: RunState = { ...state, sequence: event.sequence };
  if (event.event === "run_started") return { ...initialRunState, running: true, sequence: event.sequence };
  if (event.event === "item_started") return { ...next, currentItem: event.item.item_key };
  if (event.event === "item_succeeded") {
    const field = event.warnings.length ? "succeededWithWarnings" : "succeeded";
    next = { ...next, currentItem: null, counts: { ...next.counts, [field]: next.counts[field] + 1 }, warnings: [...next.warnings, ...event.warnings] };
  } else if (event.event === "item_skipped") {
    const field = event.warnings.length ? "skippedWithWarnings" : "skipped";
    next = { ...next, currentItem: null, counts: { ...next.counts, [field]: next.counts[field] + 1 }, warnings: [...next.warnings, ...event.warnings] };
  } else if (event.event === "item_failed") {
    next = { ...next, currentItem: null, counts: { ...next.counts, failed: next.counts.failed + 1 }, error: { code: event.error.code, message: event.error.message } };
  } else if (event.event === "run_failed") {
    next = { ...next, running: false, error: { code: event.error.code, message: event.error.message } };
  } else if (event.event === "run_completed") {
    next = event.result_kind === "clean_temp_summary"
      ? { ...next, running: false, cleanTempSummary: event.summary }
      : { ...next, running: false, total: event.summary.total };
  }
  return next;
}

export class ProgressView {
  state: RunState = initialRunState;
  constructor(private readonly root: HTMLElement) {}
  dispatch(action: RunAction): void { this.state = reduceRunState(this.state, action); this.render(); }
  render(): void {
    const { counts } = this.state;
    this.root.replaceChildren();
    const summary = this.state.cleanTempSummary
      ? describeCleanTempSummary(this.state.cleanTempSummary)
      : `成功 ${counts.succeeded}，成功（警告）${counts.succeededWithWarnings}，跳过 ${counts.skipped}，跳过（警告）${counts.skippedWithWarnings}，失败 ${counts.failed}`;
    this.root.createEl("div", { text: this.state.total === null ? summary : `总计 ${this.state.total}；${summary}` });
    if (this.state.currentItem) this.root.createEl("div", { text: `当前：${this.state.currentItem}` });
    if (this.state.warnings.length) {
      const details = this.root.createEl("details");
      details.createEl("summary", { text: `警告 (${this.state.warnings.length})` });
      for (const warning of this.state.warnings) details.createEl("div", { text: `${warning.code}: ${warning.message}` });
    }
    if (this.state.error) this.root.createEl("div", { text: `${this.state.error.code}: ${this.state.error.message}`, cls: "literature-pipeline-error" });
  }
}
