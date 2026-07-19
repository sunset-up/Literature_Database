# 文献转换流水线 Phase 1 架构与协议规范

**状态：protocol v1 已冻结；Phase 1 实现已批准，尚未开始**

## 0. 文档权威性与变更规则

本文档是 Phase 1 架构、组件职责、领域契约、文件所有权、事务恢复和 CLI protocol v1 的唯一规范来源。迁移完成后，执行计划、代码示例、测试和插件实现均不得独立定义第二套接口或状态语义；发生冲突时以本文档为准。

本文档由经过五轮评审的 development plan 合并而来；迁移时重叠内容以该 development plan 的最新版本为准，原设计文档仅保留未被否定的独有决策。历史 review recommendations 保留日期用于审计，但不构成运行时规范来源。

规范要求使用稳定标识：`SCOPE-*`（范围）、`ARCH-*`（架构与职责）、`DATA-*`（数据与文件）、`OUTPUT-*`（输出）、`LOCK-*`（锁）、`TXN-*`（事务恢复）、`PROTO-*`（CLI 协议）、`OPS-*`（诊断运维）和 `TEST-*`（验收）。执行计划必须引用这些标识，不引用本文档行号。

### 0.1 protocol v1 批准记录

2026-07-13，人工在完成协议规范、逐字段示例和质量复审后明确回复“批准”，批准并冻结 protocol v1，同时批准进入 Phase 1 实现。此记录只表示实现已获授权，不表示 Task 1 或任何实现工作已经开始或完成。Task 1 开始后，任何不兼容的公开协议变更都必须引入显式版本迁移，不得原地改写 protocol v1。

## 1. 项目定位（SCOPE-1）

本项目是面向单用户、单设备、个人 Zotero Library 和单个 Obsidian Vault 的本地文献转换工具。

第一版运行环境：

```text
单个用户
单台桌面电脑
个人 Zotero Library
一个 Obsidian Vault
本地 Python + Marker
```

项目不以多用户协作、Zotero Group Library、多设备同时写入、分布式锁、网络共享目录并发或通用插件发布为目标。即使 Vault 通过 Obsidian Sync、OneDrive、Dropbox 或 Git 同步，也只同步转换结果，不支持多台设备同时运行转换。

支持 Windows、macOS 和 Linux 桌面端。Android 和 iOS 只能查看同步后的 Markdown 和图片，不能运行 Python 或 Marker。Obsidian 插件必须声明为 desktop-only。

## 2. Phase 1 范围（SCOPE-2）

Phase 1 实现以下本地流水线：

```text
个人 Zotero Library -> Zotero stored PDF -> Marker -> Markdown -> Obsidian Vault
```

必须实现：

- 从个人 Zotero SQLite 数据库读取文献及 collection 元数据。
- 只解析 Zotero `storage/<attachment-key>/` 中的 PDF。
- 插件中搜索、分页和选择文献。
- 单项转换和顺序批量转换。
- 同一批次在一个 Python 进程内复用 Marker 模型。
- 使用 `_items/<item-key>/` 作为 canonical 目录。
- 分离 `generated/`、`derived/` 和 `notes.md` 所有权。
- 使用 manifest、严格 SHA-256、metadata-only refresh。
- 使用 staging、backup、rollback 和轻量 transaction journal。
- 使用按 Vault 区分的本机全局写锁。
- 查询命令输出 JSON，长任务输出 JSON Lines。
- 提供基础 `doctor`、`verify` 和 `clean-temp`。
- 支持中文路径和 Windows 空格路径。

Phase 1 不实现 AI 摘要、知识抽取或知识图谱。

## 3. 明确不在当前范围内（SCOPE-3）

- Zotero Group Library。
- portable library identity 和跨设备 canonical path。
- absolute linked attachment、relative linked attachment 和 Linked Attachment Base Directory。
- 多设备并发、远程主机锁、heartbeat、lease 和分布式事务。
- item、collection、catalog 多层锁。
- `catalog.json`、`CatalogStore` 和 catalog 重建。
- collection 导航页面；只在 manifest 和 frontmatter 中保留 collection 信息。
- capability registry、通用 feature flag 和插件发布兼容层。
- CUDA/MPS 自动配置、高级取消和复杂 stale lock 策略。

未来增加上述能力时必须保持现有 manifest 可迁移，并且不得改变 `notes.md` 的用户所有权。

## 4. 核心决策（ARCH-1）

- Marker 是唯一 Phase 1 转换引擎，通过 `MarkerAdapter` 隔离第三方调用。
- 当前仅支持个人 Zotero Library，使用 Zotero `item_key` 作为文献目录标识。
- Zotero 内部 `library_id` 只用于 Python 查询，可选写入诊断信息，不参与目录身份。
- 只支持 Zotero stored PDF，因此附件候选选择和 storage 路径解析由一个 `AttachmentResolver` 完成。
- `generated/manifest.json` 是转换状态的权威来源，不维护额外 catalog。
- 每次准备返回 skip 前重新计算源 PDF SHA-256。
- 所有 `generated/` 更新都使用同一事务框架，包括 metadata-only refresh。
- 同一时刻只允许一个写任务，通过系统应用状态目录中的按 Vault 全局锁控制。
- collection index 不阻塞 Phase 1；collection stable key 和路径保存在 manifest，用户可读路径写入 frontmatter。
- `notes.md` 首次成功导入时创建一次，之后自动流程永不修改。
- 默认日志写入操作系统日志目录，不写入 Vault。
- 使用已有 Conda 环境 `literature_database`，插件优先直接调用其中的 Python 或 CLI 可执行文件。

## 5. 简化架构（ARCH-2）

```text
Obsidian Plugin（桌面端）
  |- Zotero 文献列表、搜索和分页
  |- 文献选择
  |- 转换进度和结果 UI
  `- Python CLI 启动与 JSON/JSONL 解析
       |
       v
Python CLI
  |- ZoteroRepository
  |- ZoteroSchemaMapper
  |- AttachmentResolver
  |- ConversionOrchestrator
  |- MarkerAdapter
  |- MarkerMarkdownNormalizer
  |- OutputBuilder
  |- MetadataSynchronizer
  |- VaultExporter
  |- ManifestStore
  |- GeneratedOutputValidator
  |- SimpleWriteLock
  |- TransactionManager
  |- ProtocolOutput / TaskProtocolSession
  `- DiagnosticsService
```

组件职责：

- `ZoteroRepository`：严格只读查询个人 Zotero 数据库。
- `ZoteroSchemaMapper`：集中定义受支持 Zotero schema 的表、字段和 SQL。
- `AttachmentResolver`：在父文献的直接 stored attachments 中选择一个 PDF，并解析 `storage/<attachment-key>/` 路径。
- `ConversionOrchestrator`：协调锁、恢复、附件与 source snapshot、转换决策和输出事务；不拥有 CLI terminal 状态机。
- `MarkerAdapter`：加载 Marker、复用模型并返回 Markdown 和资源。
- `MarkerMarkdownNormalizer`：规范化 Markdown/HTML/Obsidian 图片语法、canonical asset 命名和 external-image policy；危险本地引用在转换阶段立即失败。
- `OutputBuilder`：只在内存中组装 frontmatter、正文、assets、manifest 和 warnings，不写 Vault。
- `MetadataSynchronizer`：只更新 frontmatter 和 manifest，不运行 Marker。
- `VaultExporter`：只向 `TransactionHandle` 登记的 staging 写入 PreparedOutput，不规范化 Markdown、不验证 generated、不决定 promotion。
- `ManifestStore`：只读取、迁移、序列化和验证 manifest schema/内部字段，不访问 article body 或 assets。
- `GeneratedOutputValidator`：generated/staging 文件系统完整性的唯一校验组件，负责 article/body hash、frontmatter、asset、引用、containment、symlink/reparse point 和 orphan 检查。
- `SimpleWriteLock`：通过原子排他创建实现本机单写任务约束。
- `TransactionManager`：安全创建首次 item root，管理 staging、backup、journal、promotion、rollback 和两阶段恢复。
- `ProtocolOutput`：正常和异常 operational protocol 的唯一 stdout stream owner。
- `TaskProtocolSession`：长任务 run/item 生命周期、sequence 和唯一 terminal 的所有者。
- `DiagnosticsService`：实现 `doctor`、`verify`、临时目录诊断和脱敏诊断导出。

插件不直接查询 SQLite、不拼接 Marker 命令，也不实现转换状态判断。Python CLI 可以脱离 Obsidian 独立运行和测试。

### 5.1 核心服务接口（ARCH-3）

以下签名是跨模块规范接口。执行计划中的实现片段只能实现这些接口，不得改名、退回自由字符串或增加第二个职责所有者：

```python
class ManifestStore:
    def load(self, generated_dir: Path) -> Manifest: ...
    def serialize(self, manifest: Manifest) -> bytes: ...
    def validate_manifest(self, manifest: Manifest) -> None: ...


class VaultExporter:
    def write_staging(
        self,
        handle: TransactionHandle,
        prepared: PreparedOutput,
        lock: LockIdentity,
    ) -> None: ...


class GeneratedOutputValidator:
    def validate(self, generated_dir: Path, manifest: Manifest) -> ValidationResult: ...


class TransactionManager:
    def begin(
        self,
        vault: Path,
        item_key: str,
        run_id: str,
        operation: TransactionOperation,
        lock: LockIdentity,
    ) -> TransactionHandle: ...
    def mark_staging_validated(self, handle: TransactionHandle, lock: LockIdentity) -> None: ...
    def inspect_recovery(self, item_dir: Path, lock: LockIdentity) -> RecoveryInspection: ...
    def apply_recovery(
        self,
        inspection: RecoveryInspection,
        source: RecoverySourceContext | None,
        lock: LockIdentity,
    ) -> RecoveryResult: ...
    def promote(self, handle: TransactionHandle, lock: LockIdentity) -> PromotionResult: ...


class ConversionOrchestrator:
    def convert_one(
        self,
        request: ConvertRequest,
        lock: LockIdentity,
        workdir: Path,
    ) -> ItemOutcome: ...
    def refresh_metadata(self, request: RefreshRequest, lock: LockIdentity) -> ItemOutcome: ...
```

`ValidationResult` 强制 `valid=True -> error=None`、`valid=False -> error` 必填。`ReleaseResult` 强制 `released=True -> error=None`、`released=False -> error` 必填；warning 可以与成功释放并存。`PromotionResult` 只承载 warnings，成功即返回，失败统一抛 `PipelineError`，不设置 `promoted` bool。`RecoverySourceContext` 强制 accessible/source 一致：accessible 时必须有 `SourceSnapshot`，inaccessible 时 source 必须为 None。`StaleLockClearResult` 的 status/code 映射固定为：no_lock/None、stale_lock_cleared/STALE_WRITE_LOCK_CLEARED、active_lock/WRITE_TASK_ALREADY_RUNNING，以及 uncertain/LOCK_METADATA_INVALID、PROCESS_IDENTITY_UNAVAILABLE 或 LOCK_CHANGED_DURING_CLEANUP。

所有公开 repository、resolver、adapter、store、lock、transaction 和 service 边界只抛 `PipelineError(ErrorProblem)`；原生异常必须在边界转换。unexpected exception 只由 CLI 最外层映射为 INTERNAL_ERROR，traceback 只进入脱敏日志/stderr。warnings 统一通过 `merge_warnings()` 按来源顺序合并，以 `(code, message, suggestion)` 去重但不排序；所有非失败 item terminal 必须携带完整 warnings。

### 5.2 ProtocolOutput、RunContext 与任务状态机（PROTO-1）

