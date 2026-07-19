import { describe, expect, it } from "vitest";
import {
  createProtocolState,
  doctorResponseSchema,
  taskEventSchema,
  transitionProtocolState,
} from "../src/protocol";

const base = {
  protocol_version: 1,
  run_id: "r1",
  timestamp: "2026-07-10T11:00:00Z",
};
const warning = { code: "LOG_WRITE_WARNING", message: "m", suggestion: "s", retryable: false };
const error = { code: "INTERNAL_ERROR", message: "m", suggestion: "s", retryable: false };
const item = { item_key: "ABCD2345" };
const summary = { total: 1, succeeded: 1, succeeded_with_warnings: 0, skipped: 0, skipped_with_warnings: 0, failed: 0 };

function validate(rows: unknown[]): void {
  const state = createProtocolState();
  for (const row of rows) transitionProtocolState(state, taskEventSchema.parse(row));
}

describe("taskEventSchema", () => {
  it("accepts all seven strict event shapes", () => {
    const events = [
      { ...base, sequence: 1, event: "run_started" },
      { ...base, sequence: 2, event: "item_started", item },
      { ...base, sequence: 3, event: "item_succeeded", item, warnings: [warning] },
      { ...base, sequence: 4, event: "item_skipped", item, reason: "fingerprints_match", warnings: [] },
      { ...base, sequence: 5, event: "item_failed", item, error },
      { ...base, sequence: 6, event: "run_completed", result_kind: "item_summary", summary },
      { ...base, sequence: 7, event: "run_failed", error },
    ];
    for (const event of events) expect(taskEventSchema.parse(event).event).toBe(event.event);
  });

  it("requires warnings and retryable and rejects extra fields", () => {
    expect(() => taskEventSchema.parse({ ...base, sequence: 1, event: "item_skipped", item, reason: "x" })).toThrow();
    expect(() => taskEventSchema.parse({ ...base, sequence: 1, event: "item_succeeded", item, warnings: [{ code: "LOG_WRITE_WARNING", message: "m", suggestion: "s" }] })).toThrow();
    expect(() => taskEventSchema.parse({ ...base, sequence: 1, event: "run_started", extra: true })).toThrow();
  });

  it("accepts only real UTC second timestamps", () => {
    for (const timestamp of ["0000-01-01T00:00:00Z", "2026-02-30T11:00:00Z", "2026-07-10T11:00:00.1Z", "2026-07-10T11:00:00+00:00"])
      expect(() => taskEventSchema.parse({ ...base, timestamp, sequence: 1, event: "run_started" })).toThrow();
  });

  it("uses a discriminated strict completed union", () => {
    const parsed = taskEventSchema.parse({ ...base, sequence: 1, event: "run_completed", result_kind: "clean_temp_summary", summary: { deleted_count: 1, skipped_active_count: 0, skipped_uncertain_count: 0, failed_count: 0 }, details: { deleted: ["a"], skipped_active: [], skipped_uncertain: [], errors: [] } });
    expect(parsed.event === "run_completed" && parsed.result_kind).toBe("clean_temp_summary");
    expect(() => taskEventSchema.parse({ ...base, sequence: 1, event: "run_completed", result_kind: "item_summary", summary, details: null })).toThrow();
    expect(() => taskEventSchema.parse({ ...base, sequence: 1, event: "run_completed", result_kind: "clean_temp_summary", summary: { deleted_count: 0, skipped_active_count: 0, skipped_uncertain_count: 0, failed_count: 0 } })).toThrow();
  });
});

describe("protocol stream state", () => {
  const started = { ...base, sequence: 1, event: "run_started" };
  const itemStarted = { ...base, sequence: 2, event: "item_started", item };
  const succeeded = { ...base, sequence: 3, event: "item_succeeded", item, warnings: [] };
  const completed = { ...base, sequence: 4, event: "run_completed", result_kind: "item_summary", summary };

  it("accepts normal single and batch streams", () => {
    expect(() => validate([started, itemStarted, succeeded, completed])).not.toThrow();
    const item2 = { item_key: "EFGH6789" };
    expect(() => validate([started, itemStarted, succeeded, { ...base, sequence: 4, event: "item_started", item: item2 }, { ...base, sequence: 5, event: "item_skipped", item: item2, reason: "match", warnings: [] }, { ...base, sequence: 6, event: "run_completed", result_kind: "item_summary", summary: { ...summary, total: 2, skipped: 1 } }])).not.toThrow();
  });

  it("accepts run_failed while an item is active", () => {
    expect(() => validate([started, itemStarted, { ...base, sequence: 3, event: "run_failed", error }])).not.toThrow();
  });

  it.each([
    ["first event", [{ ...started, event: "run_failed", error }]],
    ["run id change", [started, { ...itemStarted, run_id: "r2" }]],
    ["sequence gap", [started, { ...itemStarted, sequence: 4 }]],
    ["sequence repeat", [started, { ...itemStarted, sequence: 1 }]],
    ["terminal without start", [started, { ...succeeded, sequence: 2 }]],
    ["double item terminal", [started, itemStarted, succeeded, { ...succeeded, sequence: 4 }]],
    ["active on completed", [started, itemStarted, { ...completed, sequence: 3 }]],
    ["after terminal", [started, { ...base, sequence: 2, event: "run_failed", error }, { ...base, sequence: 3, event: "run_failed", error }]],
  ])("rejects %s", (_name, rows) => expect(() => validate(rows)).toThrowError(expect.objectContaining({ code: expect.stringMatching(/^CLI_PROTOCOL_/) })));
});

describe("doctorResponseSchema", () => {
  it("requires ok to match every check including empty checks", () => {
    expect(doctorResponseSchema.parse({ protocol_version: 1, ok: true, checks: [] }).ok).toBe(true);
    expect(() => doctorResponseSchema.parse({ protocol_version: 1, ok: false, checks: [] })).toThrow();
    expect(() => doctorResponseSchema.parse({ protocol_version: 1, ok: true, checks: [{ name: "x", ok: false, code: "INTERNAL_ERROR", message: "m", suggestion: null }] })).toThrow();
  });
});
