import { spawn } from "node:child_process";
import type { EventEmitter } from "node:events";
import { StringDecoder } from "node:string_decoder";
import { z } from "zod";
import {
  createProtocolState,
  ProtocolError,
  queryErrorResponseSchema,
  type QueryErrorResponse,
  type TaskEvent,
  taskEventSchema,
  transitionProtocolState,
} from "./protocol";

export type PluginSettings = {
  zoteroDatabase: string;
  zoteroDataDirectory: string;
  vaultOutputRoot: string;
  markerOptionsJson: string;
  allowExternalImages: boolean;
  logLevel: string;
  logMaxBytes: number;
  logBackupCount: number;
  logRetentionDays: number;
};

type ProcessStream = EventEmitter;
type ProcessLike = EventEmitter & {
  stdout: ProcessStream | null;
  stderr: ProcessStream | null;
  kill(signal?: NodeJS.Signals): boolean;
};
type SpawnProcess = (executable: string, args: string[], options: {
  shell: false;
  windowsHide: true;
  env: NodeJS.ProcessEnv;
}) => ProcessLike;

const markerOptionsSchema = z.object({
  output_format: z.literal("markdown").default("markdown"),
  force_ocr: z.boolean().default(false),
  strip_existing_ocr: z.boolean().default(false),
  redo_inline_math: z.boolean().default(false),
  disable_image_extraction: z.boolean().default(false),
  paginate_output: z.boolean().default(false),
}).strict();

function stableValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stableValue);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([key, nested]) => [key, stableValue(nested)]));
  }
  return value;
}

export function normalizeMarkerOptions(value: string): string {
  let parsed: unknown;
  try { parsed = JSON.parse(value); } catch { throw new ProtocolError("INVALID_MARKER_OPTIONS", "Marker options must be valid JSON"); }
  const result = markerOptionsSchema.safeParse(parsed);
  if (!result.success) throw new ProtocolError("INVALID_MARKER_OPTIONS", "Marker options contain unsupported values");
  return JSON.stringify(stableValue(result.data));
}

export function buildPipelineEnvironment(base: NodeJS.ProcessEnv, settings: PluginSettings): NodeJS.ProcessEnv {
  return {
    ...base,
    LITERATURE_PIPELINE_ZOTERO_DB: settings.zoteroDatabase,
    LITERATURE_PIPELINE_ZOTERO_DATA_DIR: settings.zoteroDataDirectory,
    LITERATURE_PIPELINE_OUTPUT_ROOT: settings.vaultOutputRoot,
    LITERATURE_PIPELINE_MARKER_OPTIONS_JSON: normalizeMarkerOptions(settings.markerOptionsJson),
    LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES: String(settings.allowExternalImages),
    LITERATURE_PIPELINE_LOG_LEVEL: settings.logLevel,
    LITERATURE_PIPELINE_LOG_MAX_BYTES: String(settings.logMaxBytes),
    LITERATURE_PIPELINE_LOG_BACKUP_COUNT: String(settings.logBackupCount),
    LITERATURE_PIPELINE_LOG_RETENTION_DAYS: String(settings.logRetentionDays),
  };
}

export type RunResult = { events: TaskEvent[]; terminal: Extract<TaskEvent, { event: "run_completed" | "run_failed" }> };

export class CliClientError extends Error {
  readonly retryable?: boolean;
  constructor(public readonly code: string, message: string, retryable?: boolean) {
    super(message); this.name = "CliClientError"; this.retryable = retryable;
  }
}

function errorFromQuery(response: QueryErrorResponse): CliClientError {
  return new CliClientError(response.error.code, response.error.message, response.error.retryable);
}

export class CliClient {
  private readonly activeChildren = new Set<ProcessLike>();

  constructor(private readonly spawnProcess: SpawnProcess = spawn as unknown as SpawnProcess) {}

  private start(executable: string, args: readonly string[], settings: PluginSettings): ProcessLike {
    const child = this.spawnProcess(executable, [...args], {
      shell: false,
      windowsHide: true,
      env: buildPipelineEnvironment(process.env, settings),
    });
    this.activeChildren.add(child);
    return child;
  }

  private requestTermination(child: ProcessLike): boolean {
    try { return child.kill(); }
    catch { return false; }
  }