operational command 启动后、Typer/Click 参数解析前必须创建一个 `RunContext` 和一个 `ProtocolOutput`。`ProtocolOutput.from_stdout_fd()` 使用 `os.dup(1)` 保存原始 stdout，再固定以 `encoding="utf-8"`、`newline="\n"`、`buffering=1` 打开独立 stream。查询 JSON 和每条 JSONL 都恰好以一个 LF 结束；Windows 不得产生 CRLF。业务模块禁止直接调用 `print()` 或 `sys.stdout.write()` 输出协议。

```python
class RunContext(StrictModel):
    run_id: str
    started_at: datetime


class ProtocolOutput:
    @classmethod
    def from_stdout_fd(cls) -> "ProtocolOutput": ...
    def write_json(self, payload: BaseModel) -> None: ...
    def create_jsonl_writer(self, run_id: str) -> JsonlWriter: ...
    def close(self) -> None: ...


class TaskProtocolSession:
    def __init__(self, writer: JsonlWriter, run_context: RunContext) -> None: ...
    @property
    def started(self) -> bool: ...
    @property
    def terminal_emitted(self) -> bool: ...
    def start(self) -> None: ...
    def start_item(self, item_key: str) -> None: ...
    def succeed_item(self, item_key: str, warnings: tuple[WarningProblem, ...]) -> None: ...
    def skip_item(self, item_key: str, reason: str, warnings: tuple[WarningProblem, ...]) -> None: ...
    def fail_item(self, item_key: str, problem: ErrorProblem) -> None: ...
    def complete_item(self, summary: ItemRunSummary) -> None: ...
    def complete_clean_temp(self, summary: CleanTempSummary, details: CleanTempDetails) -> None: ...
    def fail_run(self, problem: ErrorProblem) -> None: ...
```

查询命令不捕获 `PipelineError`，由 `run_cli()` 输出一个 `QueryErrorResponse`。长任务只创建一个 `ProtocolOutput -> JsonlWriter -> TaskProtocolSession` 链；task session 是从 `run_started` 起的唯一事件和 terminal owner。session 必须验证 writer/run context 的 run_id 相同；start 只能一次；item terminal 前必须有 item_started；每个 item 只有一个 terminal；active item 未结束时禁止 complete；run terminal 只有一个；run terminal 后禁止事件；sequence 从 1 连续递增。尚未 start 的 `fail_run()` 先输出 run_started，再输出 run_failed。

生产入口与测试入口统一为：

```python
def run_cli(
    args: list[str],
    protocol_output: ProtocolOutput,
    run_context: RunContext,
) -> int: ...
```

`main()` 只负责从 duplicated stdout 构造 ProtocolOutput、创建 RunContext、调用 `run_cli(sys.argv[1:], ...)`、关闭 stream 并以返回值退出。`run_cli()` 处理参数解析错误、查询错误、session 尚未 start 的 task 错误，以及对已创建 session 调用同一 `fail_run()`；不得新建第二个 writer。CliRunner 只验证 callback 参数绑定、成功路径、命令注册、help 和 version；参数错误协议必须直接测试 `run_cli()`，并与 `python -m literature_pipeline` subprocess payload 对比。help、version 和 shell completion 是人类可读例外，不走业务 JSON/JSONL。

### 5.3 插件流协议验证（PROTO-2）

插件对每行先做严格 Zod schema 校验，再维护完整流状态：

```typescript
type ProtocolState = {
  runId: string | null;
  expectedSequence: number;
  runStarted: boolean;
  runTerminal: boolean;
  activeItems: Set<string>;
  terminalItems: Set<string>;
};
```

插件必须拒绝：run_id 改变、sequence 重复或跳号、第一条不是 run_started、item terminal 没有对应 item_started、同一 item 重复 terminal、run terminal 后继续事件、两个 run terminal，以及仍有 active item 时 run_completed。进程退出但缺少 terminal、存在半行或 stdout 混入非 JSON 同样是协议错误；stderr 永不参与结果解析。

### 5.4 输出与事务职责边界（OUTPUT-1、TXN-1）

Marker 和 `OutputBuilder.prepare()` 只使用系统 workdir 与内存，不修改 Vault。完整转换顺序固定为：resolve attachment -> `SourceSnapshot` -> converter identity -> Marker convert -> OutputBuilder.prepare -> TransactionManager.begin -> VaultExporter.write_staging(handle) -> GeneratedOutputValidator.validate -> mark_staging_validated -> promote。Marker 或 OutputBuilder 失败不得留下 journal/staging；事务现场只覆盖真正的 Vault 写入阶段。

`VaultExporter` 写入前必须验证 handle.run_id 与 lock、handle staging 是 item_dir 的直接 `.staging-<run-id>` 子目录、当前 journal 的 run_id/operation/state/staging_dir 与 handle 完全一致，以及 staging real path 未逃逸。它不得根据裸 staging 路径推断事务身份。

staging 根直接包含 `article.md`、`assets/` 和 `manifest.json`，不得嵌套 `generated/`；promotion 将整个 staging 目录重命名为 generated。canonical 图片统一编码为 PNG，按规范化名称、内容 hash 和原始 index 确定性排序并命名 `image-NNNN.png`。重复引用不重复消费；同名同内容去重；同名异内容必须由 source identity 唯一映射，否则抛 AMBIGUOUS_ASSET_REFERENCE。OutputBuilder 两次处理相同输入必须产生逐 byte 相同的 article/assets/manifest。

`TransactionManager.begin()` 是首次 item root 的唯一创建者。顺序固定为：验证 lock -> 验证 vault/output root -> 验证 item key 匹配 `^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$` 且是安全 leaf -> 验证 `_items` 及父路径无 symlink/junction/reparse escape -> 创建或安全复用 item root -> 平台支持时 fsync 父目录 -> 原子写 staging_created journal -> 创建 staging -> 返回 handle。item root 创建失败返回 OUTPUT_ROOT_NOT_WRITABLE 或 PATH_OUTSIDE_VAULT；journal 写失败保留安全空 item root并返回 TRANSACTION_JOURNAL_WRITE_FAILED；staging 创建失败保留 journal 作为恢复证据。

### 5.5 Recovery source 可达性（TXN-2）

恢复分为 `inspect_recovery()` 和 `apply_recovery()`。当 inspection 要求 source check 时，orchestrator 通过 `_resolve_recovery_source()` 解析 attachment 和唯一 `SourceSnapshot`。只有 MISSING_PDF_ATTACHMENT、PDF_ATTACHMENT_NOT_ACCESSIBLE 和 PDF_SIGNATURE_INVALID 转换为 `RecoverySourceContext(accessible=False, source=None)`；其他 PipelineError 原样抛出。固定顺序为 inspect -> resolve recovery source -> apply recovery -> recovery 完成 -> 如果后续新转换仍需要 source 且 resolved 为 None，再执行正常解析并返回实际 source 错误。completed-invalid + inaccessible 必须真实进入人工恢复分支，而不是在 recovery 前终止。

## 6. 文献身份与 Zotero URI（DATA-1）

Phase 1 仅支持个人库，因此文献身份简化为：

```json
{
  "item_key": "ABCD2345"
}
```

`item_key` 用于 CLI 参数、canonical 目录、manifest 和 JSONL item 字段。Zotero URI 固定为：

```text
zotero://select/library/items/<itemKey>
```

Zotero SQLite 的 `library_id` 只属于 repository 内部查询细节，不写入目录名，不设计 portable mapping，也不作为跨设备主键。

## 7. Vault 目录与文件所有权（DATA-2）

```text
<vault>/文献库/
  _items/
    <item-key>/
      generated/
        article.md
        assets/
        manifest.json
      derived/
      notes.md
      .transaction.json
```

转换期间可能临时出现：

```text
<item>/.staging-<run-id>/
<item>/.backup-<run-id>/
```

目录所有权：

- `generated/`：转换流水线拥有，可完整重建。
- `derived/`：未来 AI 流程拥有，可完整重建。
- `notes.md`：用户拥有，转换、强制重转、metadata refresh、verify 和恢复流程均不得覆盖。
- `.transaction.json`：事务管理器拥有，仅用于单机崩溃恢复。

第一篇文献首次成功导入且没有历史成功 manifest 时，如果 `notes.md` 不存在，使用排他创建方式写入模板：

```markdown
---
zotero_item_key: ABCD2345
---

# 我的笔记
```

用户后来手动删除 `notes.md` 后，普通转换不自动重建；只能通过 `init-notes` 显式创建。

Phase 1 不创建 `collections/`、Vault 内 locks、Vault 内 logs 或 `.literature-pipeline/catalog.json`。

## 8. Zotero 数据库访问（DATA-3）

数据库必须先要求绝对路径并用 `Path.resolve(strict=True).as_uri()` 生成百分号编码的 file URI，再追加 `?mode=ro` 打开；不得手工拼接未经编码的 Windows 路径：

```text
file:zotero.sqlite?mode=ro
```

连接后执行：

```sql
PRAGMA query_only = ON;
PRAGMA busy_timeout = 3000;
```

禁止写入数据库、创建索引、执行 migration、修复 Zotero 数据或改变 journal mode。查询前检测：

- 数据库能否只读打开。
- busy 是否超过重试超时。
- 必需表和字段是否存在。
- 当前 schema mapping 是否受支持。
- 读取查询是否成功。

Zotero 正常打开时，只要只读连接和查询成功就继续，不把 Zotero 正在运行本身视为错误。未知 schema 返回 `UNSUPPORTED_ZOTERO_SCHEMA`。

## 9. Stored PDF 附件规则（DATA-4）

`AttachmentResolver` 只考虑所选文献的直接子附件，并只支持 Zotero stored PDF：

1. 读取 attachment item key、stored path 语义和 MIME type。
2. attachment key 只允许 Zotero key 使用的安全字符，拒绝路径分隔符、`.`、`..` 和绝对路径片段。
3. 确认附件属于当前父文献，并且是 Zotero stored attachment。
4. 组合 `<zotero-data>/storage/<attachment-key>/<filename>` 后进行规范化和真实路径解析。
5. 确认最终真实路径位于 `<zotero-data-real>/storage/<attachment-key-real>/` 内，拒绝 `..`、绝对路径注入、symlink、junction 或 reparse point 逃逸。
6. 候选发现条件为 MIME 类型是 `application/pdf` 或扩展名是 `.pdf`，任意一项满足即可；MIME 缺失或扩展名缺失不能单独排除真实 PDF。
7. 以只读方式打开文件，并以 magic bytes `%PDF-` 作为最终 PDF 确认依据。MIME、扩展名和内容不一致时产生 `PDF_METADATA_MISMATCH` warning；内容不是 PDF 时返回 `PDF_SIGNATURE_INVALID`。
8. 优先 Zotero 标记或标题可识别的主全文 PDF。
9. 降低标题含 `supplementary`、`supporting information`、`appendix`、`附件`、`补充材料` 的候选优先级。
10. 仍有多个候选时，按规范化标题和 attachment key 确定性排序，记录选择原因。

Phase 1 不转换 linked attachment。`list-items.has_convertible_pdf` 只表示是否存在可转换 stored PDF，因此 linked-only item 为 false；`inspect-item` 可以展示 linked PDF，但其 `selected_by_default` 永远为 false。显式指定 linked attachment 时返回 `UNSUPPORTED_ATTACHMENT_TYPE`，提示用户将附件存入 Zotero storage 后重试。

`inspect-item` 必须返回全部 PDF 候选及默认选择：

