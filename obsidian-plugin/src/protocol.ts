import { z } from "zod";

const strictObject = <T extends z.ZodRawShape>(shape: T) => z.object(shape).strict();
const zoteroKeySchema = z.string().regex(/^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$/);
const wireTimestampPattern = /^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\dZ$/;
export const wireTimestampSchema = z.string().regex(wireTimestampPattern).refine((value) => {
  if (value.startsWith("0000-")) return false;
  const parsed = new Date(value);
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().replace(".000Z", "Z") === value;
}, "invalid UTC calendar timestamp");

const errorCodes = [
  "ZOTERO_DB_NOT_FOUND", "ZOTERO_DB_UNREADABLE", "UNSUPPORTED_ZOTERO_SCHEMA", "ITEM_NOT_FOUND",
  "MISSING_PDF_ATTACHMENT", "PDF_ATTACHMENT_NOT_ACCESSIBLE", "UNSUPPORTED_ATTACHMENT_TYPE", "INVALID_PDF",
  "MARKER_NOT_AVAILABLE", "MARKER_MODEL_LOAD_FAILED", "MARKER_CONVERSION_FAILED", "MARKER_OUTPUT_INVALID",
  "AMBIGUOUS_ASSET_REFERENCE", "VAULT_NOT_ACCESSIBLE", "OUTPUT_ROOT_NOT_WRITABLE", "PATH_OUTSIDE_VAULT",
  "INSUFFICIENT_DISK_SPACE", "TRANSACTION_PROMOTION_FAILED", "TRANSACTION_ROLLBACK_FAILED",
  "TRANSACTION_RECOVERY_REQUIRED", "WRITE_TASK_ALREADY_RUNNING", "LOCK_ACQUISITION_FAILED", "INVALID_REQUEST",
  "GENERATED_OUTPUT_NOT_FOUND", "STALE_WRITE_LOCK_FOUND", "LOCK_METADATA_INVALID", "LOCK_CHANGED_DURING_CLEANUP",
  "LOCK_CLEAR_FAILED", "LOCK_OWNERSHIP_MISMATCH", "INVALID_ATTACHMENT_KEY", "INVALID_STORED_ATTACHMENT_PATH",
  "ATTACHMENT_PATH_ESCAPE", "PDF_SIGNATURE_INVALID", "FRONTMATTER_PARSE_FAILED", "METADATA_REFRESH_BODY_CHANGED",
  "TRANSACTION_JOURNAL_INVALID", "TRANSACTION_STATE_MISMATCH", "TRANSACTION_JOURNAL_WRITE_FAILED",
  "MARKER_MODEL_DOWNLOAD_REQUIRED", "MARKER_MODEL_DOWNLOAD_FAILED", "PROCESS_IDENTITY_UNAVAILABLE", "INVALID_CURSOR",
  "ARTICLE_HASH_MISMATCH", "BODY_HASH_MISMATCH", "ATTACHMENT_IDENTITY_CHANGED", "SOURCE_UNAVAILABLE_FOR_REPAIR",
  "COMPLETED_OUTPUT_INVALID", "CONVERTER_FINGERPRINT_INVALID", "MODEL_IDENTITY_UNAVAILABLE", "INTERNAL_ERROR",
] as const;
const warningCodes = [
  "NOTES_INITIALIZATION_FAILED", "BACKUP_CLEANUP_PENDING", "LOG_WRITE_WARNING", "EXTERNAL_ASSET_REFERENCE",
  "ORPHAN_ASSET_FOUND", "RECOVERED_PREVIOUS_OUTPUT", "PDF_METADATA_MISMATCH", "LOCK_ALREADY_MISSING",
] as const;

const errorProblemSchema = strictObject({
  code: z.enum(errorCodes), message: z.string(), suggestion: z.string(), retryable: z.boolean(),
});
const warningProblemSchema = strictObject({
  code: z.enum(warningCodes), message: z.string(), suggestion: z.string(), retryable: z.boolean(),
});
const itemIdentitySchema = strictObject({ item_key: zoteroKeySchema });
const eventBase = {
  protocol_version: z.literal(1), run_id: z.string(), sequence: z.number().int().positive(), timestamp: wireTimestampSchema,
};

const runStartedSchema = strictObject({ ...eventBase, event: z.literal("run_started") });
const itemStartedSchema = strictObject({ ...eventBase, event: z.literal("item_started"), item: itemIdentitySchema });
const itemSucceededSchema = strictObject({ ...eventBase, event: z.literal("item_succeeded"), item: itemIdentitySchema, warnings: z.array(warningProblemSchema) });
const itemSkippedSchema = strictObject({ ...eventBase, event: z.literal("item_skipped"), item: itemIdentitySchema, reason: z.string(), warnings: z.array(warningProblemSchema) });
const itemFailedSchema = strictObject({ ...eventBase, event: z.literal("item_failed"), item: itemIdentitySchema, error: errorProblemSchema });
const itemRunSummarySchema = strictObject({
  total: z.number().int().nonnegative(), succeeded: z.number().int().nonnegative(),
  succeeded_with_warnings: z.number().int().nonnegative(), skipped: z.number().int().nonnegative(),
  skipped_with_warnings: z.number().int().nonnegative(), failed: z.number().int().nonnegative(),
}).refine((value) => value.total === value.succeeded + value.succeeded_with_warnings + value.skipped + value.skipped_with_warnings + value.failed, "item counts must sum to total");
const cleanTempSummarySchema = strictObject({
  deleted_count: z.number().int().nonnegative(), skipped_active_count: z.number().int().nonnegative(),
  skipped_uncertain_count: z.number().int().nonnegative(), failed_count: z.number().int().nonnegative(),
});
const cleanTempDetailsSchema = strictObject({
  deleted: z.array(z.string()), skipped_active: z.array(z.string()), skipped_uncertain: z.array(z.string()), errors: z.array(errorProblemSchema),
});
const itemRunCompletedSchema = strictObject({ ...eventBase, event: z.literal("run_completed"), result_kind: z.literal("item_summary"), summary: itemRunSummarySchema });
const cleanTempRunCompletedSchema = strictObject({ ...eventBase, event: z.literal("run_completed"), result_kind: z.literal("clean_temp_summary"), summary: cleanTempSummarySchema, details: cleanTempDetailsSchema });
const runCompletedSchema = z.discriminatedUnion("result_kind", [itemRunCompletedSchema, cleanTempRunCompletedSchema]);
const runFailedSchema = strictObject({ ...eventBase, event: z.literal("run_failed"), error: errorProblemSchema });

