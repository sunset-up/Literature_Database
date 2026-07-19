import { EventEmitter } from "node:events";
import { describe, expect, it, vi } from "vitest";
import { CliClient, buildPipelineEnvironment, normalizeMarkerOptions } from "../src/cli-client";
import { doctorResponseSchema, inspectItemResponseSchema, listItemsResponseSchema } from "../src/protocol";

type TestChild = EventEmitter & { stdout: EventEmitter; stderr: EventEmitter; kill: ReturnType<typeof vi.fn> };
const settings = { zoteroDatabase: "C:/用户 数据/Zotero/zotero.sqlite", zoteroDataDirectory: "C:/用户 数据/Zotero", vaultOutputRoot: "文献库", markerOptionsJson: '{"paginate_output":true,"output_format":"markdown"}', allowExternalImages: true, logLevel: "INFO", logMaxBytes: 5242880, logBackupCount: 3, logRetentionDays: 14 };
const started = '{"protocol_version":1,"run_id":"r","sequence":1,"event":"run_started","timestamp":"2026-07-10T11:00:00Z"}\n';
const completed = '{"protocol_version":1,"run_id":"r","sequence":2,"event":"run_completed","timestamp":"2026-07-10T11:00:01Z","result_kind":"item_summary","summary":{"total":0,"succeeded":0,"succeeded_with_warnings":0,"skipped":0,"skipped_with_warnings":0,"failed":0}}\n';

function fixture() {
  const child = new EventEmitter() as TestChild;
  child.stdout = new EventEmitter(); child.stderr = new EventEmitter(); child.kill = vi.fn(() => true);
  const spawn = vi.fn(() => child);
  return { child, spawn, client: new CliClient(spawn as never) };
}

describe("environment", () => {
  it("maps every setting and stably sorts allowlisted marker options", () => {
    const env = buildPipelineEnvironment({ KEEP: "yes" }, settings);
    expect(env).toMatchObject({ KEEP: "yes", LITERATURE_PIPELINE_ZOTERO_DB: settings.zoteroDatabase, LITERATURE_PIPELINE_ZOTERO_DATA_DIR: settings.zoteroDataDirectory, LITERATURE_PIPELINE_OUTPUT_ROOT: "文献库", LITERATURE_PIPELINE_MARKER_OPTIONS_JSON: '{"disable_image_extraction":false,"force_ocr":false,"output_format":"markdown","paginate_output":true,"redo_inline_math":false,"strip_existing_ocr":false}', LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES: "true", LITERATURE_PIPELINE_LOG_LEVEL: "INFO", LITERATURE_PIPELINE_LOG_MAX_BYTES: "5242880", LITERATURE_PIPELINE_LOG_BACKUP_COUNT: "3", LITERATURE_PIPELINE_LOG_RETENTION_DAYS: "14" });
    expect(() => normalizeMarkerOptions('{"output_format":"markdown","unknown":1}')).toThrow();
  });
});