```json
{
  "protocol_version": 1,
  "item_key": "ABCD2345",
  "pdf_candidates": [
    {
      "attachment_item_key": "EFGH6789",
      "title": "Publisher version",
      "filename": "paper.pdf",
      "attachment_kind": "stored",
      "selected_by_default": true,
      "selection_reason": "preferred_full_text_pdf"
    },
    {
      "attachment_item_key": "IJKL2345",
      "title": "Linked manuscript",
      "filename": "accepted.pdf",
      "attachment_kind": "linked",
      "selected_by_default": false,
      "selection_reason": null
    }
  ]
}
```

用户可通过 `--attachment-key` 覆盖默认选择。指定 key 必须是当前文献的直接 stored PDF 附件；不属于当前文献时返回 `INVALID_REQUEST`，linked attachment 返回 `UNSUPPORTED_ATTACHMENT_TYPE`。

示例解析结果：

```json
{
  "item_key": "ABCD2345",
  "attachment_item_key": "EFGH6789",
  "selection_reason": "preferred_full_text_pdf",
  "accessible": true
}
```

绝对 PDF 路径只在当前进程内使用，不写入 frontmatter 或 manifest。

源 PDF 只能通过 `snapshot_source_pdf()` 生成 `SourceSnapshot(size, mtime_ns, sha256)`。实现执行读取前 stat -> 流式 SHA-256 -> 读取后 stat，比较 size、mtime_ns 和平台可用 file identity；变化时重试一次，仍变化则返回可重试的 PDF_ATTACHMENT_NOT_ACCESSIBLE。该 snapshot 是增量决策、OutputBuilder、ManifestBuilder、frontmatter source hash 和 RecoverySourceContext 的唯一输入；一次 item 流程内后续组件不得重新 stat 或 hash PDF。

## 10. Manifest（OUTPUT-2）

`generated/manifest.json` schema v1：

```json
{
  "schema_version": 1,
  "pipeline_version": "0.1.0",
  "item": {
    "item_key": "ABCD2345",
    "attachment_item_key": "EFGH6789",
    "selection_reason": "preferred_full_text_pdf"
  },
  "source": {
    "size": 4381204,
    "mtime_ns": 1783700000000000000,
    "sha256": "..."
  },
  "metadata": {
    "fingerprint": "...",
    "collections": [
      {
        "collection_key": "CLLC2345",
        "path": ["炼钢", "泡沫渣"]
      }
    ]
  },
  "converter": {
    "engine": "marker",
    "package_version": "x.y.z",
    "model_id": "marker-model-name",
    "model_revision": "cache-sha256:...",
    "config_hash": "...",
    "markdown_normalizer_version": 1,
    "asset_normalizer_version": 1,
    "frontmatter_schema_version": 1,
    "output_schema_version": 1,
    "external_image_policy": "allow_with_warning",
    "fingerprint_sha256": "..."
  },
  "outputs": {
    "article_sha256": "...",
    "body_sha256": "...",
    "asset_count": 14
  },
  "status": "success",
  "converted_at": "2026-07-10T11:00:00Z",
  "metadata_refreshed_at": "2026-07-10T12:00:00Z"
}
```

Phase 1 记录 `body_sha256` 和 `asset_count`。`body_sha256` 用于证明 metadata refresh 没有改变 Markdown 正文；`verify` 根据 Markdown 引用检查资源安全性和存在性。未来若需要精确资源完整性，可在兼容 schema migration 中增加 `asset_hashes`。

`converter.fingerprint_sha256` 是完整转换器身份。实现先构造以下规范化对象，再使用 UTF-8、键名排序、无多余空白的稳定 JSON 序列化，最后计算 SHA-256：

```json
{
  "engine": "marker",
  "package_version": "x.y.z",
  "model_id": "marker-model-name",
  "model_revision": "cache-sha256:...",
  "options": {},
  "markdown_normalizer_version": 1,
  "asset_normalizer_version": 1,
  "frontmatter_schema_version": 1,
  "output_schema_version": 1,
  "external_image_policy": "allow_with_warning"
}
```

`config_hash` 是相同规范化规则下对 Marker conversion options 的 SHA-256，供人类诊断；最终增量判断使用覆盖全部字段的 `fingerprint_sha256`。`output_schema_version` 同时代表 canonical 输出目录规则，图片重命名或 asset 路径规则变化则提升 `asset_normalizer_version` 或 `output_schema_version`。

Phase 1 明确采用“实际加载模型缓存目录的确定性内容指纹”作为 `model_revision`，但不得在每次 CLI 启动时重新读取并 SHA-256 全部模型权重。模型指纹由持久化缓存提供：首次发现模型、缓存缺失或显式要求全量校验时，对 Marker 实际加载的每个模型目录做 real-path containment 校验，按模型 ID、相对文件路径排序，对核心配置、tokenizer 和权重文件的内容 SHA-256 构造清单，再对稳定 JSON 清单计算总 SHA-256，写为 `cache-sha256:<digest>`。

模型指纹缓存位于系统应用状态目录，不写入 Vault 或 manifest：

```text
<系统应用状态目录>/literature-pipeline/model-fingerprints/v1/<model-set-key>.json
```

`model-set-key` 是对 `{model_id, normalized_real_model_roots[]}` 稳定 JSON 序列化后的 SHA-256；模型根目录按规范化 real path 排序。因此模型 ID 或任一模型根路径变化会定位到不同缓存文件。绝对模型路径只存在于本机缓存键计算过程，不写入 manifest、frontmatter 或 Vault。

缓存 schema v1：

```json
{
  "schema_version": 1,
  "model_id": "marker-model-name",
  "model_set_key": "...",
  "files": [
    {
      "root_id": "layout",
      "relative_path": "model.safetensors",
      "size": 123456789,
      "mtime_ns": 1783700000000000000,
      "file_identity": "platform-file-id-or-null",
      "sha256": "..."
    }
  ],
  "aggregate_sha256": "...",
  "verified_at": "2026-07-10T11:00:00Z"
}
```

每次 CLI 启动仍枚举实际需要的模型文件，但只读取路径和低成本文件元数据。文件唯一键固定为 `(root_id, relative_path)`，防止多个 artifact root 的同名文件互相覆盖。文件集合以及每个文件的 `root_id`、`relative_path`、`size`、`mtime_ns` 和可用的 `file_identity` 均与缓存一致时，直接复用已缓存的单文件 hash 和 `aggregate_sha256`，不读取权重内容。新增、删除或元数据变化时，仅重新 SHA-256 新增或变化的文件，复用其余文件 hash，再重算聚合指纹。平台无法提供稳定文件身份时允许使用 `root_id + relative_path + size + mtime_ns`；个人单机 Phase 1 不防御能够同时篡改模型内容并伪造全部文件元数据的对手。

缓存失效条件包括：schema 不兼容、JSON 或聚合内容损坏、模型 ID/模型根路径变化、文件集合变化、任一文件元数据变化，或用户显式运行 `doctor --full --rehash-models`。缓存损坏视为 cache miss 并尝试安全重建，不直接信任；重建失败才返回 `CONVERTER_FINGERPRINT_INVALID`。扫描每个需重新哈希的文件时执行“读取前 stat -> 内容 hash -> 读取后 stat”，两次元数据不一致则重试一次，仍变化时失败，防止把下载中或正在替换的模型写入缓存。

缓存更新使用同目录 tmp、flush、文件 `fsync` 和 `os.replace()` 原子替换；并发读取者只能看到旧完整版本或新完整版本。多个进程并发计算允许产生相同的确定性结果，写入前必须再次验证模型文件元数据未变化。单个 CLI 进程在内存中复用已解析的缓存和最终指纹。不得仅使用目录 mtime、未排序目录遍历结果或未校验的缓存值。无法确定 `model_id` 返回 `MODEL_IDENTITY_UNAVAILABLE`，无法获得或安全重建内容指纹返回 `CONVERTER_FINGERPRINT_INVALID`，均不得 skip 或提交新转换结果。

`converted_at` 只在真正运行 Marker 并成功提升输出时更新。`metadata_refreshed_at` 只在 metadata-only refresh 成功时更新。

Marker runtime 基线固定为 `marker-pdf==1.10.2`，并把生产代码直接 import 的 `huggingface-hub` 与 `Pillow` 声明为直接依赖。发布前 compatibility probe 必须实际验证 `PdfConverter` 构造参数、`ConfigParser` 使用字段、output_dir、`create_model_dict()` artifact 结构、config 的 `_name_or_path`/`_commit_hash` 和真实文件位置；若 probe 与实现假设不一致，先修订本文档并重新批准，不在 adapter 中猜测。

Marker identity 只能来自实际加载 runtime。fake converter 通过独立 runtime descriptor factory 提供测试 identity，不伪装真实 artifact。流水线只保证自己显式创建的转换 workfiles 位于 `<system-temp>/literature-pipeline/<run-id>/<item-key>/marker/`；第三方模型缓存遵循 Marker/Hugging Face 官方机制，不承诺无法验证的全部临时文件都可重定向。

## 11. Frontmatter（OUTPUT-3）

`generated/article.md` 使用以下稳定的最小 frontmatter schema：

```yaml
---
title: "Foaming Behavior of Metallurgical Slags"
authors:
  - "Author A"
  - "Author B"
year: 2024
publication: "Metallurgical Journal"
doi: "10.1234/example.2024.001"

zotero_item_key: "ABCD2345"
zotero_attachment_key: "EFGH6789"
zotero_uri: "zotero://select/library/items/ABCD2345"

source_sha256: "..."
zotero_collection_keys:
  - "CLLC2345"
zotero_collections:
  - "炼钢/泡沫渣"

converted_at: "2026-07-10T11:00:00Z"
metadata_refreshed_at: "2026-07-10T12:00:00Z"
---
```

必填字段为 `title`、`authors`、`zotero_item_key`、`zotero_attachment_key`、`zotero_uri`、`source_sha256` 和 `converted_at`。条件字段为 `year`、`publication`、`doi`、`zotero_collection_keys`、`zotero_collections` 和 `metadata_refreshed_at`。缺失的条件字段统一省略，不混用空字符串和 `null`。

序列化规则：

- 使用成熟 YAML 库读写，不手工拼接 YAML。
- `authors`、`zotero_collection_keys` 和 `zotero_collections` 始终使用数组，包括零个或一个元素。
- 日期使用 ISO 8601 UTC。
- 字段按示例分组和顺序稳定输出。
- 冒号、引号、换行、中文及其他特殊字符交给 YAML 库转义。
- DOI 去除无意义首尾空白并保留语义文本，不擅自改写内容。
- 文件编码固定为 UTF-8，输入 CRLF/CR 先规范化为 LF。
- `serialize_frontmatter()` 的返回值以 `---\n` 结束，末尾恰好一个 LF，不包含 body 分隔空行。
- article assembler 固定执行 `article_bytes = frontmatter_bytes + b"\n" + body_bytes`；普通 body 前形成 `---\n\n`，空 body 仍保留分隔 LF；body 自己拥有的 leading LF 不得吞掉或折叠。

`metadata.fingerprint` 至少覆盖 title、authors、year、publication、doi、collection keys 和 collection paths 的规范化序列。可选扩展字段 `citekey`、`tags`、`volume`、`issue`、`pages`、`abstract` 和 `url` 不阻塞 Phase 1；一旦写入 frontmatter，也必须纳入 fingerprint。

frontmatter 不保存 Zotero 数据库绝对路径、PDF 绝对路径、Python 环境路径或 Marker 临时目录。

## 12. 严格增量转换规则（OUTPUT-4）

准备返回 skip 前必须执行：

