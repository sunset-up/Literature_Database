import { Modal, Notice, Setting } from "obsidian";
import type { App } from "obsidian";
import type { BatchRequestItem, RequestFileManager } from "./request-file-manager";
import type { InspectItemResponse, ListItemsResponse } from "./protocol";
import { withBatchRequest } from "./request-file-manager";
import { ProgressView } from "./progress-view";

type QueryResult = ListItemsResponse | InspectItemResponse;
type PickerDependencies = {
  runQuery(args: string[]): Promise<QueryResult>;
  runTask(args: string[]): Promise<unknown>;
  requestFiles: Pick<RequestFileManager, "createBatchRequest" | "remove" | "reportCleanupFailure">;
  vaultPath: string;
};
export type ListFilters = { search?: string; collection?: string; convertibleOnly?: boolean; cursor?: string };

export function safeAsync<T extends unknown[]>(action: (...args: T) => Promise<unknown>, report: (error: Error) => void): (...args: T) => void {
  return (...args) => { void action(...args).catch((error: unknown) => report(error instanceof Error ? error : new Error(String(error)))); };
}

export class ItemListState {
  items: ListItemsResponse["items"] = [];
  nextCursor: string | null = null;
  private filters: Omit<ListFilters, "cursor"> = {};
  private generation = 0;

  constructor(private readonly controller: Pick<ItemPickerController, "load">) {}

  async reload(filters: Omit<ListFilters, "cursor"> = {}): Promise<boolean> {
    this.filters = { ...filters };
    const generation = ++this.generation;
    const response = await this.controller.load(this.filters);
    if (generation !== this.generation) return false;
    this.items = response.items;
    this.nextCursor = response.next_cursor;
    return true;
  }

  async nextPage(cursor: string | null = this.nextCursor): Promise<boolean> {
    if (cursor === null || cursor !== this.nextCursor) return false;
    const generation = ++this.generation;
    const response = await this.controller.load({ ...this.filters, cursor });
    if (generation !== this.generation) return false;
    this.items = [...this.items, ...response.items];
    this.nextCursor = response.next_cursor;
    return true;
  }
}

export class ItemPickerController {
  private readonly selection = new Map<string, string>();
  private readonly inspected = new Map<string, Awaited<ReturnType<ItemPickerController["inspect"]>>["pdfCandidates"]>();
  constructor(private readonly deps: PickerDependencies) {}

  async load(filters: ListFilters = {}): Promise<ListItemsResponse> {
    const args = ["list-items", "--limit", "50"];
    if (filters.search) args.push("--query", filters.search);
    if (filters.collection) args.push("--collection-key", filters.collection);
    if (filters.convertibleOnly) args.push("--has-convertible-pdf");
    if (filters.cursor) args.push("--cursor", filters.cursor);
    return await this.deps.runQuery(args) as ListItemsResponse;
  }

  async inspect(itemKey: string): Promise<{
    itemKey: string;
    pdfCandidates: Array<{
      attachmentKey: string;
      title: string | null;
      filename: string | null;
      attachmentKind: "stored" | "linked";
      selectedByDefault: boolean;
      selectionReason: string | null;
      convertible: boolean;
    }>;
    selectedAttachmentKey: string | null;
  }> {
    const response = await this.deps.runQuery(["inspect-item", "--item-key", itemKey]) as InspectItemResponse;
    const candidates = response.pdf_candidates.map((candidate) => ({
      attachmentKey: candidate.attachment_item_key,
      title: candidate.title,
      filename: candidate.filename,
      attachmentKind: candidate.attachment_kind,
      selectedByDefault: candidate.selected_by_default,
      selectionReason: candidate.selection_reason,
      convertible: candidate.attachment_kind === "stored",
    }));
    const result = {
      itemKey: response.item_key,
      pdfCandidates: candidates,
      selectedAttachmentKey: candidates.find((candidate) => candidate.convertible && candidate.selectedByDefault)?.attachmentKey ?? null,
    };
    this.inspected.set(itemKey, candidates);
    return result;
  }

  async convertOne(itemKey: string, attachmentKey?: string): Promise<unknown> {
    const args = ["convert", "--item-key", itemKey, "--vault", this.deps.vaultPath];
    if (attachmentKey) args.push("--attachment-key", attachmentKey);
    return await this.deps.runTask(args);
  }

  async convertBatch(items: readonly BatchRequestItem[]): Promise<unknown> {
    return await withBatchRequest(this.deps.requestFiles as RequestFileManager, items, async (path) =>
      await this.deps.runTask(["convert-batch", "--request-file", path, "--vault", this.deps.vaultPath]));
  }

  async selectItem(itemKey: string): Promise<boolean> {
    if (this.selection.has(itemKey)) {
      this.selection.delete(itemKey);
      return false;
    }
    const inspection = await this.inspect(itemKey);
    if (inspection.selectedAttachmentKey === null) {
      this.selection.delete(itemKey);
      return false;
    }
    return this.toggleAttachment(itemKey, inspection.selectedAttachmentKey);
  }

  deselectItem(itemKey: string): void { this.selection.delete(itemKey); }

  toggleAttachment(itemKey: string, attachmentKey: string): boolean {
    const candidate = this.inspected.get(itemKey)?.find((value) => value.attachmentKey === attachmentKey);
    if (!candidate?.convertible) return false;
    if (this.selection.get(itemKey) === attachmentKey) {
      this.selection.delete(itemKey);
      return false;
    }
    this.selection.set(itemKey, attachmentKey);
    return true;
  }