  runQuery<T>(executable: string, args: readonly string[], settings: PluginSettings, schema: z.ZodType<T>, onStderr?: (text: string) => void): Promise<T> {
    const child = this.start(executable, args, settings);
    return new Promise<T>((resolve, reject) => {
      let stdout = "";
      let settled = false;
      const stdoutDecoder = new StringDecoder("utf8");
      const stderrDecoder = new StringDecoder("utf8");
      const failCallback = (): void => {
        if (settled) return;
        settled = true;
        this.requestTermination(child);
        reject(new CliClientError("CLI_CALLBACK_FAILED", "CLI client callback failed"));
      };
      const emitStderr = (text: string): void => {
        if (settled || text.length === 0) return;
        try { onStderr?.(text); }
        catch { failCallback(); }
      };
      child.stdout?.on("data", (chunk: Buffer | string) => { stdout += stdoutDecoder.write(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)); });
      child.stderr?.on("data", (chunk: Buffer | string) => {
        const text = stderrDecoder.write(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
        emitStderr(text);
      });
      child.on("error", (error: Error) => {
        if (!settled) { settled = true; this.activeChildren.delete(child); reject(new CliClientError("CLI_SPAWN_FAILED", error.message)); }
      });
      child.on("close", (code: number | null) => {
        this.activeChildren.delete(child);
        if (settled) return;
        stdout += stdoutDecoder.end();
        const stderrTail = stderrDecoder.end();
        emitStderr(stderrTail);
        if (settled) return;
        settled = true;
        let document: unknown;
        try { document = JSON.parse(stdout.trim()); }
        catch { reject(new CliClientError("CLI_QUERY_INVALID_JSON", "query stdout must contain exactly one JSON document")); return; }
        const structuredError = queryErrorResponseSchema.safeParse(document);
        if (structuredError.success) { reject(errorFromQuery(structuredError.data)); return; }
        if (code !== 0) { reject(new CliClientError("CLI_PROCESS_EXITED", `CLI exited with code ${String(code)}`)); return; }
        const result = schema.safeParse(document);
        if (!result.success) { reject(new CliClientError("CLI_QUERY_SCHEMA_MISMATCH", "query response does not match protocol")); return; }
        resolve(result.data);
      });
    });
  }

  runTask(executable: string, args: readonly string[], settings: PluginSettings, onEvent?: (event: TaskEvent) => void, onStderr?: (text: string) => void): Promise<RunResult> {
    const child = this.start(executable, args, settings);
    const state = createProtocolState();
    const events: TaskEvent[] = [];
    let buffer = "";
    let failure: Error | null = null;
    const stdoutDecoder = new StringDecoder("utf8");
    const stderrDecoder = new StringDecoder("utf8");
    let failCallback: (() => void) | undefined;

    const consumeLine = (line: string): void => {
      if (failure) return;
      if (line.length === 0 || line.endsWith("\r")) {
        failure = new CliClientError("CLI_PROTOCOL_INVALID_JSON", "task stdout contains invalid JSON");
        return;
      }
      let raw: unknown;
      try { raw = JSON.parse(line); }
      catch { failure = new CliClientError("CLI_PROTOCOL_INVALID_JSON", "task stdout contains invalid JSON"); return; }
      const parsed = taskEventSchema.safeParse(raw);
      if (!parsed.success) { failure = new CliClientError("CLI_PROTOCOL_SCHEMA_MISMATCH", "task event does not match protocol"); return; }
      try { transitionProtocolState(state, parsed.data); }
      catch (error) { failure = error instanceof Error ? error : new Error(String(error)); return; }
      events.push(parsed.data);
      try { onEvent?.(parsed.data); }
      catch { failCallback?.(); }
    };

    return new Promise<RunResult>((resolve, reject) => {
      let settled = false;
      failCallback = (): void => {
        if (settled) return;
        const callbackError = new CliClientError("CLI_CALLBACK_FAILED", "CLI client callback failed");
        failure = callbackError;
        settled = true;
        this.requestTermination(child);
        reject(callbackError);
      };
      const emitStderr = (text: string): void => {
        if (settled || text.length === 0) return;
        try { onStderr?.(text); }
        catch { failCallback?.(); }
      };
      child.stdout?.on("data", (chunk: Buffer | string) => {
        buffer += stdoutDecoder.write(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
        while (buffer.includes("\n")) {
          const newline = buffer.indexOf("\n");
          const line = buffer.slice(0, newline);
          buffer = buffer.slice(newline + 1);
          consumeLine(line);
        }
      });
      child.stderr?.on("data", (chunk: Buffer | string) => {
        const text = stderrDecoder.write(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
        emitStderr(text);
      });
      child.on("error", (error: Error) => {
        if (!settled) { settled = true; this.activeChildren.delete(child); reject(new CliClientError("CLI_SPAWN_FAILED", error.message)); }
      });
      child.on("close", (code: number | null) => {
        this.activeChildren.delete(child);
        if (settled) return;
        buffer += stdoutDecoder.end();
        const stderrTail = stderrDecoder.end();
        emitStderr(stderrTail);
        if (settled) return;
        if (buffer.length > 0) {
          failure = new CliClientError("CLI_PROTOCOL_INVALID_JSON", "task stdout contains invalid JSON");
        }
        if (settled) return;
        settled = true;
        if (failure) { reject(failure); return; }
        if (!state.runTerminal) {
          reject(new CliClientError(code === 0 ? "CLI_PROTOCOL_TERMINAL_MISSING" : "CLI_PROCESS_EXITED", code === 0 ? "task stream has no terminal" : `CLI exited with code ${String(code)}`));
          return;
        }
        const terminal = events.at(-1);
        if (!terminal || (terminal.event !== "run_completed" && terminal.event !== "run_failed")) {
          reject(new CliClientError("CLI_PROTOCOL_TERMINAL_MISSING", "task stream has no terminal")); return;
        }
        resolve({ events, terminal });
      });
    });
  }

  dispose(): void {
    for (const child of [...this.activeChildren]) {
      if (this.requestTermination(child)) this.activeChildren.delete(child);
    }
  }
}