1. 读取并验证 manifest。
2. 重新解析当前 selected attachment。
3. 重新计算当前 PDF SHA-256。
4. 比较 attachment identity、source hash 和完整 `converter.fingerprint_sha256`。
5. 验证 `article.md`、frontmatter 和全部被引用资源。

决策表：

| 条件 | 行为 |
| --- | --- |
| `--force` | 完整重转 |
| PDF hash、attachment identity 或 converter fingerprint 任一部分改变 | 完整重转 |
| 仅标题、作者、年份、DOI、collection 等元数据改变 | metadata-only refresh |
| article、manifest 或引用资源缺失/无效 | 完整重转或显式修复 |
| manifest schema 可迁移 | 迁移后重新判断 |
| 全部指纹一致且输出完整 | `item_skipped` |

文件大小和 `mtime_ns` 只用于诊断，不能替代 skip 前的 SHA-256。因此，相同 size、相同 mtime、内容不同的 PDF 也会触发重转。

Marker package version、模型 identity/缓存内容指纹、conversion options、Markdown normalizer、asset normalizer、frontmatter schema 或 output schema 任一变化都必须完整重转。仅 metadata fingerprint 变化且正文与其他验证均通过时仍执行 metadata-only refresh。

## 13. 本机全局写锁（LOCK-1）

锁位于系统应用状态目录，并按规范化 Vault 真实路径的 SHA-256 区分：

```text
<系统应用状态目录>/literature-pipeline/locks/<vault-hash>.lock
```

示例系统根目录：

```text
Windows：%LOCALAPPDATA%/literature-pipeline
macOS：~/Library/Application Support/literature-pipeline
Linux：~/.local/state/literature-pipeline
```

所有写任务必须先获取锁：

- `convert`
- `convert-batch`
- `refresh-metadata`
- `init-notes`
- `verify --repair`
- `clean-temp`

锁通过 `O_CREAT | O_EXCL` 或等价的原子目录创建实现，同一 Vault 同时只允许一个写任务。锁内容：

```json
{
  "schema_version": 1,
  "run_id": "uuid",
  "pid": 12345,
  "process_started_at": "2026-07-10T11:00:00Z",
  "lock_created_at": "2026-07-10T11:00:01Z",
  "command": "convert-batch"
}
```

锁身份统一表示为 `ProcessIdentity(pid, started_at)`。PID 存在且当前进程启动时间与 `process_started_at` 匹配时，锁才有效；PID 相同但启动时间不同表示 PID 已复用，锁视为残留。如果当前平台无法可靠获取进程启动时间，报告 `PROCESS_IDENTITY_UNAVAILABLE`，将锁状态标为不确定并禁止自动删除。不得仅凭文件年龄删除锁。

正常结束、失败和优雅终止都必须在 `finally` 中调用同一个 `SimpleWriteLock.release(expected_identity)`，不得直接执行 `lock_path.unlink()`。`expected_identity` 至少包含 `run_id`、`pid` 和 `process_started_at`。释放流程为：

1. 读取锁文件并验证 JSON；损坏时返回 `LOCK_METADATA_INVALID`，不删除。
2. 比较当前锁的 `run_id`、`pid` 和 `process_started_at`，平台可用时同时比较获取锁时记录的文件身份。
3. 全部匹配才删除锁；任何字段或文件身份不匹配时返回 `LOCK_OWNERSHIP_MISMATCH`，不删除。
4. 锁已不存在时记录 `LOCK_ALREADY_MISSING` warning，不重建锁，也不删除其他文件。
5. 正常、失败和异常路径均传播或记录该结构化释放结果。若所有权不匹配，命令在释放后以 `run_failed` 结束；已经提交的 generated 和已发出的 item 终态不回滚或改写。

残留锁由独立入口清理：

```text
literature-pipeline doctor --vault <path> --clear-stale-lock
```

安全清理流程：

1. 根据 Vault real path hash 定位锁并读取锁 JSON、文件身份、`run_id` 和 PID。
2. 锁 JSON 无法验证时返回 `LOCK_METADATA_INVALID`，不删除。
3. PID 与进程启动时间均匹配时返回 `WRITE_TASK_ALREADY_RUNNING`，不删除。
4. PID 不存在或启动时间不匹配时，在删除前重新读取锁及文件身份。
5. 只有第二次读取的文件身份、`run_id`、PID 和 `process_started_at` 与首次完全一致时才删除。
6. 锁发生变化时返回 `LOCK_CHANGED_DURING_CLEANUP`，避免旧进程删除新任务的锁。
7. 删除成功返回结构化结果 `STALE_WRITE_LOCK_CLEARED`；删除失败返回 `LOCK_CLEAR_FAILED`。

`doctor --clear-stale-lock` 不获取被清理的写锁，也不修改 Vault 文献内容。普通 `clean-temp` 不绕过活动锁；它必须成功获取全局写锁后才能清理临时目录。

当前设计不支持两个 Obsidian 窗口、插件与终端或两台设备同时对同一 Vault 写入；第二个本机写任务返回 `WRITE_TASK_ALREADY_RUNNING`。

## 14. 事务日志与崩溃恢复（TXN-3）

每次修改某篇文献的 `generated/` 时维护：

```text
<item>/.transaction.json
```

示例：

```json
{
  "schema_version": 2,
  "run_id": "uuid",
  "operation": "full_conversion",
  "state": "promotion_pending",
  "had_previous_generated": true,
  "staging_dir": ".staging-uuid",
  "backup_dir": ".backup-uuid",
  "started_at": "2026-07-10T11:00:00Z",
  "updated_at": "2026-07-10T11:02:00Z"
}
```

允许状态：

```text
staging_created
staging_validated
backup_move_pending
backup_moved
promotion_pending
promoted
backup_cleanup_pending
completed
rollback_pending
rollback_completed
rollback_failed
```

首次转换的 journal 必须明确写入：

```json
{
  "had_previous_generated": false,
  "backup_dir": null
}
```

`operation` 使用 `full_conversion` 或 `metadata_refresh`，每次状态改变都同步更新 `updated_at`。

### 14.1 Journal 原子更新

每次状态更新都构造完整 journal 对象并执行：

1. 写入同目录 `.transaction.json.tmp`。
2. flush Python 和文件缓冲区。
3. 至少对 tmp 文件执行 `fsync`。
4. 使用 `os.replace()` 把 tmp 原子替换为 `.transaction.json`。
5. 平台支持且需要更强持久性时，对父目录执行 `fsync`。
6. 替换失败时保留旧正式 journal，并返回 `TRANSACTION_JOURNAL_WRITE_FAILED`。
7. 安全清理不属于活动事务的 tmp 残留。

禁止原地修改正式 journal。`schema_version` 必填，`run_id` 在整个事务中不可改变，每次写入刷新 `updated_at`。tmp 截断或无法解析不得影响旧正式 journal；正式 journal 无法解析返回 `TRANSACTION_JOURNAL_INVALID`。

### 14.2 恢复规则

写任务获取全局锁后、开始新事务前按 journal 和实际目录共同判断：

- `staging_created`：若 staging 存在，验证它是 journal 唯一登记且 containment 安全的目录后删除未验证 staging，旧 generated 保留，再安全保留/归档 journal evidence；若 staging 不存在且 generated/backup 未发生变化，把失败 journal 原子重命名为 recovery evidence 后允许重新开始。不得无证据地把“journal 有、staging 无”当成无事务。
- `staging_validated`：保留旧 generated；删除 staging 和 journal，然后重新转换。首次转换也不自动提升崩溃前的 staging。
- `backup_move_pending`：generated 存在且 backup 不存在表示移动尚未发生，保留 generated 并清理 staging/journal；generated 不存在且 backup 存在表示移动已发生，执行 `backup -> generated` 后清理并重转；generated 与 backup 同时存在则返回 `TRANSACTION_STATE_MISMATCH`。
- `backup_moved`：预期 generated 不存在、backup 和 staging 存在；优先 `backup -> generated`，删除 staging 和 journal，再重新转换。任何其他组合返回状态不匹配。
- `promotion_pending`：generated 不存在且 staging 存在表示提升未发生，有 backup 则恢复 backup，首次转换则删除 staging；generated 存在且 staging 不存在表示提升已完成，验证后进入 `promoted` 恢复逻辑；generated 和 staging 同时存在视为提升未完整完成，已有旧输出时恢复 backup，首次转换时删除无效 generated/staging，再重新转换。
- `promoted` 且 generated、backup 均存在：验证 generated；有效则写 `backup_cleanup_pending` 后删除 backup 并完成；无效则写 `rollback_pending` 后恢复 backup。
- `promoted` 且 generated 存在、backup 不存在：首次转换验证成功则完成，失败则删除无效 generated 并重转；已有结果重转验证成功则视为 backup 已清理并完成，失败则返回 `TRANSACTION_RECOVERY_REQUIRED`。
- `backup_cleanup_pending`：generated 有效且 backup 存在时删除 backup 并完成；backup 不存在则视为已清理并完成；generated 无效时有 backup 则 rollback，无 backup 则要求人工恢复。
- `rollback_pending`：存在唯一匹配 backup 时恢复并验证，成功写 `rollback_completed`；不存在 backup 或恢复失败时写 `rollback_failed`。
- `rollback_completed`：验证恢复后的 generated，清理已知 staging 和 journal，返回 `RECOVERED_PREVIOUS_OUTPUT` warning，后续可重新转换。
- `completed`：`completed` 只表示上次事务流程已走完，不代表 generated 永远可信。恢复时仍验证 generated；验证成功才删除 journal，并清理与 journal 唯一匹配且已确认安全的 staging/backup/tmp 残留。验证失败时不得删除、改写或迁移 journal，不得更新 manifest hash 接受当前输出，也不得清理任何恢复证据。若源 PDF 可访问、事务目录不存在或状态可唯一安全判断，则把旧 journal 原子重命名为 `.transaction.completed-invalid-<old-run-id>.json`，新完整转换的 journal 通过可选 `recovery_evidence` 字段引用它；只有新转换完成、generated 再验证成功后才删除该诊断 journal。若新转换失败，诊断 journal 与新事务现场都保留。若存在唯一匹配 backup，Phase 1 不自动覆盖，返回 `TRANSACTION_RECOVERY_REQUIRED`；若源 PDF 不可访问或状态不确定，同样返回 `TRANSACTION_RECOVERY_REQUIRED`。诊断结果使用 `COMPLETED_OUTPUT_INVALID` 指明直接原因。
- `rollback_failed`：不覆盖或删除 generated、backup、staging、tmp 或 journal，不开始新写事务，返回 `TRANSACTION_RECOVERY_REQUIRED`。

以下情况不进行猜测：journal 无法解析、journal `run_id` 与目录不匹配、存在多个 backup、存在多个 staging、目录名与 journal 不一致或状态组合未定义。此时返回 `TRANSACTION_JOURNAL_INVALID` 或 `TRANSACTION_STATE_MISMATCH`，并统一要求人工恢复。

恢复原则是：能恢复旧 generated 时优先恢复旧结果并重新转换，而不是继续未完成的新 promotion。恢复策略只解决单机进程中断，不推断网络同步冲突或远程设备状态。

## 15. 完整转换事务（TXN-4）

共同步骤：获取全局写锁并执行两阶段恢复检查；解析 attachment 并生成唯一 SourceSnapshot；获取 converter identity；Marker 输出到受控系统 workdir；OutputBuilder 在内存中规范化 Markdown、图片、frontmatter 并生成 PreparedOutput；只有准备写 Vault 时才调用 TransactionManager.begin 创建带 `had_previous_generated` 的 journal/handle；VaultExporter 使用完整 handle 写 staging；GeneratedOutputValidator 验证后标记 staging_validated。Marker 或 OutputBuilder 失败不创建 item root、journal 或 staging。

