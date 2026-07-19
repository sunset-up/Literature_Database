import { mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { RequestFileManager, withBatchRequest } from "../src/request-file-manager";

describe("RequestFileManager", () => {
  it("atomically creates UTF-8 request files in a Chinese spaced temp path", async () => {
    const root = await mkdtemp(join(tmpdir(), "文献 请求 "));
    const manager = new RequestFileManager(root);
    const path = await manager.createBatchRequest([{ item_key: "ABCD2345" }, { item_key: "EFGH6789", attachment_key: "IJKL2345" }]);
    expect(path.startsWith(root)).toBe(true);
    expect(JSON.parse(await readFile(path, "utf8"))).toEqual({ schema_version: 1, items: [{ item_key: "ABCD2345" }, { item_key: "EFGH6789", attachment_key: "IJKL2345" }] });
    expect(manager.trackedPaths()).toEqual([path]);
    await manager.dispose();
  });

  it("rejects values that could serialize local absolute paths", async () => {
    const root = await mkdtemp(join(tmpdir(), "requests-"));
    const manager = new RequestFileManager(root);
    await expect(manager.createBatchRequest([{ item_key: "C:/Users/me/Zotero" }])).rejects.toThrow();
    await expect(manager.createBatchRequest([{ item_key: "ABCD2345", attachment_key: "C:/Vault/paper.pdf" }])).rejects.toThrow();
    expect(manager.trackedPaths()).toEqual([]);
  });

  it("creates before invoking and cleans after success, spawn failure, and task failure", async () => {
    const root = await mkdtemp(join(tmpdir(), "requests-")); const manager = new RequestFileManager(root);
    const invoke = vi.fn(async (path: string) => { expect(await readFile(path, "utf8")).toContain("ABCD2345"); return 42; });
    await expect(withBatchRequest(manager, [{ item_key: "ABCD2345" }], invoke)).resolves.toBe(42); expect(manager.trackedPaths()).toEqual([]);
    for (const message of ["spawn", "mid-task"]) await expect(withBatchRequest(manager, [{ item_key: "ABCD2345" }], async () => { throw new Error(message); })).rejects.toThrow(message);
    expect(manager.trackedPaths()).toEqual([]);
  });

  it("dispose cleans session files and cleanup failure never replaces task result", async () => {
    const root = await mkdtemp(join(tmpdir(), "requests-")); const warning = vi.fn(); const manager = new RequestFileManager(root, warning); const path = await manager.createBatchRequest([{ item_key: "ABCD2345" }]);
    const remove = vi.spyOn(manager, "remove").mockRejectedValue(new Error("denied"));
    await expect(withBatchRequest(manager, [{ item_key: "EFGH6789" }], async () => "terminal")).resolves.toBe("terminal"); expect(warning).toHaveBeenCalled();
    remove.mockRestore(); await manager.dispose(); expect(manager.trackedPaths()).not.toContain(path);
  });
});
