export class Notice {
  static messages: string[] = [];
  constructor(public readonly message: string) { Notice.messages.push(message); }
}
export class MockElement {
  children: MockElement[] = [];
  settings: Setting[] = [];
  textContent = "";
  cls = "";
  constructor(public readonly tag = "div") {}
  empty(): void { this.children = []; this.settings = []; this.textContent = ""; }
  replaceChildren(): void { this.empty(); }
  createEl(tag: string, options: { text?: string; cls?: string } = {}): MockElement {
    const child = new MockElement(tag);
    child.textContent = options.text ?? "";
    child.cls = options.cls ?? "";
    this.children.push(child);
    return child;
  }
}
export class Plugin {
  app: unknown;
  commands: unknown[] = [];
  ribbons: unknown[] = [];
  tabs: unknown[] = [];
  data: unknown = null;
  constructor(app: unknown = { vault: { adapter: new FileSystemAdapter("C:/Vault") } }, _manifest?: unknown) { this.app = app; }
  addCommand(command: unknown): void { this.commands.push(command); }
  addRibbonIcon(icon: string, title: string, callback: () => void): void { this.ribbons.push({ icon, title, callback }); }
  addSettingTab(tab: unknown): void { this.tabs.push(tab); }
  async loadData(): Promise<unknown> { return this.data; }
  async saveData(value: unknown): Promise<void> { this.data = value; }
}
export class PluginSettingTab {
  containerEl = new MockElement();
  app: unknown;
  constructor(app: unknown, _plugin: unknown) { this.app = app; }
}
class Component<T> {
  setValue(_value: T): this { return this; }
  onChange(_callback: (value: T) => unknown): this { return this; }
}
export class ButtonComponent {
  label = "";
  disabled = false;
  private callback: (() => void) | null = null;
  setButtonText(value: string): this { this.label = value; return this; }
  setDisabled(value: boolean): this { this.disabled = value; return this; }
  onClick(callback: () => void): this { this.callback = callback; return this; }
  click(): void { if (!this.disabled) this.callback?.(); }
}
export class Setting {
  name = "";
  description = "";
  buttons: ButtonComponent[] = [];
  constructor(container: unknown) { (container as MockElement).settings.push(this); }
  setName(name: string): this { this.name = name; return this; }
  setDesc(description: string): this { this.description = description; return this; }
  addText(callback: (component: Component<string>) => unknown): this { callback(new Component<string>()); return this; }
  addToggle(callback: (component: Component<boolean>) => unknown): this { callback(new Component<boolean>()); return this; }
  addButton(callback: (component: ButtonComponent) => unknown): this { const button = new ButtonComponent(); this.buttons.push(button); callback(button); return this; }
}
export class Modal {
  contentEl = new MockElement();
  constructor(public app: unknown) {}
  open(): void { this.onOpen(); }
  close(): void {}
  onOpen(): void {}
}
export class FileSystemAdapter {
  constructor(private readonly basePath: string) {}
  getBasePath(): string { return this.basePath; }
}

export function allSettings(root: MockElement): Setting[] {
  return [...root.settings, ...root.children.flatMap(allSettings)];
}