首次转换（`had_previous_generated=false`）：

1. journal 从 `staging_created` 更新为 `staging_validated`。
2. 不创建 backup，也不进入 backup 相关状态。
3. 写入 `promotion_pending`，将 staging 提升为 `generated/`，再写入 `promoted`。
4. 再次验证 generated，写入 `completed` 并删除 journal。
5. 如果 `notes.md` 不存在，按首次导入规则创建。
6. promotion 失败时删除或保留 staging 供诊断；由于没有旧 generated，不执行 rollback。

已有结果重转（`had_previous_generated=true`）：

1. journal 从 `staging_created` 更新为 `staging_validated`。
2. 写入 `backup_move_pending`，将旧 `generated/` 改名为 `.backup-<run-id>/`，再写入 `backup_moved`。
3. 写入 `promotion_pending`，将 staging 提升为 `generated/`，再写入 `promoted`。
4. 验证新 generated；成功后写入 `backup_cleanup_pending`，删除 backup，再写入 `completed` 并删除 journal。
5. 验证或提升失败时写入 `rollback_pending`，恢复并验证 backup；成功写 `rollback_completed` 后清理 journal，失败保留现场并写 `rollback_failed`。

两个分支最后都在 `finally` 中释放全局锁。

该机制提供事务式、可恢复的目录更新，但不宣称所有文件系统上完全原子。旧成功输出在 Marker 或 staging 失败时保持不变，`notes.md` 和 `derived/` 不参与替换。

## 16. Metadata-only refresh 事务（TXN-5）

1. 获取全局写锁并完成恢复检查。
2. 读取并验证现有 `generated/`。
3. 如果不存在有效 `generated/`：显式 `refresh-metadata` 返回 `GENERATED_OUTPUT_NOT_FOUND`；由 `ConversionOrchestrator` 自动决策时改为 full conversion。
4. 在内存中准备 metadata PreparedOutput，解析现有 article 的 frontmatter 边界，原样读取 YAML 结束分隔符之后的 Markdown body bytes，并复制 assets；准备完成后才 begin transaction 和创建 staging。
5. 只使用 YAML 库重建 frontmatter；不重新格式化 Marker 正文、不修改正文尾部换行，并遵循 OUTPUT-3 的精确 LF/assembler 契约。
6. 重新计算 body SHA-256，并要求 refresh 前后 `body_sha256` 完全一致；不一致返回 `METADATA_REFRESH_BODY_CHANGED`。
7. 更新 manifest 的 metadata、collection 信息、`article_sha256`、`body_sha256` 和 `metadata_refreshed_at`，保持 `converted_at` 不变。
8. frontmatter 无法可靠解析时返回 `FRONTMATTER_PARSE_FAILED`；自动决策可转为 full conversion，显式 refresh 不静默重转。
9. 验证 staging。
10. 使用与已有结果重转相同的 journal、backup、promotion 和 rollback 切换整个 `generated/`。
11. 不运行 Marker，不修改 `notes.md` 或 `derived/`。
12. 释放全局锁。

## 17. CLI 契约（PROTO-3）

查询命令输出一个 JSON 对象：

```text
literature-pipeline list-items
  [--query <text>]
  [--collection-key <key>]
  [--has-convertible-pdf]
  [--limit 50]
  [--cursor <cursor>]

literature-pipeline inspect-item --item-key <key>
literature-pipeline doctor
  --vault <path> [--full] [--allow-model-download] [--rehash-models] [--clear-stale-lock]
```

写入或长任务输出 JSON Lines：

```text
literature-pipeline convert
  --item-key <key> --vault <path> [--attachment-key <key>] [--force]

literature-pipeline convert-batch
  --request-file <batch.json> --vault <path> [--force]

literature-pipeline refresh-metadata
  --request-file <batch.json> --vault <path>

literature-pipeline init-notes
  --item-key <key> --vault <path>

literature-pipeline verify
  [--item-key <key>] [--all] --vault <path> [--repair]

literature-pipeline clean-temp --vault <path>
```

批量请求：

```json
{
  "schema_version": 1,
  "items": [
    {"item_key": "ABCD2345", "attachment_key": "EFGH6789"},
    {"item_key": "IJKL2345"}
  ]
}
```

Phase 1 不提供 group library、linked attachment、catalog、capabilities 或分布式锁参数。

`--allow-model-download` 和 `--rehash-models` 只有与 `--full` 同时使用才有效，否则返回 `INVALID_REQUEST`。

`list-items` 使用 keyset pagination，固定排序为 `dateModified DESC, item_key ASC`。cursor 包含版本、最后一项的 `date_modified` 和 `item_key`，使用 URL-safe base64 编码：

```json
{
  "cursor_version": 1,
  "date_modified": "2026-07-10T11:00:00Z",
  "item_key": "ABCD2345"
}
```

下一页条件必须与 SQL 排序严格一致：`dateModified < cursor.date_modified`，或时间相等且 `item_key > cursor.item_key`。cursor 版本、编码或字段无效时返回 `INVALID_CURSOR`。分页期间 Zotero 数据变化允许影响新修改条目的页位置，但稳定 tie-breaker 不得因相同 `dateModified` 产生明显重复或遗漏。

## 18. JSON 与 JSON Lines 协议（PROTO-4）

查询命令在 stdout 输出一个带 `protocol_version` 的 JSON 对象，不增加 `result` wrapper：ListItemsResponse 顶层为 `protocol_version/items/next_cursor`，InspectItemResponse 顶层为 `protocol_version/item_key/pdf_candidates`，DoctorResponse 顶层为 `protocol_version/ok/checks`。Doctor 某项检查不通过写入 checks 并设置 ok=false，不增加 `DoctorResponse.error`；查询无法执行时输出 `protocol_version/error` 的 QueryErrorResponse。长任务 stdout 每行只能输出一个 JSONL 协议事件；stderr 承载人类可读日志和 Marker 第三方输出。

### 18.1 protocol v1 严格字段 schema

以下对象均为 strict schema：列出的字段全部必填（明确标为 nullable 的字段仍必须出现），禁止额外字段；数组可以为空。`protocol_version` 固定为整数 `1`。共享类型 `ZoteroKey` 是严格匹配 `^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$` 的字符串；所有公开 `item_key`、`attachment_item_key` 和 `attachment_key` 字段（包括 cursor、事件和 batch request 中的字段）都必须使用该类型。

共享类型 `WireTimestamp` 的 wire grammar 精确固定为 UTC RFC 3339 `YYYY-MM-DDTHH:MM:SSZ`：词法正则为 `^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\dZ$`，只允许末尾 `Z`，不允许 offset 形式或小数秒，并且正则匹配后还必须验证日历日期真实有效。Python/Pydantic 输入必须是 aware `datetime`，拒绝 naive `datetime`；序列化前统一转换为 UTC，按秒输出并以 `Z` 结尾。TypeScript/Zod 必须使用相同正则并增加真实日历/时间 refinement，不能只接受宽松 ISO 字符串。

| 模型 | 字段 |
| --- | --- |
| `ListItemsResponse` | `protocol_version: 1`；`items: ListItem[]`；`next_cursor: string \| null` |
| `ListItem` | `item_key: ZoteroKey`；`title: string \| null`；`creators: string[]`；`year: string \| null`；`date_modified: WireTimestamp`；`has_convertible_pdf: boolean`。该 boolean 只代表存在可转换 stored PDF |
| `InspectItemResponse` | `protocol_version: 1`；`item_key: ZoteroKey`；`pdf_candidates: PdfCandidate[]` |
| `PdfCandidate` | `attachment_item_key: ZoteroKey`；`title: string \| null`；`filename: string \| null`；`attachment_kind: "stored" \| "linked"`；`selected_by_default: boolean`；`selection_reason: string \| null`。linked candidate 可以显示，但 `selected_by_default` 必须为 `false` |
| `DoctorResponse` | `protocol_version: 1`；`ok: boolean`；`checks: DoctorCheck[]`。检查失败只令 `ok=false` 并写入 `checks`，本模型没有 `error` 字段；必须满足 `ok == all(check.ok for check in checks)`，因此空 `checks` 时 `ok` 必须为 `true`，Python/Pydantic 与 TypeScript/Zod 都必须验证该不变量 |
| `DoctorCheck` | `name: string`；`ok: boolean`；`code: ErrorCode \| null`；`message: string`；`suggestion: string \| null` |
| `QueryErrorResponse` | `protocol_version: 1`；`error: ErrorProblem` |
| `ErrorProblem` | `code: ErrorCode`；`message: string`；`suggestion: string`；`retryable: boolean` |
| `WarningProblem` | `code: WarningCode`；`message: string`；`suggestion: string`；`retryable: boolean`。wire 中 `retryable` 始终必填；Python model 默认值为 `false`，但协议序列化不得 exclude defaults，TypeScript/Zod 仍要求显式 boolean |

每个 JSONL event 都先包含 `protocol_version: 1`、`run_id: string`、`sequence: positive integer`、`event: event literal` 和 `timestamp: WireTimestamp`。在同一流中 `run_id` 固定，`sequence` 从 1 连续严格递增。七种 event 的其余字段固定如下：

| event | 其余字段 |
| --- | --- |
| `run_started` | 无 |
| `item_started` | `item: {item_key: ZoteroKey}` |
| `item_succeeded` | `item: {item_key: ZoteroKey}`；`warnings: WarningProblem[]` |
| `item_skipped` | `item: {item_key: ZoteroKey}`；`reason: string`；`warnings: WarningProblem[]` |
| `item_failed` | `item: {item_key: ZoteroKey}`；`error: ErrorProblem` |
| `run_completed`（item） | 严格模型 `ItemRunCompleted`：`result_kind: "item_summary"`；`summary: ItemRunSummary`；`details` 必须不存在，不能为 `null` |
| `run_completed`（clean-temp） | 严格模型 `CleanTempRunCompleted`：`result_kind: "clean_temp_summary"`；`summary: CleanTempSummary`；`details: CleanTempDetails` 必填 |
| `run_failed` | `error: ErrorProblem` |

`run_completed` wire schema 是以 `result_kind` 为 discriminator 的 `ItemRunCompleted | CleanTempRunCompleted` strict union，不定义带 nullable/optional `details` 的通用 `RunCompleted` 模型。`ItemRunSummary` 固定字段为 `total/succeeded/succeeded_with_warnings/skipped/skipped_with_warnings/failed: non-negative integer`，后五项之和必须等于 `total`。`CleanTempSummary` 固定字段为 `deleted_count/skipped_active_count/skipped_uncertain_count/failed_count: non-negative integer`。`CleanTempDetails` 固定字段为 `deleted/skipped_active/skipped_uncertain: string[]` 和 `errors: ErrorProblem[]`；详情数组允许因输出大小而截断，summary 计数不随截断改变。

batch request 不是 protocol response，唯一 strict schema 为 `schema_version: 1` 和 `items: BatchRequestItem[]`；`BatchRequestItem` 必须包含 `item_key: ZoteroKey`，只允许增加可选的 `attachment_key: ZoteroKey`，不得增加其他字段。

`protocol_version` 固定为 `1`。2026-07-13 人工批准记录见 0.1；Task 1 开始实现后，任何不兼容的公开协议变更都必须引入显式版本迁移，不得原地改写 protocol v1 语义。

Phase 1 事件：

```text
run_started
item_started
item_succeeded
item_skipped
item_failed
run_completed
run_failed
```

事件示例：