describe("runTask", () => {
  it("spawns argv without shell and parses split JSONL", async () => {
    const { child, spawn, client } = fixture(); const seen: string[] = [];
    const promise = client.runTask("C:/Conda Envs/python.exe", ["convert"], settings, event => seen.push(event.event));
    child.stdout.emit("data", Buffer.from(started.slice(0, 20))); child.stdout.emit("data", Buffer.from(started.slice(20) + completed)); child.emit("close", 0);
    await expect(promise).resolves.toMatchObject({ events: [{ event: "run_started" }, { event: "run_completed" }] });
    expect(seen).toEqual(["run_started", "run_completed"]);
    expect(spawn).toHaveBeenCalledWith("C:/Conda Envs/python.exe", ["convert"], expect.objectContaining({ shell: false, windowsHide: true }));
  });

  it("rejects a complete final JSON event without its terminating LF", async () => {
    const { child, client } = fixture();
    const promise = client.runTask("python", ["convert"], settings);
    child.stdout.emit("data", Buffer.from(started + completed.slice(0, -1)));
    child.emit("close", 0);
    await expect(promise).rejects.toMatchObject({ code: "CLI_PROTOCOL_INVALID_JSON" });
  });

  it.each([
    ["between events", started + "\n" + completed],
    ["at the end", started + completed + "\n"],
  ])("rejects an empty JSONL frame %s", async (_location, output) => {
    const { child, client } = fixture();
    const promise = client.runTask("python", ["convert"], settings);
    child.stdout.emit("data", Buffer.from(output));
    child.emit("close", 0);
    await expect(promise).rejects.toMatchObject({ code: "CLI_PROTOCOL_INVALID_JSON" });
  });

  it("rejects CRLF-framed task output", async () => {
    const { child, client } = fixture();
    const promise = client.runTask("python", ["convert"], settings);
    child.stdout.emit("data", Buffer.from((started + completed).replaceAll("\n", "\r\n")));
    child.emit("close", 0);
    await expect(promise).rejects.toMatchObject({ code: "CLI_PROTOCOL_INVALID_JSON" });
  });

  it.each([
    ["missing terminal", started, 0, "CLI_PROTOCOL_TERMINAL_MISSING"],
    ["invalid json", "not-json\n", 0, "CLI_PROTOCOL_INVALID_JSON"],
    ["stdout text", started + "noise\n", 0, "CLI_PROTOCOL_INVALID_JSON"],
    ["nonzero without terminal", started, 2, "CLI_PROCESS_EXITED"],
  ])("rejects %s", async (_name, output, code, expected) => {
    const { child, client } = fixture(); const promise = client.runTask("python", ["convert"], settings); child.stdout.emit("data", Buffer.from(output)); child.emit("close", code); await expect(promise).rejects.toMatchObject({ code: expected });
  });

  it("keeps stderr isolated and accepts a terminal before nonzero exit", async () => {
    const log = vi.fn(); const { child, client } = fixture(); const promise = client.runTask("python", ["convert"], settings, undefined, log); child.stderr.emit("data", Buffer.from("secret noise")); child.stdout.emit("data", Buffer.from(started + completed)); child.emit("close", 2); await expect(promise).resolves.toBeDefined(); expect(log).toHaveBeenCalledWith("secret noise");
  });

  it("accepts normal run_failed and reports it as the terminal", async () => {
    const { child, client } = fixture();
    const promise = client.runTask("python", ["convert"], settings);
    child.stdout.emit("data", Buffer.from(started + '{"protocol_version":1,"run_id":"r","sequence":2,"event":"item_started","timestamp":"2026-07-10T11:00:01Z","item":{"item_key":"ABCD2345"}}\n' + '{"protocol_version":1,"run_id":"r","sequence":3,"event":"run_failed","timestamp":"2026-07-10T11:00:02Z","error":{"code":"INTERNAL_ERROR","message":"bad","suggestion":"inspect","retryable":false}}\n'));
    child.emit("close", 2);
    await expect(promise).resolves.toMatchObject({ terminal: { event: "run_failed" } });
  });

  it("preserves UTF-8 when a task character is split across chunks", async () => {
    const { child, client } = fixture(); const promise = client.runTask("python", ["convert"], settings);
    const output = Buffer.from(started + '{"protocol_version":1,"run_id":"r","sequence":2,"event":"run_failed","timestamp":"2026-07-10T11:00:02Z","error":{"code":"INTERNAL_ERROR","message":"错误信息","suggestion":"检查日志","retryable":false}}\n');
    const boundary = output.indexOf(Buffer.from("错误")) + 1;
    child.stdout.emit("data", output.subarray(0, boundary)); child.stdout.emit("data", output.subarray(boundary)); child.emit("close", 2);
    await expect(promise).resolves.toMatchObject({ terminal: { error: { message: "错误信息", suggestion: "检查日志" } } });
  });

  it.each([
    ["changed run id", started + '{"protocol_version":1,"run_id":"other","sequence":2,"event":"run_failed","timestamp":"2026-07-10T11:00:01Z","error":{"code":"INTERNAL_ERROR","message":"m","suggestion":"s","retryable":false}}\n', "CLI_PROTOCOL_RUN_ID_CHANGED"],
    ["sequence gap", started + '{"protocol_version":1,"run_id":"r","sequence":3,"event":"run_failed","timestamp":"2026-07-10T11:00:01Z","error":{"code":"INTERNAL_ERROR","message":"m","suggestion":"s","retryable":false}}\n', "CLI_PROTOCOL_SEQUENCE_INVALID"],
    ["event after terminal", started + completed + '{"protocol_version":1,"run_id":"r","sequence":3,"event":"run_failed","timestamp":"2026-07-10T11:00:02Z","error":{"code":"INTERNAL_ERROR","message":"m","suggestion":"s","retryable":false}}\n', "CLI_PROTOCOL_EVENT_AFTER_TERMINAL"],
  ])("rejects protocol state violation: %s", async (_name, output, expected) => {
    const { child, client } = fixture(); const promise = client.runTask("python", ["convert"], settings); child.stdout.emit("data", Buffer.from(output)); child.emit("close", 0); await expect(promise).rejects.toMatchObject({ code: expected });
  });

  it("kills all active children on dispose", () => {
    const { child, client } = fixture(); void client.runTask("python", ["convert"], settings); client.dispose(); expect(child.kill).toHaveBeenCalled();
  });

  it("retries children whose kill returns false or throws and continues to later children", () => {
    const children = Array.from({ length: 3 }, () => {
      const child = new EventEmitter() as TestChild;
      child.stdout = new EventEmitter(); child.stderr = new EventEmitter(); child.kill = vi.fn(() => true);
      return child;
    });
    children[0]!.kill.mockReturnValueOnce(false).mockReturnValueOnce(true);
    children[1]!.kill.mockImplementationOnce(() => { throw new Error("busy"); }).mockReturnValueOnce(true);
    const spawn = vi.fn().mockReturnValueOnce(children[0]).mockReturnValueOnce(children[1]).mockReturnValueOnce(children[2]);
    const client = new CliClient(spawn as never);
    for (let index = 0; index < 3; index += 1) void client.runTask("python", ["convert"], settings);

    expect(() => client.dispose()).not.toThrow();
    expect(children.map((child) => child.kill.mock.calls.length)).toEqual([1, 1, 1]);
    client.dispose();
    expect(children.map((child) => child.kill.mock.calls.length)).toEqual([2, 2, 1]);
  });

  it("rejects stably and kills the child when onEvent throws", async () => {
    const { child, client } = fixture();
    const promise = client.runTask("python", ["convert"], settings, () => { throw new Error("view disposed"); });

    expect(() => child.stdout.emit("data", Buffer.from(started))).not.toThrow();
    child.emit("close", null);

    await expect(promise).rejects.toMatchObject({ code: "CLI_CALLBACK_FAILED" });
    expect(child.kill).toHaveBeenCalled();
  });

  it("rejects stably and kills the child when task stderr callback throws", async () => {
    const { child, client } = fixture();
    const promise = client.runTask("python", ["convert"], settings, undefined, () => { throw new Error("logger unavailable"); });

    expect(() => child.stderr.emit("data", Buffer.from("diagnostic"))).not.toThrow();
    child.emit("close", null);

    await expect(promise).rejects.toMatchObject({ code: "CLI_CALLBACK_FAILED" });
    expect(child.kill).toHaveBeenCalled();
  });
});

