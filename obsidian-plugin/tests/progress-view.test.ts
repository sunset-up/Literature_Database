import { describe, expect, it } from "vitest";
import { describeCleanTempSummary, initialRunState, reduceRunState } from "../src/progress-view";
import type { TaskEvent } from "../src/protocol";

const base = { protocol_version: 1 as const, run_id: "run", timestamp: "2026-07-17T00:00:00Z" };
const key = (value: string) => ({ item_key: value });

describe("progress reducer", () => {
  it("tracks all five terminal item categories and warnings", () => {
    const events: TaskEvent[] = [
      { ...base, event: "run_started", sequence: 1 },
      { ...base, event: "item_started", sequence: 2, item: key("ABCDEFGH") },
      { ...base, event: "item_succeeded", sequence: 3, item: key("ABCDEFGH"), warnings: [] },
      { ...base, event: "item_started", sequence: 4, item: key("BCDEFGH2") },
      { ...base, event: "item_succeeded", sequence: 5, item: key("BCDEFGH2"), warnings: [{ code: "LOG_WRITE_WARNING", message: "warn", suggestion: "check", retryable: false }] },
      { ...base, event: "item_started", sequence: 6, item: key("CDEFGH23") },
      { ...base, event: "item_skipped", sequence: 7, item: key("CDEFGH23"), reason: "fresh", warnings: [] },
      { ...base, event: "item_started", sequence: 8, item: key("DEFGH234") },
      { ...base, event: "item_skipped", sequence: 9, item: key("DEFGH234"), reason: "fresh", warnings: [{ code: "ORPHAN_ASSET_FOUND", message: "orphan", suggestion: "clean", retryable: false }] },
      { ...base, event: "item_started", sequence: 10, item: key("EFGH2345") },
      { ...base, event: "item_failed", sequence: 11, item: key("EFGH2345"), error: { code: "INVALID_PDF", message: "bad", suggestion: "replace", retryable: false } },
    ];
    const state = events.reduce((value, event) => reduceRunState(value, { type: "protocol_event", event }), initialRunState);
    expect(state.counts).toEqual({ succeeded: 1, succeededWithWarnings: 1, skipped: 1, skippedWithWarnings: 1, failed: 1 });
    expect(state.warnings).toHaveLength(2);
    expect(state.sequence).toBe(11);
    expect(state.currentItem).toBeNull();
  });

  it("stops running after an abnormal process exit while retaining sequence", () => {
    const active = { ...initialRunState, running: true, sequence: 7 };
    const state = reduceRunState(active, { type: "process_closed", exitCode: 2 });
    expect(state.running).toBe(false);
    expect(state.sequence).toBe(7);
    expect(state.error?.code).toBe("CLI_PROCESS_EXITED");
  });

  it.each(["run_failed", "terminal_missing", "duplicate_terminal", "invalid_json"] as const)(
    "clears running for %s",
    (type) => expect(reduceRunState({ ...initialRunState, running: true, sequence: 4 }, { type }).running).toBe(false),
  );

  it("keeps clean-temp results separate from item counts", () => {
    const event: TaskEvent = { ...base, event: "run_completed", sequence: 2, result_kind: "clean_temp_summary", summary: { deleted_count: 3, skipped_active_count: 1, skipped_uncertain_count: 2, failed_count: 0 }, details: { deleted: [], skipped_active: [], skipped_uncertain: [], errors: [] } };
    const state = reduceRunState({ ...initialRunState, running: true }, { type: "protocol_event", event });
    expect(state.cleanTempSummary?.deleted_count).toBe(3);
    expect(state.counts.succeeded).toBe(0);
    expect(state.running).toBe(false);
  });

  it("renders all four clean-temp counters as an independent summary", () => {
    expect(describeCleanTempSummary({ deleted_count: 3, skipped_active_count: 1, skipped_uncertain_count: 2, failed_count: 4 })).toBe(
      "已删除 3，跳过活动目录 1，跳过不确定目录 2，失败 4",
    );
  });
});