```json
{
  "protocol_version": 1,
  "run_id": "uuid",
  "sequence": 4,
  "event": "item_succeeded",
  "timestamp": "2026-07-10T11:00:00Z",
  "item": {"item_key": "ABCD2345"},
  "warnings": []
}
```

每个 `item_succeeded` 和 `item_skipped` 都必须包含 `warnings` 数组，无 warning 时为空数组。`item_skipped` 还必须包含稳定的 `reason`，例如 `fingerprints_match`。非阻塞 warning 使用 `{code, message, suggestion, retryable}` 结构，包括 `NOTES_INITIALIZATION_FAILED`、`BACKUP_CLEANUP_PENDING`、`LOG_WRITE_WARNING`、`EXTERNAL_ASSET_REFERENCE`、`ORPHAN_ASSET_FOUND`、`RECOVERED_PREVIOUS_OUTPUT`、`PDF_METADATA_MISMATCH` 和 `LOCK_ALREADY_MISSING`。

```json
{
  "protocol_version": 1,
  "run_id": "uuid",
  "sequence": 5,
  "event": "item_skipped",
  "timestamp": "2026-07-10T11:00:01Z",
  "item": {"item_key": "ABCD2345"},
  "reason": "fingerprints_match",
  "warnings": []
}
```

Marker 转换失败、staging 验证失败、manifest 无法提交、promotion/rollback 失败、asset 路径不安全、source hash 无法验证或 journal 一致性无法保证必须使用 `item_failed`，不能降级为 warning。generated 已成功提交后的 notes 初始化失败、非必要 backup 清理待处理、日志写入失败、外部图片和 orphan asset 可以保留成功终态并附 warning。

每个已开始 item 在 CLI 正常运行期间只产生一个 `item_succeeded`、`item_skipped` 或 `item_failed`。命令初始化、锁获取、锁释放所有权失败或事务恢复等无法归属单篇文献的失败使用 `run_failed`。

普通 item 长任务的 run_completed 固定 `result_kind="item_summary"`，summary 使用五个互斥计数：`succeeded` 表示转换成功且无 warning，`succeeded_with_warnings` 表示转换成功且有 warning，`skipped` 表示跳过且无 warning，`skipped_with_warnings` 表示跳过且有 warning，`failed` 表示失败。五项相加必须等于 `total`，同一 item 只能进入一项，并且 item summary 禁止 details。`clean-temp` 固定 `result_kind="clean_temp_summary"`，使用 deleted/skipped_active/skipped_uncertain/failed 四类计数并要求 details。插件用 item 事件中的 `warnings` 展示具体警告，不从 summary 反推警告内容。

CLI 进程异常退出或被强制终止时，插件依据退出码和最后有效 sequence 结束 UI 的 running 状态，并提示运行 `doctor` 或 `verify`；不得伪造 CLI 已输出的 JSONL 终态。

## 19. 运行、配置与日志（OPS-1）

插件配置：

- Zotero SQLite path。
- Zotero data directory。
- Python executable path。
- CLI executable path。
- 可选 Conda executable 和环境名 `literature_database`。
- Vault 输出根目录，默认 `文献库`。
- Marker conversion options。
- 是否允许 HTTP/HTTPS 外部图片，Phase 1 默认允许但产生完整性 warning。
- 日志级别、轮换大小和保留天数。

进程使用“可执行文件 + 参数数组”启动，默认禁用 shell，不拼接命令字符串。路径必须规范化并支持 Windows 空格和中文。启动优先级为直接 CLI、指定 Python、`conda run -n literature_database ...`；不依赖 `conda activate`。

默认日志目录：

```text
Windows：%LOCALAPPDATA%/literature-pipeline/logs
macOS：~/Library/Logs/literature-pipeline
Linux：~/.local/state/literature-pipeline/logs
```

日志必须轮换并限制保留时间，支持路径脱敏。只有用户显式导出时才生成诊断包。

## 20. Doctor 与 Verify（OPS-2）

基础模式：

```text
literature-pipeline doctor --vault <path>
```

基础模式不得加载或下载 Marker 模型，只检查：

- 桌面操作系统和 Python/CLI/协议版本。
- Conda 环境（如使用）。
- Marker 是否可导入。
- Zotero 数据库只读访问、schema mapping 和 data directory。
- Vault 和输出根目录写权限。
- 磁盘空间、中文/空格路径和真实路径包含关系。
- 本机全局锁及残留 PID。
- transaction journal、staging 和 backup 残留。
- 系统日志目录可写性。

完整模式：

```text
literature-pipeline doctor --vault <path> --full
```

完整模式先检查 Marker 模型是否已存在。模型存在时加载模型、检查完整性、设备和内存状态，并可转换内置小型 fixture PDF。模型不存在时不得下载、不得通过 stdin 交互等待，直接返回 `MARKER_MODEL_DOWNLOAD_REQUIRED`。

默认 `doctor --full` 使用与转换命令相同的持久化模型指纹缓存规则，不强制读取全部权重。需要排查模型缓存或确认所有权重内容时，用户可显式运行：

```text
literature-pipeline doctor --vault <path> --full --rehash-models
```

`--rehash-models` 忽略已有指纹缓存，完整读取并 SHA-256 所有实际加载的模型文件，验证成功后原子更新缓存；它不下载模型。该参数没有 `--full` 时返回 `INVALID_REQUEST`。

只有插件先向用户展示确认 UI，再重新调用以下命令时才允许下载：

```text
literature-pipeline doctor --vault <path> --full --allow-model-download
```

下载状态包含在单个结构化 JSON 结果中；失败返回 `MARKER_MODEL_DOWNLOAD_FAILED`。默认 doctor 和未授权的 `--full` 都不得隐式联网或长时间等待。若未来需要实时下载进度，再单独设计 `--stream`，不阻塞 Phase 1。

残留锁通过 `doctor --clear-stale-lock` 按第 13 节的双重读取规则清理，不修改 Vault 文献。

`verify` 检查 manifest、源 PDF hash、article/body hash、YAML、图片引用、临时路径泄漏和 Vault containment。默认只读。

`verify --repair` 获取全局写锁后允许：执行确定性的 transaction recovery，清理已确认安全且不属于活动事务的 staging/backup/tmp，迁移兼容且正文验证通过的 manifest schema，在 body hash 一致时执行 metadata-only refresh，以及在 article/assets 缺失、不安全或 hash 不一致时从已确认的源 PDF 完整重转。它可以重新计算 article/body hash 用于比较和报告，但实际 hash 与 manifest 不一致时不得仅修改 manifest 来接受当前正文。

修复决策固定如下：

| 情况 | `verify --repair` 行为 |
| --- | --- |
| manifest schema 可安全迁移且 article/body 验证通过 | 迁移 manifest 后重新验证 |
| frontmatter 元数据过期且 body hash 一致 | metadata-only refresh |
| `article_sha256` 不一致但 body hash 一致，且差异可完全归因于可解析 frontmatter | metadata-only refresh；否则完整重转 |
| `article_sha256` 或 `body_sha256` 不一致 | 源 PDF 可访问且事务状态明确时完整重转，不直接更新 manifest hash |
| asset 缺失或引用不安全 | 可安全重转时完整重转，否则报告失败 |
| 源 PDF 无法访问 | 返回 `SOURCE_UNAVAILABLE_FOR_REPAIR`，只报告且不更新 hash |
| transaction 状态不确定 | 只报告，不修改 |
| 用户希望保留手动修改 | Phase 1 不支持自动采纳 |

未来如需采纳手动修改，必须另行设计带显式风险确认的 `adopt-generated` 或 `verify --adopt-current-output`；不属于 Phase 1。

`verify --repair` 禁止：把当前 article/body hash 直接写入 manifest 以认证未知正文，修改 `notes.md` 或 `derived/`，猜测多个 backup 中哪个正确，绕过损坏 journal，删除 `rollback_failed` 现场，在源 PDF 不可访问时认证当前 generated，自动选择来源不明的 PDF，允许路径逃逸 Vault，或修复 Zotero SQLite。无法确定时只报告，不修改。

Phase 1 规范化输出目标是标准 Markdown 图片语法 `![alt](assets/image.png)`，并兼容读取 HTML `<img src="assets/image.png">`。如果 Marker 产生 Obsidian embed `![[assets/image.png]]`，规范化阶段将其转换为标准 Markdown，不把 embed 作为 canonical 输出。`ExternalImagePolicy` 由 Settings 在 composition root 映射并注入 normalizer：ALLOW_WITH_WARNING 保留 HTTP/HTTPS 并产生 `EXTERNAL_ASSET_REFERENCE`，REJECT 对 HTTP/HTTPS 抛 MARKER_OUTPUT_INVALID；策略值必须进入 config hash 和完整 converter fingerprint。

引用解析使用 Markdown AST/parser，并对 HTML 节点使用 HTML parser；禁止用简单正则扫描全文。code block 内的伪图片语法不参与验证。路径先做一次 percent-decoding，将 Windows 反斜杠规范化为 `/`；query-bearing 本地路径必须在移除 query/fragment 前判定为危险。

转换阶段的 normalizer 对 `../x.png`、drive/绝对路径、`file://` 和含 query 的本地 asset 立即抛 `PipelineError(MARKER_OUTPUT_INVALID)`，固定 message 为 `Markdown contains an unsafe local asset reference.`，suggestion 为 `Remove absolute, file://, query-bearing, or escaping asset references.`。`NormalizedMarkdown` 不包含 `unsafe_asset_references` 或任何“危险但继续转换”的字段。

本地 asset 引用验证规则：

1. 引用必须是本地相对路径，并在 real path 解析后位于当前 `generated/assets/`。
2. 拒绝 `../`、绝对路径、`file://`、staging 路径和任何 Vault 外路径。
3. 被引用目标必须存在且是普通可读文件。
4. HTTP/HTTPS 图片按 ExternalImagePolicy 处理；allow 时不作为本地 asset 验证并记录 warning，reject 时转换失败。
5. 未被引用的 orphan assets 记录 warning，不阻塞转换。

GeneratedOutputValidator 的 verify/report-only 只读结果可以包含：

```json
{
  "missing_assets": [],
  "unsafe_asset_references": [],
  "external_asset_references": [],
  "orphan_assets": []
}
```

`missing_assets` 和 `unsafe_asset_references` 阻塞 staging promotion；`unsafe_asset_references` 只属于 GeneratedOutputValidator 对已有文件的 verify/report-only 诊断，不用于转换阶段放行。`external_asset_references` 在 allow policy 下产生 warning，`orphan_assets` 产生 warning；两者必须进入 item terminal。

系统临时目录 owner kind 固定为 `marker_workdir` 和 `diagnostic_workdir`。两类 run root 都原子写 `.owner.json`，字段为 schema_version、run_id、pid、process_started_at、created_at、kind；marker kind 必须关联 lock identity并允许安全 item marker 子目录，diagnostic kind 的 lock identity 为 None且不创建 item marker 子目录。Cleaner 对两类 owner 使用相同的 schema、process identity、real containment、最小年龄和删除前后双读校验，并汇总到同一 CleanTempSummary。

`clean-temp` 在成功获取全局写锁后，只能清理：无有效 journal 关联且 owner 已验证的旧 Marker/diagnostic 工作目录、generated 已验证有效时 `completed` 事务遗留且与 journal 唯一匹配的 staging/backup/tmp，以及超过保留时间且不属于活动任务的临时目录。`completed` 对应 generated 无效时，journal、诊断 journal、staging、backup 和 tmp 全部只报告不删除。残留 write lock 只能由 `doctor --clear-stale-lock` 清理。

