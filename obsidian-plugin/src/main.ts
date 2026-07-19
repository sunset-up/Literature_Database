import { FileSystemAdapter, Notice, Plugin, PluginSettingTab, Setting } from "obsidian";
import type { App } from "obsidian";
import { CliClient, CliClientError } from "./cli-client";
import { ItemPickerController, ItemPickerModal } from "./item-picker";
import { doctorResponseSchema, inspectItemResponseSchema, listItemsResponseSchema, type DoctorResponse } from "./protocol";
import { RequestFileManager } from "./request-file-manager";
import { type ProgressView, reduceRunState, initialRunState, type RunState } from "./progress-view";
import { buildLaunchCandidates, DEFAULT_SETTINGS, loadSettings, type LiteraturePipelineSettings } from "./settings";

type DoctorFlowDeps = {
  runQuery(args: string[]): Promise<DoctorResponse>;
  confirm(message: string): Promise<boolean>;
  vaultPath: string;
};
export type DoctorFlowResult = { status: "idle"; response?: DoctorResponse; error: Error | null };

export async function runDoctorFlow(deps: DoctorFlowDeps): Promise<DoctorFlowResult> {
  try {
    const doctorArgs = ["doctor", "--vault", deps.vaultPath];
    const initial = await deps.runQuery(doctorArgs);
    const needsDownload = initial.checks.some((check) => check.name === "marker-models" && check.code === "MARKER_MODEL_DOWNLOAD_REQUIRED");
    if (!needsDownload) return { status: "idle", response: initial, error: null };
    const confirmed = await deps.confirm("下载 Marker 模型需要网络、磁盘空间和较长时间。是否继续？");
    if (!confirmed) return { status: "idle", response: initial, error: null };
    await deps.runQuery([...doctorArgs, "--full", "--allow-model-download"]);
    const response = await deps.runQuery(doctorArgs);
    return { status: "idle", response, error: null };
  } catch (error) {
    return { status: "idle", error: error instanceof Error ? error : new Error(String(error)) };
  }
}

export function vaultBasePath(app: App): string {
  const adapter = app.vault.adapter;
  if (!(adapter instanceof FileSystemAdapter)) throw new Error("Literature Pipeline requires a desktop filesystem vault");
  return adapter.getBasePath();
}

export class LiteraturePipelineSettingTab extends PluginSettingTab {
  constructor(private readonly owner: LiteraturePipelinePlugin) { super(owner.app, owner); }
  display(): void {
    this.containerEl.empty();
    const textFields: Array<[keyof LiteraturePipelineSettings, string]> = [
      ["zoteroDatabase", "Zotero database"], ["zoteroDataDirectory", "Zotero data directory"],
      ["pythonExecutable", "Python executable"], ["cliExecutable", "CLI executable"],
      ["condaExecutable", "Conda executable"], ["condaEnvironment", "Conda environment"],
      ["vaultOutputRoot", "Vault output root"], ["markerOptionsJson", "Marker options JSON"],
      ["logLevel", "Log level"],
    ];
    for (const [field, name] of textFields) {
      new Setting(this.containerEl).setName(name).addText((text) => text
        .setValue(String(this.owner.settings[field]))
        .onChange((value) => { void this.owner.updateSettingSafely(field, value); }));
    }
    new Setting(this.containerEl).setName("Allow external images").addToggle((toggle) => toggle
      .setValue(this.owner.settings.allowExternalImages)
      .onChange((value) => { void this.owner.updateSettingSafely("allowExternalImages", value); }));
    const numeric: Array<["logMaxBytes" | "logBackupCount" | "logRetentionDays", string]> = [
      ["logMaxBytes", "Log max bytes"], ["logBackupCount", "Log backup count"], ["logRetentionDays", "Log retention days"],
    ];
    for (const [field, name] of numeric) {
      new Setting(this.containerEl).setName(name).addText((text) => text
        .setValue(String(this.owner.settings[field]))
        .onChange((value) => { void this.owner.updateNumericSetting(field, value); }));
    }
  }
}

export default class LiteraturePipelinePlugin extends Plugin {
  settings: LiteraturePipelineSettings = DEFAULT_SETTINGS;
  readonly client = new CliClient();
  readonly requestFiles = new RequestFileManager();
  running = false;
  runState: RunState = initialRunState;
  private progressView: ProgressView | null = null;

  async onload(): Promise<void> {
    this.settings = loadSettings(await this.loadData());
    this.addSettingTab(new LiteraturePipelineSettingTab(this));
    this.addCommand({ id: "open-literature-picker", name: "选择 Zotero 文献", callback: () => this.openPicker() });
    this.addCommand({ id: "run-literature-doctor", name: "检查文献流水线环境", callback: () => { void this.runDoctor(); } });
    this.addRibbonIcon("library", "文献转换", () => this.openPicker());
  }