export const taskEventSchema = z.union([
  runStartedSchema, itemStartedSchema, itemSucceededSchema, itemSkippedSchema, itemFailedSchema, runCompletedSchema, runFailedSchema,
]);
export type TaskEvent = z.infer<typeof taskEventSchema>;

const listItemSchema = strictObject({
  item_key: zoteroKeySchema, title: z.string().nullable(), creators: z.array(z.string()), year: z.string().nullable(),
  date_modified: wireTimestampSchema, has_convertible_pdf: z.boolean(),
});
export const listItemsResponseSchema = strictObject({ protocol_version: z.literal(1), items: z.array(listItemSchema), next_cursor: z.string().nullable() });
const pdfCandidateSchema = strictObject({
  attachment_item_key: zoteroKeySchema, title: z.string().nullable(), filename: z.string().nullable(),
  attachment_kind: z.enum(["stored", "linked"]), selected_by_default: z.boolean(), selection_reason: z.string().nullable(),
}).refine((value) => value.attachment_kind !== "linked" || !value.selected_by_default, "linked attachment cannot be selected");
export const inspectItemResponseSchema = strictObject({ protocol_version: z.literal(1), item_key: zoteroKeySchema, pdf_candidates: z.array(pdfCandidateSchema) });
const doctorCheckSchema = strictObject({ name: z.string(), ok: z.boolean(), code: z.enum(errorCodes).nullable(), message: z.string(), suggestion: z.string().nullable() });
export const doctorResponseSchema = strictObject({ protocol_version: z.literal(1), ok: z.boolean(), checks: z.array(doctorCheckSchema) })
  .refine((value) => value.ok === value.checks.every((check) => check.ok), "doctor ok must match checks");
export const queryErrorResponseSchema = strictObject({ protocol_version: z.literal(1), error: errorProblemSchema });

export type ListItemsResponse = z.infer<typeof listItemsResponseSchema>;
export type InspectItemResponse = z.infer<typeof inspectItemResponseSchema>;
export type DoctorResponse = z.infer<typeof doctorResponseSchema>;
export type QueryErrorResponse = z.infer<typeof queryErrorResponseSchema>;

export type ProtocolState = {
  runId: string | null;
  expectedSequence: number;
  runStarted: boolean;
  runTerminal: boolean;
  activeItems: Set<string>;
  terminalItems: Set<string>;
};

export class ProtocolError extends Error {
  constructor(public readonly code: string, message: string) { super(message); this.name = "ProtocolError"; }
}

export function createProtocolState(): ProtocolState {
  return { runId: null, expectedSequence: 1, runStarted: false, runTerminal: false, activeItems: new Set(), terminalItems: new Set() };
}

function reject(code: string, message: string): never { throw new ProtocolError(code, message); }

export function transitionProtocolState(state: ProtocolState, event: TaskEvent): void {
  if (state.runTerminal) reject("CLI_PROTOCOL_EVENT_AFTER_TERMINAL", "event received after run terminal");
  if (!state.runStarted && event.event !== "run_started") reject("CLI_PROTOCOL_FIRST_EVENT_INVALID", "first event must be run_started");
  if (state.runStarted && event.event === "run_started") reject("CLI_PROTOCOL_RUN_STARTED_DUPLICATE", "run_started may occur only once");
  if (event.sequence !== state.expectedSequence) reject("CLI_PROTOCOL_SEQUENCE_INVALID", `expected sequence ${state.expectedSequence}`);
  if (state.runId !== null && event.run_id !== state.runId) reject("CLI_PROTOCOL_RUN_ID_CHANGED", "run_id changed within stream");

  if (event.event === "run_started") {
    state.runStarted = true;
    state.runId = event.run_id;
  } else if (event.event === "item_started") {
    const key = event.item.item_key;
    if (state.activeItems.has(key) || state.terminalItems.has(key)) reject("CLI_PROTOCOL_ITEM_STARTED_INVALID", "item started more than once");
    state.activeItems.add(key);
  } else if (event.event === "item_succeeded" || event.event === "item_skipped" || event.event === "item_failed") {
    const key = event.item.item_key;
    if (!state.activeItems.has(key)) reject("CLI_PROTOCOL_ITEM_TERMINAL_WITHOUT_START", "item terminal requires active item");
    state.activeItems.delete(key);
    state.terminalItems.add(key);
  } else if (event.event === "run_completed" || event.event === "run_failed") {
    if (event.event === "run_completed" && state.activeItems.size > 0) reject("CLI_PROTOCOL_ACTIVE_ITEMS", "completed run contains active items");
    state.runTerminal = true;
  }
  state.expectedSequence += 1;
}