`clean-temp` 永远不得删除 `generated/`、`derived/`、`notes.md`、有效 journal 引用的 staging/backup、当前 PID 对应目录、`rollback_failed` 现场或无法判断归属的目录。无法判断时只报告，不删除。它是 JSONL 长任务，终态必须使用标准 `run_completed` 事件，不得输出裸 summary：

```json
{
  "protocol_version": 1,
  "run_id": "uuid",
  "sequence": 8,
  "event": "run_completed",
  "timestamp": "2026-07-10T11:00:00Z",
  "result_kind": "clean_temp_summary",
  "summary": {
    "deleted_count": 3,
    "skipped_active_count": 1,
    "skipped_uncertain_count": 2,
    "failed_count": 0
  },
  "details": {
    "deleted": [],
    "skipped_active": [],
    "skipped_uncertain": [],
    "errors": []
  }
}
```

详情过大时可截断 JSONL 中的数组并保留计数，完整列表写入本机日志。

## 21. 核心错误码（PROTO-5）

```text
ZOTERO_DB_NOT_FOUND
ZOTERO_DB_UNREADABLE
UNSUPPORTED_ZOTERO_SCHEMA
ITEM_NOT_FOUND
MISSING_PDF_ATTACHMENT
PDF_ATTACHMENT_NOT_ACCESSIBLE
UNSUPPORTED_ATTACHMENT_TYPE
INVALID_PDF
MARKER_NOT_AVAILABLE
MARKER_MODEL_LOAD_FAILED
MARKER_CONVERSION_FAILED
MARKER_OUTPUT_INVALID
AMBIGUOUS_ASSET_REFERENCE
VAULT_NOT_ACCESSIBLE
OUTPUT_ROOT_NOT_WRITABLE
PATH_OUTSIDE_VAULT
INSUFFICIENT_DISK_SPACE
TRANSACTION_PROMOTION_FAILED
TRANSACTION_ROLLBACK_FAILED
TRANSACTION_RECOVERY_REQUIRED
WRITE_TASK_ALREADY_RUNNING
LOCK_ACQUISITION_FAILED
INVALID_REQUEST
GENERATED_OUTPUT_NOT_FOUND
STALE_WRITE_LOCK_FOUND
LOCK_METADATA_INVALID
LOCK_CHANGED_DURING_CLEANUP
LOCK_CLEAR_FAILED
LOCK_OWNERSHIP_MISMATCH
INVALID_ATTACHMENT_KEY
INVALID_STORED_ATTACHMENT_PATH
ATTACHMENT_PATH_ESCAPE
PDF_SIGNATURE_INVALID
FRONTMATTER_PARSE_FAILED
METADATA_REFRESH_BODY_CHANGED
TRANSACTION_JOURNAL_INVALID
TRANSACTION_STATE_MISMATCH
TRANSACTION_JOURNAL_WRITE_FAILED
MARKER_MODEL_DOWNLOAD_REQUIRED
MARKER_MODEL_DOWNLOAD_FAILED
PROCESS_IDENTITY_UNAVAILABLE
INVALID_CURSOR
ARTICLE_HASH_MISMATCH
BODY_HASH_MISMATCH
ATTACHMENT_IDENTITY_CHANGED
SOURCE_UNAVAILABLE_FOR_REPAIR
COMPLETED_OUTPUT_INVALID
CONVERTER_FINGERPRINT_INVALID
MODEL_IDENTITY_UNAVAILABLE
INTERNAL_ERROR
```

每个错误包含稳定 code、可读 message、suggestion 和 retryable。单篇失败使用 `item_failed`，命令级失败使用 `run_failed`。

非阻塞 warning code：

```text
NOTES_INITIALIZATION_FAILED
BACKUP_CLEANUP_PENDING
LOG_WRITE_WARNING
EXTERNAL_ASSET_REFERENCE
ORPHAN_ASSET_FOUND
RECOVERED_PREVIOUS_OUTPUT
PDF_METADATA_MISMATCH
LOCK_ALREADY_MISSING
```

## 22. Phase 1 测试矩阵（TEST-1）

### Frontmatter 与 metadata fingerprint

- title、authors、year、publication、doi、collection keys 和 paths 正确写入并参与 fingerprint。
- 缺失 DOI、零/一/多作者均按 schema 序列化。
- 中文、引号、冒号和换行等特殊字符不会破坏 YAML。
- 条件字段缺失时统一省略，字段顺序、UTF-8 和 LF 稳定。
- serializer 末尾恰好一个 LF，assembler 只增加一个分隔 LF；覆盖 Windows CRLF、空 body 和 body-owned leading LF。
- metadata refresh 后 frontmatter 与 Zotero 一致。

### Zotero 与附件

- 个人库文献、元数据和 collection stable key 可读取。
- 数据库缺失、不可读、schema 不支持和 item 不存在。
- stored PDF 正确解析；附件记录缺失、文件丢失和 linked attachment 明确失败。
- 多 PDF 时按确定性规则选择主全文。
- `inspect-item` 返回完整 PDF 候选和默认选择原因。
- `--attachment-key` 能覆盖默认选择；非当前 item 或 linked attachment 明确失败。
- attachment key、`..`、绝对路径、symlink/junction 逃逸被拒绝。
- MIME 缺失/错误或扩展名缺失时，magic bytes 有效的 PDF 仍可使用并产生 `PDF_METADATA_MISMATCH` warning。
- 扩展名正确但 `%PDF-` magic bytes 无效时失败。

### 转换

- 首次转换成功，单项和顺序批量均可运行。
- Marker 失败不覆盖旧结果；批量单项失败后继续。
- Marker 或 OutputBuilder 失败不创建 transaction journal/staging；准备写 Vault 时才 begin。
- `--force` 始终重转；批量内 Marker 模型复用。
- 所有 convert_one 调用显式传入 item workdir；不同 item 目录隔离。
- Marker 1.10.2 compatibility probe 覆盖 PdfConverter 参数、ConfigParser 字段、artifact identity、output_dir 和实际文件位置。

### Manifest 与增量判断

- PDF 未变且输出完整时 skip。
- PDF 内容变化时重转。
- 相同 size、相同 mtime、不同内容时仍重转。
- Marker package version、模型缓存内容指纹或 conversion options 变化时重转。
- Markdown normalizer、asset normalizer、frontmatter schema 或 output schema 版本变化时重转。
- converter 规范化对象使用稳定 JSON 序列化，相同输入始终产生相同 fingerprint，任一参与字段变化都触发完整重转。
- 模型 identity 无法确定或模型缓存指纹无法完整计算时不得 skip 或提交新结果。
- 首次使用或模型指纹缓存缺失时完整哈希模型文件并原子创建缓存。
- 后续 CLI 启动在文件集合和元数据未变时复用缓存，不读取全部权重内容。
- 单个模型文件变化时只重新哈希变化文件，并重算聚合指纹；新增或删除文件使缓存失效。
- 缓存 JSON 损坏、schema 不兼容或聚合值不一致时不信任旧值，安全重建失败则阻止 skip 和转换提交。
- 哈希期间文件元数据发生变化时重试后失败，不缓存下载中或替换中的模型。
- `doctor --full --rehash-models` 忽略缓存执行全量内容校验，相同内容产生相同聚合指纹。
- 只有元数据改变时执行 metadata-only refresh。

### 事务与恢复

- 首次转换无 generated、不创建 backup，并能完成 promotion。
- 首次导入由 TransactionManager 安全创建 item root；非法 item key、`_items` symlink/reparse escape、mkdir/journal/staging 失败及空 root 重用均有测试。
- VaultExporter 只接受完整 TransactionHandle；run_id、operation、journal、item、staging replacement 和 lock mismatch 均被拒绝。
- 首次转换在 promotion 前或后崩溃时按 `had_previous_generated=false` 恢复。
- 已有结果重转创建 backup，新 generated 验证失败时恢复旧结果。
- 分别模拟 `staging_created`、`staging_validated`、`backup_move_pending`、`backup_moved`、`promotion_pending`、`promoted`、`backup_cleanup_pending`、`completed`、`rollback_pending`、`rollback_completed` 和 `rollback_failed`。
- 分别在写 pending 后/文件操作前、文件操作后/applied 写入前崩溃，确认恢复行为确定且优先保护旧 generated。
- 每个状态覆盖 generated/backup 有无以及首次/重转差异。
- journal 损坏、run ID 不匹配、多个 staging/backup 时停止写入且不猜测。
- rollback 失败保留 generated、backup、staging 和 journal 诊断现场。
- tmp 写入中断、JSON 截断、`os.replace` 前后崩溃时，正式 journal 保持最后一个完整状态，tmp 可安全清理。
- `completed` journal 对应 generated 有效时才清理 journal 和匹配残留。
- `completed` journal 对应 article hash 不一致或 asset 缺失时，不更新 manifest hash，不删除 journal 或恢复证据。
- `completed` output 无效且源 PDF 可访问、状态可安全判断时完整重转；源不可访问、存在 backup 或状态不确定时保守返回人工恢复。
- RecoverySourceContext accessible/source 非法组合被模型拒绝；missing、unreadable、signature invalid 真实生成 inaccessible context，unrelated error 不被吞掉，recovery 优先于后续 source 错误。

### 锁

- 连续点击两次转换只有一个写任务成功。
- Obsidian 插件和终端同时启动时只有一个获得锁。
- 不同 Vault 使用不同 vault hash 锁。
- PID 存活时 `doctor --clear-stale-lock` 拒绝清理。
- PID 不存在时残留锁可安全清理，且不修改 Vault 文献。
- 双重读取间 run ID、PID 或文件身份变化时停止删除。
- PID 存在且启动时间一致时锁有效；PID 相同但启动时间不同视为残留。
- 无法取得进程启动时间时保守报告，不自动清理。
- 损坏锁 JSON 返回 `LOCK_METADATA_INVALID`。
- 当前 owner 在正常完成、失败和异常路径通过同一 `release(expected_identity)` 释放锁。
- `run_id`、PID、进程启动时间或文件身份不匹配时返回 `LOCK_OWNERSHIP_MISMATCH`，非 owner 不删除锁。
- 锁已被新任务替换时旧任务不删除新锁；锁已不存在时仅记录 `LOCK_ALREADY_MISSING` warning。

### Metadata body preservation

- refresh 前后 body SHA-256 完全一致。
- frontmatter 更新不会改变正文尾部换行。
- article SHA-256 更新而 `converted_at` 保持不变。
- frontmatter 损坏时显式 refresh 停止，自动决策转为完整转换。
- generated 缺失时显式 refresh 返回 `GENERATED_OUTPUT_NOT_FOUND`。

### Notes

- 首次成功导入创建 notes 模板。
- 强制重转、metadata refresh 和 verify 不修改 notes。
- 用户删除 notes 后普通转换不重建。
- `init-notes` 可显式重新创建。

### Markdown 与路径

- YAML 可解析，安全的相对图片引用存在并位于 `generated/assets/`。
- `../`、drive/绝对路径、`file://` 和 query-bearing 本地引用在 normalizer 转换阶段立即抛 MARKER_OUTPUT_INVALID，不返回可继续的 NormalizedMarkdown。
- HTTP/HTTPS 在 allow policy 下产生 warning，在 reject policy 下失败；orphan asset 产生 warning并进入结构化结果。
- 标准 Markdown、HTML `<img>`、路径空格和 percent-encoding 能由 AST/HTML parser 正确识别。
- code block 中的伪图片语法不被误判；Obsidian embed 被规范化为标准 Markdown。
- 不含临时目录、Python 工作目录或绝对 PDF 路径。
- 中文路径和 Windows 空格路径正常。
- 表格、公式和图片能在 Obsidian 显示。
- real path 验证阻止输出逃逸 Vault。

