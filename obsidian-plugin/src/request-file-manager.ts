import { open, rename, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomUUID } from "node:crypto";

export type BatchRequestItem = { item_key: string; attachment_key?: string };
type WarningLogger = (message: string, error?: unknown) => void;
const zoteroKeyPattern = /^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$/;

export class RequestFileManager {
  private readonly paths = new Set<string>();
  constructor(private readonly directory = tmpdir(), private readonly warn: WarningLogger = () => undefined) {}

  async createBatchRequest(items: readonly BatchRequestItem[]): Promise<string> {
    for (const item of items) {
      if (!zoteroKeyPattern.test(item.item_key) || (item.attachment_key !== undefined && !zoteroKeyPattern.test(item.attachment_key))) {
        throw new Error("Batch requests accept only Zotero item and attachment keys");
      }
    }
    const id = randomUUID();
    const temporaryPath = join(this.directory, `.literature-pipeline-${id}.tmp`);
    const requestPath = join(this.directory, `literature-pipeline-${id}.json`);
    const body = JSON.stringify({
      schema_version: 1,
      items: items.map((item) => item.attachment_key === undefined
        ? { item_key: item.item_key }
        : { item_key: item.item_key, attachment_key: item.attachment_key }),
    });
    const handle = await open(temporaryPath, "wx");
    try {
      await handle.writeFile(body, { encoding: "utf8" });
      await handle.sync();
    } catch (error) {
      await handle.close().catch(() => undefined);
      await rm(temporaryPath, { force: true }).catch(() => undefined);
      throw error;
    }
    try {
      await handle.close();
    } catch (error) {
      await rm(temporaryPath, { force: true }).catch(() => undefined);
      throw error;
    }
    try { await rename(temporaryPath, requestPath); }
    catch (error) { await rm(temporaryPath, { force: true }).catch(() => undefined); throw error; }
    this.paths.add(requestPath);
    return requestPath;
  }

  async remove(path: string): Promise<void> {
    await rm(path, { force: true });
    this.paths.delete(path);
  }

  trackedPaths(): string[] { return [...this.paths]; }

  async dispose(): Promise<void> {
    for (const path of [...this.paths]) {
      try { await this.remove(path); }
      catch (error) { this.warn(`Failed to remove request file: ${path}`, error); }
    }
  }

  reportCleanupFailure(path: string, error: unknown): void {
    this.warn(`Failed to remove request file: ${path}`, error);
  }
}

export async function withBatchRequest<T>(manager: RequestFileManager, items: readonly BatchRequestItem[], invoke: (path: string) => Promise<T>): Promise<T> {
  const path = await manager.createBatchRequest(items);
  try { return await invoke(path); }
  finally {
    try { await manager.remove(path); }
    catch (error) { manager.reportCleanupFailure(path, error); }
  }
}