describe("runQuery", () => {
  async function query(schema: typeof listItemsResponseSchema, text: string, exitCode = 0) { const { child, client } = fixture(); const promise = client.runQuery("python", ["list-items", "--cursor", "next token"], settings, schema); child.stdout.emit("data", Buffer.from(text)); child.emit("close", exitCode); return promise; }

  it("parses list pagination with surrounding whitespace", async () => {
    await expect(query(listItemsResponseSchema, ' \n {"protocol_version":1,"items":[{"item_key":"ABCD2345","title":"T","creators":[],"year":null,"date_modified":"2026-07-10T11:00:00Z","has_convertible_pdf":true}],"next_cursor":"next token"}\n')).resolves.toMatchObject({ next_cursor: "next token" });
  });

  it("passes cursor as an independent argv value and isolates stderr", async () => {
    const log = vi.fn(); const { child, client, spawn } = fixture();
    const promise = client.runQuery("python", ["list-items", "--cursor", "next token"], settings, listItemsResponseSchema, log);
    child.stderr.emit("data", Buffer.from("diagnostic only"));
    child.stdout.emit("data", Buffer.from('{"protocol_version":1,"items":[],"next_cursor":null}')); child.emit("close", 0);
    await expect(promise).resolves.toMatchObject({ items: [] });
    expect(spawn).toHaveBeenCalledWith("python", ["list-items", "--cursor", "next token"], expect.objectContaining({ shell: false }));
    expect(log).toHaveBeenCalledWith("diagnostic only");
  });

  it("preserves UTF-8 when a query character is split across chunks", async () => {
    const { child, client } = fixture(); const promise = client.runQuery("python", ["list-items"], settings, listItemsResponseSchema);
    const output = Buffer.from('{"protocol_version":1,"items":[{"item_key":"ABCD2345","title":"中文标题","creators":[],"year":null,"date_modified":"2026-07-10T11:00:00Z","has_convertible_pdf":true}],"next_cursor":null}');
    const boundary = output.indexOf(Buffer.from("中文")) + 1;
    child.stdout.emit("data", output.subarray(0, boundary)); child.stdout.emit("data", output.subarray(boundary)); child.emit("close", 0);
    await expect(promise).resolves.toMatchObject({ items: [{ title: "中文标题" }] });
  });

  it("rejects stably and kills the child when query stderr callback throws", async () => {
    const { child, client } = fixture();
    const promise = client.runQuery("python", ["list-items"], settings, listItemsResponseSchema, () => { throw new Error("logger unavailable"); });

    expect(() => child.stderr.emit("data", Buffer.from("diagnostic"))).not.toThrow();
    child.emit("close", null);

    await expect(promise).rejects.toMatchObject({ code: "CLI_CALLBACK_FAILED" });
    expect(child.kill).toHaveBeenCalled();
  });

  it("parses inspect multiple attachments and doctor", async () => {
    const inspect = fixture(); const p1 = inspect.client.runQuery("python", ["inspect-item"], settings, inspectItemResponseSchema); inspect.child.stdout.emit("data", Buffer.from('{"protocol_version":1,"item_key":"ABCD2345","pdf_candidates":[{"attachment_item_key":"EFGH6789","title":null,"filename":"a.pdf","attachment_kind":"stored","selected_by_default":true,"selection_reason":"only"},{"attachment_item_key":"IJKL2345","title":"linked","filename":null,"attachment_kind":"linked","selected_by_default":false,"selection_reason":null}]}')); inspect.child.emit("close", 0); await expect(p1).resolves.toMatchObject({ pdf_candidates: [{ attachment_kind: "stored" }, { attachment_kind: "linked" }] });
    const doctor = fixture(); const p2 = doctor.client.runQuery("python", ["doctor"], settings, doctorResponseSchema); doctor.child.stdout.emit("data", Buffer.from('{"protocol_version":1,"ok":true,"checks":[]}')); doctor.child.emit("close", 0); await expect(p2).resolves.toMatchObject({ ok: true });
  });

  it.each([["two documents", '{}\n{}', 0], ["plain text", 'noise', 0], ["schema mismatch", '{"protocol_version":1,"items":[]}', 0]])("rejects %s", async (_name, text, exit) => await expect(query(listItemsResponseSchema, text, exit)).rejects.toBeDefined());

  it("prefers a structured query error on nonzero exit", async () => {
    await expect(query(listItemsResponseSchema, '{"protocol_version":1,"error":{"code":"INVALID_REQUEST","message":"bad","suggestion":"fix","retryable":false}}', 2)).rejects.toMatchObject({ code: "INVALID_REQUEST", retryable: false });
  });
});
