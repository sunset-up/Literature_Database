import { describe, expect, it, vi } from "vitest";
import { runDoctorFlow } from "../src/main";
import type { DoctorResponse } from "../src/protocol";

const required: DoctorResponse = { protocol_version: 1, ok: false, checks: [{ name: "marker-models", ok: false, code: "MARKER_MODEL_DOWNLOAD_REQUIRED", message: "missing", suggestion: "download" }] };
const healthy: DoctorResponse = { protocol_version: 1, ok: true, checks: [{ name: "marker-models", ok: true, code: null, message: "present", suggestion: null }] };

describe("doctor model download flow", () => {
  it("does not spawn a download when confirmation is cancelled", async () => {
    const runQuery = vi.fn().mockResolvedValue(required);
    const confirm = vi.fn().mockResolvedValue(false);
    const result = await runDoctorFlow({ runQuery, confirm, vaultPath: "D:/研究 Vault/中文 库" });
    expect(runQuery).toHaveBeenCalledTimes(1);
    expect(runQuery).toHaveBeenCalledWith(["doctor", "--vault", "D:/研究 Vault/中文 库"]);
    expect(result.status).toBe("idle");
    expect(result.error).toBeNull();
  });

  it("downloads only after explicit confirmation and then runs a normal recheck", async () => {
    const runQuery = vi.fn().mockResolvedValueOnce(required).mockResolvedValueOnce(healthy).mockResolvedValueOnce(healthy);
    const result = await runDoctorFlow({ runQuery, confirm: async () => true, vaultPath: "D:/研究 Vault/中文 库" });
    expect(runQuery.mock.calls).toEqual([
      [["doctor", "--vault", "D:/研究 Vault/中文 库"]],
      [["doctor", "--vault", "D:/研究 Vault/中文 库", "--full", "--allow-model-download"]],
      [["doctor", "--vault", "D:/研究 Vault/中文 库"]],
    ]);
    expect(result).toEqual({ status: "idle", response: healthy, error: null });
  });

  it("reports a failed confirmed download and never retries with the allow flag", async () => {
    const failure = new Error("network failed");
    const runQuery = vi.fn().mockResolvedValueOnce(required).mockRejectedValueOnce(failure);
    const result = await runDoctorFlow({ runQuery, confirm: async () => true, vaultPath: "D:/研究 Vault/中文 库" });
    expect(runQuery.mock.calls.filter(([args]) => (args as string[]).includes("--allow-model-download"))).toHaveLength(1);
    expect(result.status).toBe("idle");
    expect(result.error).toBe(failure);
  });

  it("never adds the allow flag when models are already available", async () => {
    const runQuery = vi.fn().mockResolvedValue(healthy);
    await runDoctorFlow({ runQuery, confirm: async () => { throw new Error("must not ask"); }, vaultPath: "D:/研究 Vault/中文 库" });
    expect(runQuery).toHaveBeenCalledWith(["doctor", "--vault", "D:/研究 Vault/中文 库"]);
    expect(runQuery).not.toHaveBeenCalledWith(expect.arrayContaining(["--allow-model-download"]));
  });
});
