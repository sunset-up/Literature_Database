import { describe, expect, it, vi } from "vitest";
import LiteraturePipelinePlugin, { vaultBasePath } from "../src/main";
import { FileSystemAdapter, Notice } from "obsidian";
import { CliClientError } from "../src/cli-client";
import type { DoctorResponse } from "../src/protocol";

describe("main plugin lifecycle", () => {
  it("reads the real desktop vault root from FileSystemAdapter", () => {
    const Adapter = FileSystemAdapter as unknown as new (path: string) => FileSystemAdapter;
    expect(vaultBasePath({ vault: { adapter: new Adapter("D:/研究 Vault/中文 库") } } as never)).toBe("D:/研究 Vault/中文 库");
  });
  it("registers two commands and the library ribbon", async () => {
    const plugin = new LiteraturePipelinePlugin({} as never, {} as never);
    await plugin.onload();
    expect((plugin as unknown as { commands: Array<{ id: string }> }).commands.map(({ id }) => id)).toEqual([
      "open-literature-picker", "run-literature-doctor",
    ]);
    expect((plugin as unknown as { ribbons: Array<{ icon: string }> }).ribbons).toEqual([expect.objectContaining({ icon: "library" })]);
  });

  it("disposes the client and request files and clears running on unload", () => {
    const plugin = new LiteraturePipelinePlugin({} as never, {} as never);
    const disposeClient = vi.spyOn(plugin.client, "dispose");
    const disposeRequests = vi.spyOn(plugin.requestFiles, "dispose").mockResolvedValue(undefined);
    plugin.running = true;
    plugin.onunload();
    expect(disposeClient).toHaveBeenCalledOnce();
    expect(disposeRequests).toHaveBeenCalledOnce();
    expect(plugin.running).toBe(false);
  });

  it("rejects a concurrent task without resetting the active run", async () => {
    const app = { vault: { adapter: new (FileSystemAdapter as unknown as new (path: string) => FileSystemAdapter)("D:/Vault") } };
    const plugin = new LiteraturePipelinePlugin(app as never, {} as never);
    let release!: (value: unknown) => void;
    vi.spyOn(plugin.client, "runTask").mockReturnValue(new Promise((resolve) => { release = resolve; }) as never);
    const run = (plugin as unknown as { taskWithFallback(args: string[]): Promise<unknown> }).taskWithFallback(["convert"]);
    const sequence = plugin.runState.sequence;
    await expect((plugin as unknown as { taskWithFallback(args: string[]): Promise<unknown> }).taskWithFallback(["convert"])).rejects.toMatchObject({ code: "CLI_TASK_ALREADY_RUNNING" });
    expect(plugin.runState.sequence).toBe(sequence);
    release({});
    await run;
  });

  it("always clears Doctor running state and reports desktop path failures", async () => {
    const plugin = new LiteraturePipelinePlugin({ vault: { adapter: {} } } as never, {} as never);
    await expect(plugin.runDoctor()).resolves.toBeUndefined();
    expect(plugin.running).toBe(false);
    expect((Notice as unknown as { messages: string[] }).messages.at(-1)).toMatch(/desktop filesystem vault/);
  });

  it.each([
    [{ protocol_version: 1, ok: true, checks: [] }, /检查通过/],
    [{ protocol_version: 1, ok: false, checks: [{ name: "zotero", ok: false, code: "ZOTERO_DB_NOT_FOUND", message: "missing", suggestion: "configure" }] }, /检查未通过/],
  ] as Array<[DoctorResponse, RegExp]>)("reports normal Doctor status", async (response, message) => {
    const Adapter = FileSystemAdapter as unknown as new (path: string) => FileSystemAdapter;
    const plugin = new LiteraturePipelinePlugin({ vault: { adapter: new Adapter("D:/Vault") } } as never, {} as never);
    vi.spyOn(plugin.client, "runQuery").mockResolvedValue(response);
    await plugin.runDoctor();
    expect(plugin.running).toBe(false);
    expect((Notice as unknown as { messages: string[] }).messages.at(-1)).toMatch(message);
  });

  it("rolls back settings when persistence fails and safely rejects empty numeric input", async () => {
    const plugin = new LiteraturePipelinePlugin({} as never, {} as never);
    const before = plugin.settings;
    vi.spyOn(plugin, "saveData").mockRejectedValue(new Error("disk full"));
    await expect(plugin.updateSetting("vaultOutputRoot", "new root")).rejects.toThrow("disk full");
    expect(plugin.settings).toBe(before);
    await expect(plugin.updateNumericSetting("logBackupCount", "")).resolves.toBe(false);
    expect(plugin.settings.logBackupCount).toBe(before.logBackupCount);
  });

  it("normalizes partial Marker JSON before committing settings", async () => {
    const plugin = new LiteraturePipelinePlugin({} as never, {} as never);
    vi.spyOn(plugin, "saveData").mockResolvedValue(undefined);
    await plugin.updateSetting("markerOptionsJson", '{"force_ocr":true}');
    expect(plugin.settings.markerOptionsJson).toContain('"force_ocr":true');
    expect(plugin.settings.markerOptionsJson).toContain('"output_format":"markdown"');
  });
});
