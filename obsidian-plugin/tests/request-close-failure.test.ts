import { mkdtemp, open as realOpen, readdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";

vi.mock("node:fs/promises", async (importOriginal) => {
  const actual = await importOriginal<typeof import("node:fs/promises")>();
  return {
    ...actual,
    open: vi.fn(async (...args: Parameters<typeof actual.open>) => {
      const handle = await actual.open(...args);
      const close = handle.close.bind(handle);
      handle.close = vi.fn(async () => {
        await close();
        throw new Error("simulated close failure");
      });
      return handle;
    }),
  };
});

import { RequestFileManager } from "../src/request-file-manager";

describe("RequestFileManager close failure", () => {
  it("removes the random temporary file when close throws", async () => {
    const root = await mkdtemp(join(tmpdir(), "request-close-failure-"));
    const manager = new RequestFileManager(root);

    await expect(manager.createBatchRequest([{ item_key: "ABCD2345" }])).rejects.toThrow("simulated close failure");

    expect(await readdir(root)).toEqual([]);
    expect(manager.trackedPaths()).toEqual([]);
  });
});