### 协议

- 查询命令输出单个合法 JSON。
- 长任务 stdout 每行都是合法 JSONL，stderr 不污染 stdout。
- ProtocolOutput 在 Windows/POSIX 均固定 UTF-8 + LF；query document 和每个 event 末尾恰好一个 LF且无 CRLF。
- `run_cli()` 与 console/module subprocess 对缺参、未知参数、非法整数、损坏 request file、PipelineError 和 unexpected exception 输出等价 payload。
- TaskProtocolSession 覆盖 double start、item 无 start、double item/run terminal、terminal 后事件和 `run_started(1) -> item_started(2) -> run_failed(3)`；查询错误不创建 task event，INTERNAL_ERROR 只输出一次。
- `run_failed` 和 `item_failed` 语义明确。
- 每个已开始 item 只有一个 CLI 终态，批量汇总准确。
- `item_succeeded` 和 `item_skipped` 始终含 warnings 数组，无 warning 时为空数组；warning 不把已提交 generated 标记为失败。
- 无 warning、`PDF_METADATA_MISMATCH`、外部图片和 orphan asset 四类 skip 都能产生结构一致的 `item_skipped`。
- notes 初始化、backup 清理、日志、外部图片、orphan asset 和 PDF metadata mismatch 的 warning 正确产生。
- `succeeded`、`succeeded_with_warnings`、`skipped`、`skipped_with_warnings` 和 `failed` 为互斥计数且总和等于 total，并与 item 事件一致。
- 进程异常退出后插件 UI 不会永久停留在 running。
- 插件完整流验证拒绝 run_id 变化、sequence 重复/跳号、首条非 run_started、item lifecycle 冲突、active item 完成和 terminal 后事件。

### Doctor 与 clean-temp

- 默认 doctor 不加载或下载 Marker 模型。
- 模型存在时 `doctor --full` 加载模型并可执行 fixture 转换。
- 模型不存在时 `doctor --full` 返回 download required，不隐式下载或等待 stdin。
- 只有 `--full --allow-model-download` 才下载；下载失败返回稳定错误。
- 默认 `doctor --full` 允许复用有效的持久化模型指纹缓存；`--rehash-models` 强制完整读取所有模型文件并原子更新缓存。
- `--rehash-models` 不隐式下载模型，未与 `--full` 同时使用时返回 `INVALID_REQUEST`。
- doctor 能报告 transaction 残留并安全清除 stale lock。
- `clean-temp` 删除安全的旧 staging/backup 和 Marker 临时目录。
- 活动 journal、活动 PID、`rollback_failed` 和归属不明目录只报告不删除。
- `generated/`、`derived/` 和 `notes.md` 在任何清理场景下都不删除。
- `clean-temp` 所有输出均为 JSONL 事件，summary 位于 `run_completed`，不输出裸 JSON。

### Verify repair

- 可执行确定性 transaction recovery、兼容 manifest migration、metadata refresh 和必要的 full conversion。
- article/body hash 只用于验证和报告，不通过改写 manifest 接受未知正文。
- body hash 不一致时，源 PDF 可访问且事务状态明确则完整重转；源不可访问时只报告且 manifest 不变。
- article hash 不一致但 body hash 一致时，只有差异可完全归因于可解析 frontmatter 才 metadata refresh，否则完整重转。
- 用户手动修改正文后不自动采纳；article/assets 缺失或不安全时只在可确定来源和事务状态下完整重转。
- `notes.md` 和 `derived/` 始终不变。
- 多个 backup、损坏 journal、`rollback_failed` 或来源不明 PDF 只报告不修改。
- 不修复 Zotero SQLite，也不允许任何路径逃逸 Vault。

### Pagination

- 相同 `dateModified` 的多条记录按 item key 稳定排序。
- cursor 版本、URL-safe base64 和字段校验正确，非法输入返回 `INVALID_CURSOR`。
- SQL keyset 条件与 `dateModified DESC, item_key ASC` 一致。
- 分页期间新增或修改记录不会因不稳定 tie-breaker 造成明显重复或遗漏。

## 23. 延后功能

以下功能只有出现真实需求时才重新设计和实现：

- 群组库和任何跨设备文献身份。
- linked attachments 和 Linked Attachment Base Directory。
- 多设备同时写 Vault、分布式锁及网络共享目录支持。
- catalog 缓存和 collection 导航 index。
- CUDA/MPS 自动选择、高级取消和超时恢复。
- capability registry、通用插件发布和完整产品化错误码。
- 每个 asset 的 hash；Phase 1 先校验引用存在性和数量。

## 24. 未来 AI 扩展边界

未来 enrichment 流程只能读取 `generated/article.md` 和 `generated/manifest.json`，只能写入 `derived/`，不得改写 `generated/` 或 `notes.md`。用户可以在 `notes.md` 中链接 generated 和 derived 内容。

## 25. 最终一致性检查（TEST-2）

- [x] 项目明确定位为单用户、单设备、个人 Zotero Library 和单个 Vault。
- [x] canonical 路径只使用 item key，local library ID 不参与目录身份。
- [x] portable identity、群组库和跨设备锁已移出当前范围。
- [x] 写任务使用按 Vault 区分的本机原子全局锁。
- [x] staging、backup、rollback 和轻量 transaction journal 已保留。
- [x] manifest 是转换状态权威来源，catalog 不属于 Phase 1。
- [x] skip 前执行严格 SHA-256。
- [x] metadata refresh 不运行 Marker，并使用相同事务框架。
- [x] `notes.md` 首次创建和后续保护规则明确。
- [x] collection index 不阻塞 Phase 1，collection stable key 仍保存在 manifest。
- [x] Phase 1 只支持 Zotero stored PDF，linked attachments 已延后。
- [x] CLI、组件和错误码已按个人单机范围简化。
- [x] 所有保留能力均有对应测试。
- [x] frontmatter 包含科研文献元数据，使用 YAML 库稳定序列化。
- [x] metadata fingerprint 覆盖所有 Phase 1 frontmatter 来源字段。
- [x] stale write lock 有独立且防竞态的清理入口。
- [x] `clean-temp` 不会被残留锁永久阻塞，也不绕过活动锁。
- [x] 首次转换不创建 backup，重转一定保护旧 generated。
- [x] journal 记录 `had_previous_generated`，每个状态都有确定恢复规则。
- [x] `rollback_failed` 保留现场且不自动覆盖。
- [x] 用户可显式选择当前文献的 stored PDF attachment。
- [x] stored attachment real path 不能逃逸 Zotero storage。
- [x] metadata refresh 后 Markdown body bytes 和 body SHA-256 不变。
- [x] `clean-temp` 永不删除 generated、derived 或 notes。
- [x] 默认 doctor 不加载模型，`--full` 才执行完整运行检查。
- [x] 本地 asset 引用只能安全指向 `generated/assets/`。
- [x] 没有重新引入群组库、catalog、collection index 或多设备复杂度。
- [x] 每个关键文件操作前有 pending 状态，操作后有对应 applied 状态。
- [x] journal 通过 tmp、flush、fsync 和 `os.replace` 更新，失败不破坏旧状态。
- [x] `doctor --full` 不隐式下载模型，下载需要显式 `--allow-model-download`。
- [x] 锁使用 PID 和进程启动时间共同判断身份。
- [x] PDF 候选使用 MIME 或扩展名发现，最终由 magic bytes 确认。
- [x] `item_succeeded` 和 `item_skipped` 始终包含 warnings 数组，非阻塞 warning 不改变非失败终态。
- [x] asset 引用使用 Markdown AST 和 HTML parser，不依赖简单正则。
- [x] `clean-temp` 只输出 JSONL 事件，summary 位于 `run_completed`。
- [x] `verify --repair` 不修改 notes、derived 或 Zotero SQLite，无法确定时只报告。
- [x] `list-items` 使用稳定 keyset pagination 和版本化 cursor。
- [x] Hash 不一致时不会通过改写 manifest 接受当前正文；可安全重转时完整重转，源 PDF 不可访问时只报告。
- [x] converter fingerprint 覆盖 Marker package、模型 identity/缓存内容、conversion options 和全部规范化/output schema 版本。
- [x] 模型内容指纹使用持久化原子缓存，常规 CLI 启动只校验文件集合与元数据，变化时增量重哈希，并提供显式全量校验入口。
- [x] 正常锁释放验证 `run_id`、PID 和进程启动时间，非 owner 无法删除锁。
- [x] `item_succeeded` 与 `item_skipped` 都包含 warnings，五类互斥 summary 计数语义明确。
- [x] `completed` journal 对应 generated 无效时不清理 journal、manifest hash 或恢复证据。
- [x] 五轮 development review 的架构、协议、接口、状态所有权和可执行测试语义已合并；protocol v1 已于 2026-07-13 获人工明确批准并冻结。

## 26. Requirement ID 索引

| 标识 | 规范主题 | 主要章节 |
| --- | --- | --- |
| `SCOPE-1` | 单用户、单设备、个人库定位 | 1 |
| `SCOPE-2` | Phase 1 功能范围 | 2 |
| `SCOPE-3` | 非目标和延后能力 | 3、23、24 |
| `ARCH-1` | 核心架构决策 | 4 |
| `ARCH-2` | 组件边界和依赖方向 | 5 |
| `ARCH-3` | 跨模块规范接口和结果模型 | 5.1 |
| `DATA-1` | item identity 与 Zotero URI | 6 |
| `DATA-2` | Vault 文件布局和所有权 | 7 |
| `DATA-3` | Zotero SQLite 只读访问 | 8 |
| `DATA-4` | stored/linked PDF 候选和 SourceSnapshot | 9 |
| `OUTPUT-1` | 输出组件与事务职责边界 | 5.4 |
| `OUTPUT-2` | Manifest 与 converter fingerprint | 10 |
| `OUTPUT-3` | frontmatter 和 LF byte contract | 11 |
| `OUTPUT-4` | 严格增量决策与 generated 验证 | 12 |
| `LOCK-1` | 本机写锁、身份和 stale cleanup | 13 |
| `TXN-1` | TransactionHandle、item root 与 staging | 5.4 |
| `TXN-2` | recovery source accessibility | 5.5 |
| `TXN-3` | journal 状态与完整恢复矩阵 | 14 |
| `TXN-4` | full conversion 事务 | 15 |
| `TXN-5` | metadata-only 事务 | 16 |
| `PROTO-1` | ProtocolOutput、RunContext、TaskProtocolSession、run_cli | 5.2 |
| `PROTO-2` | 插件完整 JSONL 流状态机 | 5.3 |
| `PROTO-3` | CLI 命令和参数 | 17 |
| `PROTO-4` | 查询 JSON 与长任务 JSONL schema | 18 |
| `PROTO-5` | ErrorProblem、WarningProblem 和稳定错误码 | 21 |
| `OPS-1` | 配置、日志和进程启动 | 19 |
| `OPS-2` | Doctor、Verify、clean-temp 与 temp owner | 20 |
| `TEST-1` | Phase 1 自动测试矩阵 | 22 |
| `TEST-2` | 设计一致性与批准门 | 25 |

Task 0 已把 `docs/protocol-v1-examples/` 中的查询、item task、clean-temp 和 unexpected task failure 示例与 PROTO-1 至 PROTO-5 逐字段对齐，并在 0.1 留下 protocol v1 人工批准记录。此完成状态不表示 Task 1 或任何实现工作已经开始或完成。
