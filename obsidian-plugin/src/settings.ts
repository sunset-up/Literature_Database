import { z } from "zod";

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

export function stableMarkerOptions(value: string): string {
  let document: unknown;
  try { document = JSON.parse(value); }
  catch { throw new Error("Marker options must be valid JSON"); }
  const parsed = markerOptionsSchema.safeParse(document);
  if (!parsed.success) throw new Error("Marker options contain unsupported values");
  return JSON.stringify(stableValue(parsed.data));
}

export const settingsSchema = z.object({
  pythonExecutable: z.string(),
  cliExecutable: z.string(),
  condaExecutable: z.string().default("conda"),
  condaEnvironment: z.string().default("literature_database"),
  zoteroDatabase: z.string().min(1),
  zoteroDataDirectory: z.string().min(1),
  vaultOutputRoot: z.string().min(1),
  markerOptionsJson: z.string().transform(stableMarkerOptions),
  allowExternalImages: z.boolean(),
  logLevel: z.enum(["DEBUG", "INFO", "WARNING", "ERROR"]),
  logMaxBytes: z.number().int().positive(),
  logBackupCount: z.number().int().nonnegative(),
  logRetentionDays: z.number().int().nonnegative(),
}).strict();

export type LiteraturePipelineSettings = z.infer<typeof settingsSchema>;

export const DEFAULT_SETTINGS: LiteraturePipelineSettings = {
  pythonExecutable: "",
  cliExecutable: "literature-pipeline",
  condaExecutable: "conda",
  condaEnvironment: "literature_database",
  zoteroDatabase: "zotero.sqlite",
  zoteroDataDirectory: "Zotero",
  vaultOutputRoot: "文献库",
  markerOptionsJson: stableMarkerOptions('{"output_format":"markdown"}'),
  allowExternalImages: false,
  logLevel: "INFO",
  logMaxBytes: 5_242_880,
  logBackupCount: 3,
  logRetentionDays: 14,
};

export function loadSettings(value: unknown): LiteraturePipelineSettings {
  const stored = value !== null && typeof value === "object" ? value : {};
  return settingsSchema.parse({ ...DEFAULT_SETTINGS, ...stored });
}

export type LaunchCandidate = { executable: string; args: string[]; shell: false };

export function buildLaunchCandidates(settings: LiteraturePipelineSettings, commandArgs: readonly string[]): LaunchCandidate[] {
  const candidates: LaunchCandidate[] = [];
  if (settings.cliExecutable.trim()) candidates.push({ executable: settings.cliExecutable, args: [...commandArgs], shell: false });
  if (settings.pythonExecutable.trim()) candidates.push({ executable: settings.pythonExecutable, args: ["-m", "literature_pipeline", ...commandArgs], shell: false });
  if (settings.condaExecutable.trim()) {
    candidates.push({
      executable: settings.condaExecutable,
      args: ["run", "-n", settings.condaEnvironment, "python", "-m", "literature_pipeline", ...commandArgs],
      shell: false,
    });
  }
  return candidates;
}
