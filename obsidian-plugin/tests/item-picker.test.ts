import { describe, expect, it, vi } from "vitest";
import { ItemListState, ItemPickerController, ItemPickerModal, safeAsync } from "../src/item-picker";
import { allSettings, type MockElement } from "./obsidian-mock";
import type { InspectItemResponse, ListItemsResponse } from "../src/protocol";

const page: ListItemsResponse = { protocol_version: 1, items: [], next_cursor: "next-token" };
const inspection: InspectItemResponse = {
  protocol_version: 1,
  item_key: "ABCDEFGH",
  pdf_candidates: [
    { attachment_item_key: "BCDEFGH2", title: "Stored PDF", filename: "stored.pdf", attachment_kind: "stored", selected_by_default: true, selection_reason: "newest stored PDF" },
    { attachment_item_key: "CDEFGH23", title: "Linked PDF", filename: "linked.pdf", attachment_kind: "linked", selected_by_default: false, selection_reason: null },
  ],
};

describe("ItemPickerController", () => {
  it("loads 50 items initially and composes search, collection, convertible and cursor filters", async () => {
    const runQuery = vi.fn().mockResolvedValue(page);
    const picker = new ItemPickerController({ runQuery, runTask: vi.fn(), requestFiles: {} as never, vaultPath: "D:/Vault" });
    await picker.load();
    await picker.load({ search: "量子 文献", collection: "COLLKEY2", convertibleOnly: true, cursor: "next-token" });
    expect(runQuery.mock.calls).toEqual([
      [["list-items", "--limit", "50"]],
      [["list-items", "--limit", "50", "--query", "量子 文献", "--collection-key", "COLLKEY2", "--has-convertible-pdf", "--cursor", "next-token"]],
    ]);
  });

  it("inspects all attachments, selects the default stored PDF, and disables linked conversion", async () => {
    const runQuery = vi.fn().mockResolvedValue(inspection);
    const picker = new ItemPickerController({ runQuery, runTask: vi.fn(), requestFiles: {} as never, vaultPath: "D:/Vault" });
    const result = await picker.inspect("ABCDEFGH");
    expect(runQuery).toHaveBeenCalledWith(["inspect-item", "--item-key", "ABCDEFGH"]);
    expect(result.pdfCandidates).toEqual([
      expect.objectContaining({ title: "Stored PDF", attachmentKind: "stored", selectedByDefault: true, selectionReason: "newest stored PDF", convertible: true }),
      expect.objectContaining({ title: "Linked PDF", attachmentKind: "linked", convertible: false }),
    ]);
    expect(result.selectedAttachmentKey).toBe("BCDEFGH2");
  });

  it("returns no default for a linked-only item", async () => {
    const runQuery = vi.fn().mockResolvedValue({ ...inspection, pdf_candidates: [inspection.pdf_candidates[1]] });
    const picker = new ItemPickerController({ runQuery, runTask: vi.fn(), requestFiles: {} as never, vaultPath: "D:/Vault" });
    expect((await picker.inspect("ABCDEFGH")).selectedAttachmentKey).toBeNull();
  });

  it("submits a single conversion using only item and attachment keys", async () => {
    const runTask = vi.fn().mockResolvedValue(undefined);
    const picker = new ItemPickerController({ runQuery: vi.fn(), runTask, requestFiles: {} as never, vaultPath: "D:/研究 Vault/中文 库" });
    await picker.convertOne("ABCDEFGH", "BCDEFGH2");
    expect(runTask).toHaveBeenCalledWith(["convert", "--item-key", "ABCDEFGH", "--vault", "D:/研究 Vault/中文 库", "--attachment-key", "BCDEFGH2"]);
  });

  it("uses a request file for batches and removes it even when the task fails", async () => {
    const failure = new Error("conversion failed");
    const requestFiles = { createBatchRequest: vi.fn().mockResolvedValue("C:/临时 文件/request.json"), remove: vi.fn().mockResolvedValue(undefined), reportCleanupFailure: vi.fn() };
    const runTask = vi.fn().mockRejectedValue(failure);
    const picker = new ItemPickerController({ runQuery: vi.fn(), runTask, requestFiles, vaultPath: "D:/研究 Vault/中文 库" });
    await expect(picker.convertBatch([{ item_key: "ABCDEFGH", attachment_key: "BCDEFGH2" }])).rejects.toBe(failure);
    expect(requestFiles.createBatchRequest).toHaveBeenCalledWith([{ item_key: "ABCDEFGH", attachment_key: "BCDEFGH2" }]);
    expect(runTask).toHaveBeenCalledWith(["convert-batch", "--request-file", "C:/临时 文件/request.json", "--vault", "D:/研究 Vault/中文 库"]);
    expect(requestFiles.remove).toHaveBeenCalledWith("C:/临时 文件/request.json");
  });

  it("maintains a stored-only multi-selection and submits it as one batch", async () => {
    const second: InspectItemResponse = {
      ...inspection,
      item_key: "DEFGH234",
      pdf_candidates: [{ attachment_item_key: "EFGH2345", title: "Second", filename: "second.pdf", attachment_kind: "stored", selected_by_default: true, selection_reason: "only stored PDF" }],
    };
    const linkedOnly: InspectItemResponse = { ...inspection, item_key: "FGH23456", pdf_candidates: [inspection.pdf_candidates[1]!] };
    const runQuery = vi.fn().mockResolvedValueOnce(inspection).mockResolvedValueOnce(second).mockResolvedValueOnce(linkedOnly);
    const runTask = vi.fn().mockResolvedValue(undefined);
    const requestFiles = { createBatchRequest: vi.fn().mockResolvedValue("request.json"), remove: vi.fn(), reportCleanupFailure: vi.fn() };
    const picker = new ItemPickerController({ runQuery, runTask, requestFiles, vaultPath: "D:/Vault 根" });
    expect(await picker.selectItem("ABCDEFGH")).toBe(true);
    expect(await picker.selectItem("DEFGH234")).toBe(true);
    expect(await picker.selectItem("FGH23456")).toBe(false);
    expect(picker.selectedItems()).toEqual([
      { item_key: "ABCDEFGH", attachment_key: "BCDEFGH2" },
      { item_key: "DEFGH234", attachment_key: "EFGH2345" },
    ]);
    await picker.convertSelected();
    expect(requestFiles.createBatchRequest).toHaveBeenCalledWith(picker.selectedItems());
  });

  it("lets one item switch between stored attachments, deselect, and never select linked", async () => {
    const multi: InspectItemResponse = {
      ...inspection,
      pdf_candidates: [
        inspection.pdf_candidates[0]!,
        { attachment_item_key: "DEFGH234", title: "Alternate", filename: "alt.pdf", attachment_kind: "stored", selected_by_default: false, selection_reason: null },
        inspection.pdf_candidates[1]!,
      ],
    };
    const picker = new ItemPickerController({ runQuery: vi.fn().mockResolvedValue(multi), runTask: vi.fn(), requestFiles: {} as never, vaultPath: "D:/Vault" });
    await picker.inspect("ABCDEFGH");
    expect(picker.toggleAttachment("ABCDEFGH", "BCDEFGH2")).toBe(true);
    expect(picker.toggleAttachment("ABCDEFGH", "DEFGH234")).toBe(true);
    expect(picker.selectedItems()).toEqual([{ item_key: "ABCDEFGH", attachment_key: "DEFGH234" }]);
    expect(picker.toggleAttachment("ABCDEFGH", "CDEFGH23")).toBe(false);
    expect(picker.selectedItems()).toEqual([{ item_key: "ABCDEFGH", attachment_key: "DEFGH234" }]);
    expect(await picker.selectItem("ABCDEFGH")).toBe(false);
    expect(picker.selectedItems()).toEqual([]);
    expect(picker.toggleAttachment("ABCDEFGH", "DEFGH234")).toBe(true);
    expect(picker.toggleAttachment("ABCDEFGH", "DEFGH234")).toBe(false);
    expect(picker.selectedItems()).toEqual([]);
  });

  it("keeps one list, replaces on reload, appends on next, and ignores a stale late response", async () => {
    let resolveOld!: (value: ListItemsResponse) => void;
    const old = new Promise<ListItemsResponse>((resolve) => { resolveOld = resolve; });
    const newest: ListItemsResponse = { protocol_version: 1, items: [{ item_key: "ABCDEFGH", title: "new", creators: [], year: null, date_modified: "2026-07-17T00:00:00Z", has_convertible_pdf: true }], next_cursor: "new-cursor" };
    const appended: ListItemsResponse = { protocol_version: 1, items: [{ item_key: "BCDEFGH2", title: "next", creators: [], year: null, date_modified: "2026-07-17T00:00:00Z", has_convertible_pdf: true }], next_cursor: null };
    const controller = { load: vi.fn().mockReturnValueOnce(old).mockResolvedValueOnce(newest).mockResolvedValueOnce(appended) };
    const state = new ItemListState(controller as never);
    const staleRun = state.reload({ search: "old" });
    await state.reload({ search: "new" });
    resolveOld({ protocol_version: 1, items: [], next_cursor: "old-cursor" });
    await staleRun;
    expect(state.items.map((item) => item.title)).toEqual(["new"]);
    await state.nextPage();
    expect(controller.load).toHaveBeenLastCalledWith({ search: "new", cursor: "new-cursor" });
    expect(state.items.map((item) => item.title)).toEqual(["new", "next"]);
  });

  it("safe async callbacks report errors instead of rejecting", async () => {
    const report = vi.fn();
    safeAsync(async () => { throw new Error("boom"); }, report)();
    await vi.waitFor(() => expect(report).toHaveBeenCalledWith(expect.objectContaining({ message: "boom" })));
  });

  it("keeps Modal batch labels synchronized and replaces repeated attachment panels", async () => {
    const multi: InspectItemResponse = {
      ...inspection,
      pdf_candidates: [
        inspection.pdf_candidates[0]!,
        { attachment_item_key: "DEFGH234", title: "Alternate", filename: "alt.pdf", attachment_kind: "stored", selected_by_default: false, selection_reason: null },
        inspection.pdf_candidates[1]!,
      ],
    };
    const list: ListItemsResponse = { protocol_version: 1, items: [{ item_key: "ABCDEFGH", title: "Article", creators: [], year: null, date_modified: "2026-07-17T00:00:00Z", has_convertible_pdf: true }], next_cursor: null };
    const runQuery = vi.fn().mockResolvedValueOnce(list).mockResolvedValue(multi);
    const controller = new ItemPickerController({ runQuery, runTask: vi.fn(), requestFiles: {} as never, vaultPath: "D:/Vault" });
    const modal = new ItemPickerModal({} as never, controller);
    modal.open();
    const root = modal.contentEl as unknown as MockElement;
    await vi.waitFor(() => expect(allSettings(root).find((setting) => setting.name === "Article")).toBeDefined());

    const row = () => allSettings(root).find((setting) => setting.name === "Article")!;
    row().buttons.find((button) => button.label === "附件")!.click();
    await vi.waitFor(() => expect(allSettings(root).find((setting) => setting.name.startsWith("Stored PDF"))).toBeDefined());
    const attachment = (name: string) => allSettings(root).find((setting) => setting.name.startsWith(name))!;

    attachment("Stored PDF").buttons[0]!.click();
    await vi.waitFor(() => expect(attachment("Stored PDF").buttons[0]!.label).toBe("取消批量"));
    expect(attachment("Alternate").buttons[0]!.label).toBe("加入批量");
    expect(row().buttons.some((button) => button.label === "取消批量")).toBe(true);

    attachment("Alternate").buttons[0]!.click();
    await vi.waitFor(() => expect(attachment("Alternate").buttons[0]!.label).toBe("取消批量"));
    expect(attachment("Stored PDF").buttons[0]!.label).toBe("加入批量");
    attachment("Alternate").buttons[0]!.click();
    await vi.waitFor(() => expect(row().buttons.some((button) => button.label === "加入批量")).toBe(true));
    expect(attachment("Linked PDF").buttons[0]!.disabled).toBe(true);

    row().buttons.find((button) => button.label === "附件")!.click();
    await vi.waitFor(() => expect(runQuery).toHaveBeenCalledTimes(3));
    expect(allSettings(root).filter((setting) => setting.name.startsWith("Stored PDF"))).toHaveLength(1);
  });
});