  isSelected(itemKey: string, attachmentKey?: string): boolean {
    const selected = this.selection.get(itemKey);
    return attachmentKey === undefined ? selected !== undefined : selected === attachmentKey;
  }

  selectedItems(): BatchRequestItem[] {
    return [...this.selection].map(([item_key, attachment_key]) => ({ item_key, attachment_key }));
  }

  async convertSelected(): Promise<unknown> {
    const items = this.selectedItems();
    if (items.length === 0) throw new Error("Select at least one stored PDF before batch conversion");
    return await this.convertBatch(items);
  }
}

export class ItemPickerModal extends Modal {
  private filters: ListFilters = {};
  private readonly listState: ItemListState;
  private listContainer: HTMLElement | null = null;
  private attachmentContainer: HTMLElement | null = null;
  private currentInspection: Awaited<ReturnType<ItemPickerController["inspect"]>> | null = null;

  constructor(
    app: App,
    private readonly controller: ItemPickerController,
    private readonly attachProgress?: (view: ProgressView | null) => void,
  ) { super(app); this.listState = new ItemListState(controller); }

  private report = (error: Error): void => {
    new Notice(error.message);
    this.contentEl.createEl("div", { text: error.message, cls: "literature-pipeline-error" });
  };

  override onOpen(): void {
    this.contentEl.empty();
    this.contentEl.createEl("h2", { text: "选择 Zotero 文献" });
    const progressRoot = this.contentEl.createEl("div", { cls: "literature-pipeline-progress" });
    this.attachProgress?.(new ProgressView(progressRoot));
    new Setting(this.contentEl).setName("搜索").addText((text) => text.onChange((value) => { this.filters.search = value || undefined; }));
    new Setting(this.contentEl).setName("Collection key").addText((text) => text.onChange((value) => { this.filters.collection = value || undefined; }));
    new Setting(this.contentEl).setName("仅可转换 PDF").addToggle((toggle) => toggle.onChange((value) => { this.filters.convertibleOnly = value; }));
    new Setting(this.contentEl).addButton((button) => button.setButtonText("加载").onClick(safeAsync(async () => this.refresh(false), this.report)));
    new Setting(this.contentEl).addButton((button) => button.setButtonText("转换所选文献").onClick(safeAsync(async () => { await this.controller.convertSelected(); }, this.report)));
    this.listContainer = this.contentEl.createEl("div", { cls: "literature-pipeline-items" });
    this.attachmentContainer = this.contentEl.createEl("div", { cls: "literature-pipeline-attachments" });
    safeAsync(async () => this.refresh(false), this.report)();
  }

  override onClose(): void { this.attachProgress?.(null); }

  private async refresh(nextPage: boolean): Promise<void> {
    const cursor = this.listState.nextCursor;
    const accepted = nextPage ? await this.listState.nextPage(cursor) : await this.listState.reload(this.filters);
    if (!accepted || this.listContainer === null) return;
    this.renderList();
  }

  private renderList(): void {
    if (this.listContainer === null) return;
    const list = this.listContainer;
    list.replaceChildren();
    for (const item of this.listState.items) {
      const row = new Setting(list).setName(item.title ?? item.item_key)
        .setDesc(`${item.creators.join(", ")} ${item.year ?? ""}`);
      row.addButton((button) => button.setButtonText("附件").onClick(safeAsync(async () => this.showAttachments(item.item_key), this.report)));
      row.addButton((button) => button.setButtonText(this.controller.isSelected(item.item_key) ? "取消批量" : "加入批量").setDisabled(!item.has_convertible_pdf).onClick(safeAsync(async () => {
        await this.controller.selectItem(item.item_key);
        this.renderList();
        this.renderAttachmentPanel();
      }, this.report)));
    }
    if (this.listState.nextCursor !== null) {
      const capturedCursor = this.listState.nextCursor;
      new Setting(list).addButton((button) => button.setButtonText("下一页").onClick(safeAsync(async () => {
        const acceptedNext = await this.listState.nextPage(capturedCursor);
        if (acceptedNext) this.renderList();
      }, this.report)));
    }
  }

  private async showAttachments(itemKey: string): Promise<void> {
    this.currentInspection = await this.controller.inspect(itemKey);
    this.renderAttachmentPanel();
  }

  private renderAttachmentPanel(): void {
    if (this.attachmentContainer === null || this.currentInspection === null) return;
    const container = this.attachmentContainer;
    const inspection = this.currentInspection;
    container.replaceChildren();
    for (const attachment of inspection.pdfCandidates) {
      const label = `${attachment.title ?? attachment.filename ?? attachment.attachmentKey} · ${attachment.attachmentKind}`;
      const row = new Setting(container).setName(label).setDesc(attachment.selectionReason ?? "");
      row.addButton((button) => button
        .setButtonText(this.controller.isSelected(inspection.itemKey, attachment.attachmentKey) ? "取消批量" : "加入批量")
        .setDisabled(!attachment.convertible)
        .onClick(safeAsync(async () => {
          this.controller.toggleAttachment(inspection.itemKey, attachment.attachmentKey);
          this.renderList();
          this.renderAttachmentPanel();
        }, this.report)));
      row.addButton((button) => button.setButtonText("立即转换").setDisabled(!attachment.convertible)
        .onClick(safeAsync(async () => { await this.controller.convertOne(inspection.itemKey, attachment.attachmentKey); }, this.report)));
    }
  }
}