  async updateSetting<K extends keyof LiteraturePipelineSettings>(field: K, value: LiteraturePipelineSettings[K]): Promise<void> {
    const candidate = loadSettings({ ...this.settings, [field]: value });
    await this.saveData(candidate);
    this.settings = candidate;
  }

  async updateSettingSafely<K extends keyof LiteraturePipelineSettings>(field: K, value: LiteraturePipelineSettings[K]): Promise<boolean> {
    try { await this.updateSetting(field, value); return true; }
    catch (error) { new Notice(error instanceof Error ? error.message : String(error)); return false; }
  }

  async updateNumericSetting(field: "logMaxBytes" | "logBackupCount" | "logRetentionDays", raw: string): Promise<boolean> {
    if (raw.trim() === "") { new Notice("Numeric settings cannot be empty"); return false; }
    const value = Number(raw);
    if (!Number.isFinite(value)) { new Notice("Numeric settings must be finite numbers"); return false; }
    return await this.updateSettingSafely(field, value);
  }

  openPicker(): void {
    const controller = new ItemPickerController({
      runQuery: async (args) => args[0] === "inspect-item"
        ? await this.queryWithFallback(args, inspectItemResponseSchema)
        : await this.queryWithFallback(args, listItemsResponseSchema),
      runTask: async (args) => await this.taskWithFallback(args),
      requestFiles: this.requestFiles,
      vaultPath: vaultBasePath(this.app),
    });
    new ItemPickerModal(this.app, controller, (view) => {
      this.progressView = view;
      if (view) { view.state = this.runState; view.render(); }
    }).open();
  }

  private async queryWithFallback<T>(args: string[], schema: Parameters<CliClient["runQuery"]>[3]): Promise<T> {
    let lastError: unknown;
    for (const candidate of buildLaunchCandidates(this.settings, args)) {
      try { return await this.client.runQuery(candidate.executable, candidate.args, this.settings, schema) as T; }
      catch (error) {
        lastError = error;
        if (!(error instanceof CliClientError) || error.code !== "CLI_SPAWN_FAILED") throw error;
      }
    }
    throw lastError instanceof Error ? lastError : new Error("No CLI launch candidate is configured");
  }

  private async taskWithFallback(args: string[]): Promise<unknown> {
    if (this.running) throw new CliClientError("CLI_TASK_ALREADY_RUNNING", "A literature pipeline task is already running");
    this.runState = reduceRunState(this.runState, { type: "reset" });
    this.running = true;
    this.progressView?.dispatch({ type: "reset" });
    let lastError: unknown;
    try {
      for (const candidate of buildLaunchCandidates(this.settings, args)) {
        try {
          return await this.client.runTask(candidate.executable, candidate.args, this.settings, (event) => {
            this.runState = reduceRunState(this.runState, { type: "protocol_event", event });
            this.progressView?.dispatch({ type: "protocol_event", event });
          });
        } catch (error) {
          lastError = error;
          if (!(error instanceof CliClientError) || error.code !== "CLI_SPAWN_FAILED") throw error;
        }
      }
      throw lastError instanceof Error ? lastError : new Error("No CLI launch candidate is configured");
    } catch (error) {
      const code = error instanceof CliClientError ? error.code : "";
      const action = code === "CLI_PROCESS_EXITED" ? { type: "process_closed" as const, exitCode: 1 }
        : code === "CLI_PROTOCOL_TERMINAL_MISSING" ? { type: "terminal_missing" as const }
          : code === "CLI_PROTOCOL_INVALID_JSON" ? { type: "invalid_json" as const }
            : code.includes("TERMINAL") ? { type: "duplicate_terminal" as const }
              : { type: "run_failed" as const };
      this.runState = reduceRunState(this.runState, action);
      this.progressView?.dispatch(action);
      throw error;
    } finally {
      this.running = false;
    }
  }

  private async queryDoctor(args: string[]): Promise<DoctorResponse> {
    return await this.queryWithFallback(args, doctorResponseSchema);
  }

  async runDoctor(): Promise<void> {
    if (this.running) { new Notice("文献流水线任务正在运行"); return; }
    this.running = true;
    try {
      const result = await runDoctorFlow({
        runQuery: (args) => this.queryDoctor(args),
        confirm: async (message) => window.confirm(message),
        vaultPath: vaultBasePath(this.app),
      });
      if (result.error) new Notice(result.error.message);
      else if (result.response?.ok) new Notice("文献流水线环境检查通过");
      else new Notice("文献流水线环境检查未通过，请查看检查详情");
    } catch (error) {
      new Notice(error instanceof Error ? error.message : String(error));
    } finally {
      this.running = false;
    }
  }

  onunload(): void {
    this.client.dispose();
    void this.requestFiles.dispose();
    this.running = false;
    this.runState = { ...this.runState, running: false };
    this.progressView = null;
  }
}
