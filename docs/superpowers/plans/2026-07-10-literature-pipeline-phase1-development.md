# 文献转换流水线 Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**状态：有条件批准；完成 Task 0 和剩余实施级接口修订后进入 Phase 1 实现**

**批准条件：五审 P0 已落实到开发计划；设计文档的 protocol v1 尚须按 Task 0 先行冻结并重新批准。**

**Goal:** 在个人单机环境中实现可由 Obsidian 桌面插件调用的 Zotero stored PDF -> Marker -> Markdown 流水线，并满足已批准设计中的事务、锁、增量转换、诊断和 JSON/JSONL 契约。

**Architecture:** Python 包承担全部数据访问、转换决策、文件事务和诊断逻辑，通过 Typer CLI 暴露查询与长任务命令。Obsidian 插件只负责配置、文献选择、进程启动和协议事件展示；Marker 被隔离在延迟加载的 `MarkerAdapter` 中，核心业务通过 Protocol 接口和测试替身验证。

**Tech Stack:** Python 3.11、marker-pdf 1.10.2、Typer、Pydantic v2、PyYAML、markdown-it-py、Beautiful Soup、SQLite、pytest、Ruff、mypy；TypeScript、Obsidian API、Node.js 20、esbuild、Vitest、Zod。

---

## 1. 实施边界与依据

本计划实现 [设计方案](../specs/2026-07-10-literature-pipeline-design.md) 的 Phase 1，不增加 Group Library、linked attachment、catalog、collection index、分布式锁、AI 摘要或知识图谱。

本版已按第四轮评审完成定点修订；linked attachment 仅允许查询展示，仍不进入 Phase 1 转换范围。公开协议必须先执行 Task 0 冻结并重新批准，Task 1 之后不得在没有 migration 的情况下修改 protocol version 1。

外部接口选择依据：

- Marker 官方 Python 用法使用 `PdfConverter`、`create_model_dict()` 和 `text_from_rendered()`；所有直接导入集中在 `conversion/marker_adapter.py`。
- Marker 官方要求 Python 3.10+，本项目固定 Python 3.11，降低不同开发机解释器差异。
- Typer 官方提供 `CliRunner` 测试方式，CLI 测试不得启动真实 Marker。
- Obsidian 插件使用 Node/Electron API 启动本地进程，因此 `manifest.json` 必须设置 `isDesktopOnly: true`。

参考资料：

- Marker: <https://github.com/datalab-to/marker>
- Typer testing: <https://typer.tiangolo.com/tutorial/testing/>
- Pydantic models: <https://docs.pydantic.dev/latest/concepts/models/>
- Obsidian manifest: <https://docs.obsidian.md/Reference/Manifest>
- Obsidian sample plugin: <https://github.com/obsidianmd/obsidian-sample-plugin>

## 2. 环境配置

### 2.1 前置条件

- 已存在 Conda 环境：`literature_database`。
- Zotero 桌面端已经至少同步一篇 stored PDF。
- Obsidian 桌面端已创建测试 Vault。
- 首次 Marker 模型下载需要网络和足够磁盘空间；普通 `doctor` 不触发下载。
- CPU 是验收基线；GPU 只使用 Marker/PyTorch 官方设备检测，不在 Phase 1 自定义 CUDA/MPS 选择逻辑。

### 2.2 Conda 文件

创建 `environment.yml`：

```yaml
name: literature_database
channels:
  - conda-forge
dependencies:
  - python=3.11
  - pip>=24
  - nodejs=20
```

更新现有环境：

```powershell
conda env update -n literature_database -f environment.yml
conda run -n literature_database python -m pip install --upgrade pip
conda run -n literature_database python -m pip install -e ".[dev,marker]"
```

### 2.3 Python 包配置

创建 `pyproject.toml`：

```toml
[build-system]
requires = ["hatchling>=1.27,<2"]
build-backend = "hatchling.build"

[project]
name = "literature-pipeline"
version = "0.1.0"
description = "Local Zotero stored-PDF to Obsidian Markdown pipeline"
requires-python = ">=3.11,<3.12"
dependencies = [
  "beautifulsoup4>=4.13,<5",
  "markdown-it-py>=3.0,<4",
  "platformdirs>=4.3,<5",
  "psutil>=7.0,<8",
  "pydantic>=2.11,<3",
  "pydantic-settings>=2.9,<3",
  "PyYAML>=6.0,<7",
  "typer>=0.16,<1",
]

[project.optional-dependencies]
marker = [
  "marker-pdf==1.10.2",
  "huggingface-hub>=0.33,<1",
  "Pillow>=10,<12",
]
dev = [
  "mypy>=1.16,<2",
  "pytest>=8.4,<9",
  "pytest-cov>=6.2,<7",
  "pytest-mock>=3.14,<4",
  "reportlab>=4.4,<5",
  "ruff>=0.12,<1",
]

[project.scripts]
literature-pipeline = "literature_pipeline.cli.app:main"

[tool.hatch.build.targets.wheel]
packages = ["src/literature_pipeline"]

[tool.pytest.ini_options]
addopts = "-ra --strict-markers --strict-config"
testpaths = ["tests"]
markers = [
  "integration: uses filesystem or SQLite fixtures",
  "marker: loads real Marker models and may download artifacts",
  "release: optional real CLI and Marker release gate",
]

[tool.ruff]
line-length = 100
target-version = "py311"

[tool.ruff.lint]
select = ["E", "F", "I", "B", "UP", "SIM", "RUF"]

[tool.mypy]
python_version = "3.11"
strict = true
packages = ["literature_pipeline"]
```

依赖声明遵循“生产代码直接 import 即直接声明”：`marker-pdf`、`huggingface-hub` 和 `Pillow` 不依赖传递安装。以上版本范围须由 Task 6 的 Marker 1.10.2 compatibility probe 验证后锁定；若探针证明不兼容，先修订明确范围并记录原因，再进入后续 Task。

### 2.4 本地配置

CLI 参数优先于环境变量；环境变量只提供默认值。不得把本机绝对路径提交到仓库。

```text
LITERATURE_PIPELINE_ZOTERO_DB
LITERATURE_PIPELINE_ZOTERO_DATA_DIR
LITERATURE_PIPELINE_OUTPUT_ROOT=文献库
LITERATURE_PIPELINE_LOG_LEVEL=INFO
LITERATURE_PIPELINE_MARKER_OPTIONS_JSON={"output_format":"markdown"}
LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES=true
LITERATURE_PIPELINE_LOG_MAX_BYTES=5242880
LITERATURE_PIPELINE_LOG_BACKUP_COUNT=3
LITERATURE_PIPELINE_LOG_RETENTION_DAYS=14
```

创建 `.env.example`，只包含变量名和说明性示例：

```dotenv
LITERATURE_PIPELINE_ZOTERO_DB=C:/Users/example-user/Zotero/zotero.sqlite
LITERATURE_PIPELINE_ZOTERO_DATA_DIR=C:/Users/example-user/Zotero
LITERATURE_PIPELINE_OUTPUT_ROOT=文献库
LITERATURE_PIPELINE_LOG_LEVEL=INFO
LITERATURE_PIPELINE_MARKER_OPTIONS_JSON={"output_format":"markdown"}
LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES=true
LITERATURE_PIPELINE_LOG_MAX_BYTES=5242880
LITERATURE_PIPELINE_LOG_BACKUP_COUNT=3
LITERATURE_PIPELINE_LOG_RETENTION_DAYS=14
```

`.gitignore` 至少包含：

```gitignore
.env
.mypy_cache/
.pytest_cache/
.ruff_cache/
.coverage
coverage.xml
dist/
build/
*.egg-info/
__pycache__/
obsidian-plugin/main.js
obsidian-plugin/node_modules/
obsidian-plugin/coverage/
tests/.artifacts/
```

## 3. 目录与模块拆分

```text
environment.yml
pyproject.toml
.env.example
src/literature_pipeline/
  __init__.py
  __main__.py
  config.py
  logging_config.py
  domain/
    contracts.py
    errors.py
    models.py
    ports.py
    warnings.py
  protocol/
    events.py
    output.py
    queries.py
    writer.py
  zotero/
    schema.py
    repository.py
    attachments.py
  conversion/
    marker_adapter.py
    model_fingerprint.py
    source_snapshot.py
    markdown.py
    output_builder.py
    temp_workdir.py
    orchestrator.py
  vault/
    paths.py
    frontmatter.py
    manifest.py
    exporter.py
    generated_validator.py
    metadata_sync.py
    notes.py
    transaction.py
  locking/
    process_identity.py
    write_lock.py
  diagnostics/
    doctor.py
    verifier.py
    cleaner.py
    redaction.py
  cli/
    app.py
    dependencies.py
    query_commands.py
    task_commands.py
tests/
  __init__.py
  fixtures/
    zotero/
    marker/
    vault/
  unit/
  integration/
  marker/
  e2e/
  support/
    __init__.py
    fake_cli.py
    fakes.py
    entrypoint_probe.py
scripts/
  check_coverage_thresholds.py
obsidian-plugin/
  manifest.json
  package.json
  package-lock.json
  tsconfig.json
  esbuild.config.mjs
  src/
    main.ts
    settings.ts
    protocol.ts
    cli-client.ts
    request-file-manager.ts
    item-picker.ts
    progress-view.ts
  tests/
    protocol.test.ts
    cli-client.test.ts
```

模块依赖方向固定为：

```text
cli -> orchestrator/diagnostics -> ports -> adapters
plugin -> CLI protocol
domain/protocol -> 不依赖具体 adapter
Marker/Zotero/文件系统 -> 不得反向依赖 CLI 或插件
```

## 4. 核心接口设计

### 4.1 错误与 Warning

`src/literature_pipeline/domain/errors.py`：

```python
from enum import StrEnum

from typing import Literal

from pydantic import BaseModel, ConfigDict


class ErrorCode(StrEnum):
    ZOTERO_DB_NOT_FOUND = "ZOTERO_DB_NOT_FOUND"
    ZOTERO_DB_UNREADABLE = "ZOTERO_DB_UNREADABLE"
    UNSUPPORTED_ZOTERO_SCHEMA = "UNSUPPORTED_ZOTERO_SCHEMA"
    INVALID_REQUEST = "INVALID_REQUEST"
    ITEM_NOT_FOUND = "ITEM_NOT_FOUND"
    INVALID_CURSOR = "INVALID_CURSOR"
    MISSING_PDF_ATTACHMENT = "MISSING_PDF_ATTACHMENT"
    PDF_ATTACHMENT_NOT_ACCESSIBLE = "PDF_ATTACHMENT_NOT_ACCESSIBLE"
    UNSUPPORTED_ATTACHMENT_TYPE = "UNSUPPORTED_ATTACHMENT_TYPE"
    INVALID_PDF = "INVALID_PDF"
    PDF_SIGNATURE_INVALID = "PDF_SIGNATURE_INVALID"
    INVALID_ATTACHMENT_KEY = "INVALID_ATTACHMENT_KEY"
    INVALID_STORED_ATTACHMENT_PATH = "INVALID_STORED_ATTACHMENT_PATH"
    ATTACHMENT_PATH_ESCAPE = "ATTACHMENT_PATH_ESCAPE"
    MARKER_NOT_AVAILABLE = "MARKER_NOT_AVAILABLE"
    MARKER_MODEL_LOAD_FAILED = "MARKER_MODEL_LOAD_FAILED"
    MARKER_CONVERSION_FAILED = "MARKER_CONVERSION_FAILED"
    MARKER_OUTPUT_INVALID = "MARKER_OUTPUT_INVALID"
    AMBIGUOUS_ASSET_REFERENCE = "AMBIGUOUS_ASSET_REFERENCE"
    MARKER_MODEL_DOWNLOAD_REQUIRED = "MARKER_MODEL_DOWNLOAD_REQUIRED"
    MARKER_MODEL_DOWNLOAD_FAILED = "MARKER_MODEL_DOWNLOAD_FAILED"
    VAULT_NOT_ACCESSIBLE = "VAULT_NOT_ACCESSIBLE"
    OUTPUT_ROOT_NOT_WRITABLE = "OUTPUT_ROOT_NOT_WRITABLE"
    PATH_OUTSIDE_VAULT = "PATH_OUTSIDE_VAULT"
    INSUFFICIENT_DISK_SPACE = "INSUFFICIENT_DISK_SPACE"
    TRANSACTION_PROMOTION_FAILED = "TRANSACTION_PROMOTION_FAILED"
    TRANSACTION_ROLLBACK_FAILED = "TRANSACTION_ROLLBACK_FAILED"
    CONVERTER_FINGERPRINT_INVALID = "CONVERTER_FINGERPRINT_INVALID"
    MODEL_IDENTITY_UNAVAILABLE = "MODEL_IDENTITY_UNAVAILABLE"
    TRANSACTION_RECOVERY_REQUIRED = "TRANSACTION_RECOVERY_REQUIRED"
    TRANSACTION_JOURNAL_INVALID = "TRANSACTION_JOURNAL_INVALID"
    TRANSACTION_STATE_MISMATCH = "TRANSACTION_STATE_MISMATCH"
    TRANSACTION_JOURNAL_WRITE_FAILED = "TRANSACTION_JOURNAL_WRITE_FAILED"
    WRITE_TASK_ALREADY_RUNNING = "WRITE_TASK_ALREADY_RUNNING"
    LOCK_ACQUISITION_FAILED = "LOCK_ACQUISITION_FAILED"
    STALE_WRITE_LOCK_FOUND = "STALE_WRITE_LOCK_FOUND"
    LOCK_METADATA_INVALID = "LOCK_METADATA_INVALID"
    LOCK_CHANGED_DURING_CLEANUP = "LOCK_CHANGED_DURING_CLEANUP"
    LOCK_CLEAR_FAILED = "LOCK_CLEAR_FAILED"
    LOCK_OWNERSHIP_MISMATCH = "LOCK_OWNERSHIP_MISMATCH"
    PROCESS_IDENTITY_UNAVAILABLE = "PROCESS_IDENTITY_UNAVAILABLE"
    GENERATED_OUTPUT_NOT_FOUND = "GENERATED_OUTPUT_NOT_FOUND"
    FRONTMATTER_PARSE_FAILED = "FRONTMATTER_PARSE_FAILED"
    METADATA_REFRESH_BODY_CHANGED = "METADATA_REFRESH_BODY_CHANGED"
    ARTICLE_HASH_MISMATCH = "ARTICLE_HASH_MISMATCH"
    BODY_HASH_MISMATCH = "BODY_HASH_MISMATCH"
    ATTACHMENT_IDENTITY_CHANGED = "ATTACHMENT_IDENTITY_CHANGED"
    SOURCE_UNAVAILABLE_FOR_REPAIR = "SOURCE_UNAVAILABLE_FOR_REPAIR"
    COMPLETED_OUTPUT_INVALID = "COMPLETED_OUTPUT_INVALID"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class WarningCode(StrEnum):
    NOTES_INITIALIZATION_FAILED = "NOTES_INITIALIZATION_FAILED"
    BACKUP_CLEANUP_PENDING = "BACKUP_CLEANUP_PENDING"
    LOG_WRITE_WARNING = "LOG_WRITE_WARNING"
    PDF_METADATA_MISMATCH = "PDF_METADATA_MISMATCH"
    EXTERNAL_ASSET_REFERENCE = "EXTERNAL_ASSET_REFERENCE"
    ORPHAN_ASSET_FOUND = "ORPHAN_ASSET_FOUND"
    RECOVERED_PREVIOUS_OUTPUT = "RECOVERED_PREVIOUS_OUTPUT"
    LOCK_ALREADY_MISSING = "LOCK_ALREADY_MISSING"


class ErrorProblem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: ErrorCode
    message: str
    suggestion: str
    retryable: bool


class WarningProblem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: WarningCode
    message: str
    suggestion: str
    retryable: Literal[False] = False


class PipelineError(RuntimeError):
    def __init__(self, problem: ErrorProblem) -> None:
        super().__init__(problem.message)
        self.problem = problem
```

上述枚举与设计文档第 21 节一一对应。模块内部可以捕获原生异常，但 repository、resolver、adapter、store、lock、transaction 和 service 的公开接口对外只抛 `PipelineError`；CLI 只处理 `PipelineError` 和统一的 unexpected-exception fallback。

边界转换固定如下：

| 原始异常 | 转换位置 | ErrorCode |
| --- | --- | --- |
| `sqlite3.OperationalError` | `ZoteroRepository` | `ZOTERO_DB_UNREADABLE` |
| Base64/JSON/cursor schema 异常 | repository API 边界 | `INVALID_CURSOR` |
| `OSError`/非法路径 | AttachmentResolver/Vault paths | `INVALID_STORED_ATTACHMENT_PATH` 或 `PATH_OUTSIDE_VAULT` |
| `FileExistsError` | `SimpleWriteLock.acquire` | `WRITE_TASK_ALREADY_RUNNING` |
| Marker import 异常 | `MarkerAdapter` | `MARKER_NOT_AVAILABLE` |
| Marker runtime 创建异常 | `MarkerAdapter` | `MARKER_MODEL_LOAD_FAILED` |
| Marker convert 异常 | `MarkerAdapter` | `MARKER_CONVERSION_FAILED` |
| journal tmp/fsync/replace 异常 | `TransactionManager` | `TRANSACTION_JOURNAL_WRITE_FAILED` |

unexpected exception 由 CLI 最外层捕获为 `INTERNAL_ERROR`：`retryable=false`，suggestion 固定为“查看诊断日志并导出脱敏诊断包”；stdout 仅输出 `run_failed` 或查询错误 JSON，不输出 traceback，完整 traceback 经脱敏后写入 rotating log 和 stderr。不得把编程缺陷错误归因为 `INVALID_REQUEST`。

### 4.2 领域模型

`src/literature_pipeline/domain/models.py` 的最小公开模型：

```python
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CollectionRef(StrictModel):
    collection_key: str
    path: tuple[str, ...]


class ItemMetadata(StrictModel):
    item_key: str
    title: str
    authors: tuple[str, ...] = ()
    year: int | None = None
    publication: str | None = None
    doi: str | None = None
    date_modified: datetime
    collections: tuple[CollectionRef, ...] = ()


class AttachmentCandidate(StrictModel):
    parent_item_key: str
    attachment_key: str
    title: str
    content_type: str | None
    stored_filename: str | None
    attachment_kind: Literal["stored", "linked"]
    is_primary_full_text: bool = False
    accessible: bool
    selection_reason: str | None = None


class SelectedAttachment(AttachmentCandidate):
    source_path: Path


class ResolvedAttachment(StrictModel):
    attachment: SelectedAttachment
    warnings: tuple[WarningProblem, ...] = ()


class SourceSnapshot(StrictModel):
    size: int
    mtime_ns: int
    sha256: str


class PdfCandidateResult(StrictModel):
    attachment_item_key: str
    title: str
    filename: str | None
    attachment_kind: Literal["stored", "linked"]
    selected_by_default: bool
    selection_reason: str | None


class InspectItemResult(StrictModel):
    item_key: str
    pdf_candidates: tuple[PdfCandidateResult, ...]


class ExternalImagePolicy(StrEnum):
    ALLOW_WITH_WARNING = "allow_with_warning"
    REJECT = "reject"


class ConverterIdentity(StrictModel):
    engine: Literal["marker"] = "marker"
    package_version: str
    model_id: str
    model_revision: str
    config_hash: str
    markdown_normalizer_version: int = 1
    asset_normalizer_version: int = 1
    frontmatter_schema_version: int = 1
    output_schema_version: int = 1
    external_image_policy: ExternalImagePolicy
    fingerprint_sha256: str


class MarkerAsset(StrictModel):
    original_name: str
    content: bytes
    source_index: int
    source_identity: str | None = None


class MarkerResult(StrictModel):
    markdown: str
    images: tuple[MarkerAsset, ...]
    metadata: dict[str, object] = Field(default_factory=dict)


class ModelRoot(StrictModel):
    root_id: str
    path: Path


class ModelFileSnapshot(StrictModel):
    root_id: str
    relative_path: str
    size: int
    mtime_ns: int
    file_identity: str | None
    sha256: str | None = None


class MarkerRuntimeDescriptor(StrictModel):
    package_version: str
    model_id: str
    model_roots: tuple[ModelRoot, ...]
    effective_options: dict[str, object]


class ItemOutcome(StrictModel):
    kind: Literal["succeeded", "skipped", "failed"]
    item_key: str
    reason: str | None = None
    warnings: tuple[WarningProblem, ...] = ()
```

`models.py` 顶部必须增加 `from literature_pipeline.domain.errors import WarningProblem`。

### 4.3 端口接口

`src/literature_pipeline/domain/ports.py`：

```python
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from literature_pipeline.domain.models import (
    AttachmentCandidate,
    ConverterIdentity,
    ItemMetadata,
    MarkerResult,
    ResolvedAttachment,
)


class ZoteroRepositoryPort(Protocol):
    def get_item(self, item_key: str) -> ItemMetadata: ...
    def list_attachments(self, item_key: str) -> tuple[AttachmentCandidate, ...]: ...


class AttachmentResolverPort(Protocol):
    def resolve(self, item_key: str, attachment_key: str | None = None) -> ResolvedAttachment: ...


class ConverterPort(Protocol):
    def identity(self, *, force_rehash: bool = False) -> ConverterIdentity: ...
    def convert(self, pdf_path: Path, workdir: Path) -> MarkerResult: ...


class EventSink(Protocol):
    def emit(self, event: object) -> None: ...


class BatchRunner(Protocol):
    def run(self, items: Iterable[str], vault: Path, sink: EventSink) -> None: ...
```

Protocol 方法中的省略号是 Python Protocol 的合法空实现，不代表未定义的业务逻辑。

### 4.4 CLI 返回协议

查询命令只输出一个 JSON；长任务每行一个 JSONL。`--help`、`--version` 和 shell completion 属于人类可读 CLI 输出，不受业务 JSON/JSONL 协议约束；除这些入口外，所有查询命令和长任务命令必须严格输出 JSON/JSONL。`src/literature_pipeline/protocol/queries.py` 定义严格查询模型：

```python
class ListItemResult(StrictModel):
    item_key: str
    title: str
    date_modified: datetime
    has_convertible_pdf: bool


class ListItemsResponse(StrictModel):
    protocol_version: Literal[1] = 1
    items: tuple[ListItemResult, ...]
    next_cursor: str | None = None


class InspectItemResponse(StrictModel):
    protocol_version: Literal[1] = 1
    item_key: str
    pdf_candidates: tuple[PdfCandidateResult, ...]


class DoctorCheck(StrictModel):
    name: str
    status: Literal["ok", "warning", "error"]
    code: ErrorCode | WarningCode | Literal["STALE_WRITE_LOCK_CLEARED"] | None = None
    message: str


class DoctorResponse(StrictModel):
    protocol_version: Literal[1] = 1
    ok: bool
    checks: tuple[DoctorCheck, ...]


class QueryErrorResponse(StrictModel):
    protocol_version: Literal[1] = 1
    error: ErrorProblem
```

`src/literature_pipeline/protocol/output.py` 是正常与异常协议输出的唯一 stream owner：

```python
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TextIO

from pydantic import BaseModel

from literature_pipeline.domain.models import StrictModel
from literature_pipeline.protocol.ids import new_run_id
from literature_pipeline.protocol.writer import JsonlWriter


class RunContext(StrictModel):
    run_id: str
    started_at: datetime

    @classmethod
    def create(cls) -> "RunContext":
        return cls(run_id=new_run_id(), started_at=datetime.now(UTC))


@dataclass(frozen=True)
class ProtocolOutput:
    stream: TextIO

    @classmethod
    def from_stdout_fd(cls) -> "ProtocolOutput": ...

    def write_json(self, payload: BaseModel) -> None: ...

    def create_jsonl_writer(self, run_id: str) -> JsonlWriter: ...

    def close(self) -> None: ...
```

顶层入口启动后、Typer/Click 解析参数前，立即用 `os.dup(1)`、`os.fdopen(..., encoding="utf-8", newline="\n", buffering=1)` 创建 `ProtocolOutput` 和 `RunContext`。查询正常响应、JSONL 正常事件、`PipelineError`、`INTERNAL_ERROR` 和参数解析错误均注入同一个 `ProtocolOutput`；业务模块禁止直接调用 `print(...)` 或 `sys.stdout.write(...)`。`write_json()` 与 JSONL 每条事件末尾都恰好一个 LF，即使在 Windows 也禁止输出 CRLF。`close()` 可幂等清理 stream，但关闭后任何写入都必须确定性失败，不得重复输出。

`src/literature_pipeline/protocol/session.py` 定义长任务事件状态机和唯一 terminal owner：

```python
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
    def complete(self, summary: ItemRunSummary | CleanTempSummary, details: CleanTempDetails | None = None) -> None: ...
    def fail_run(self, problem: ErrorProblem) -> None: ...
```

查询命令不捕获 `PipelineError`，由顶层 `run_cli()` 用 `ProtocolOutput.write_json(QueryErrorResponse)` 输出。长任务只创建一个 `ProtocolOutput -> JsonlWriter -> TaskProtocolSession` 链；`start()` 之后所有 item/run terminal 只能由同一 session 输出，顶层不得创建第二个 writer。状态机强制：只能 start 一次、item terminal 前必须有 `item_started`、每个 item 只有一个 terminal、仍有 active item 时禁止 `complete()`、run 只有一个 terminal、run terminal 后禁止事件、sequence 由同一 writer 连续递增且 run_id 始终等于 `RunContext.run_id`。`fail_run()` 在 session 尚未 start 时必须先输出 `run_started` 再输出 `run_failed`，因此 task 参数绑定完成后发生的失败仍形成合法两行流；参数解析阶段尚无法确定长任务命令的错误由 `run_cli()` 创建该命令唯一 session 后走同一规则。

查询协议固定使用顶层结果字段，不增加 `result` wrapper：`ListItemsResponse` 顶层为 `protocol_version/items/next_cursor`，`InspectItemResponse` 顶层为 `protocol_version/item_key/pdf_candidates`，`DoctorResponse` 顶层为 `protocol_version/ok/checks`，查询失败为 `protocol_version/error`。`has_convertible_pdf` 只表示是否存在可转换的 stored PDF；linked-only item 为 false。`InspectItemResponse` 中 linked PDF 可见但永远 `selected_by_default=False`。`src/literature_pipeline/protocol/events.py` 使用判别联合：

```python
from datetime import datetime
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from literature_pipeline.domain.errors import ErrorProblem, WarningProblem


class EventBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol_version: Literal[1] = 1
    run_id: str
    sequence: int
    timestamp: datetime


class RunStarted(EventBase):
    event: Literal["run_started"] = "run_started"


class ItemStarted(EventBase):
    event: Literal["item_started"] = "item_started"
    item: dict[str, str]


class ItemSucceeded(EventBase):
    event: Literal["item_succeeded"] = "item_succeeded"
    item: dict[str, str]
    warnings: list[WarningProblem]


class ItemSkipped(EventBase):
    event: Literal["item_skipped"] = "item_skipped"
    item: dict[str, str]
    reason: str
    warnings: list[WarningProblem]


class ItemFailed(EventBase):
    event: Literal["item_failed"] = "item_failed"
    item: dict[str, str]
    error: ErrorProblem


class RunFailed(EventBase):
    event: Literal["run_failed"] = "run_failed"
    error: ErrorProblem


class ItemRunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    total: int
    succeeded: int
    succeeded_with_warnings: int
    skipped: int
    skipped_with_warnings: int
    failed: int

    @model_validator(mode="after")
    def validate_total(self) -> "ItemRunSummary":
        counts = (
            self.succeeded
            + self.succeeded_with_warnings
            + self.skipped
            + self.skipped_with_warnings
            + self.failed
        )
        if counts != self.total:
            raise ValueError("item terminal counts differ from total")
        return self


class CleanTempSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deleted_count: int
    skipped_active_count: int
    skipped_uncertain_count: int
    failed_count: int


class CleanTempEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    reason: str | None = None


class CleanTempDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deleted: list[CleanTempEntry]
    skipped_active: list[CleanTempEntry]
    skipped_uncertain: list[CleanTempEntry]
    errors: list[ErrorProblem]


class RunCompleted(EventBase):
    event: Literal["run_completed"] = "run_completed"
    result_kind: Literal["item_summary", "clean_temp_summary"]
    summary: ItemRunSummary | CleanTempSummary
    details: CleanTempDetails | None = None

    @model_validator(mode="after")
    def validate_summary_kind(self) -> "RunCompleted":
        expected = ItemRunSummary if self.result_kind == "item_summary" else CleanTempSummary
        if not isinstance(self.summary, expected):
            raise ValueError("result_kind and summary schema differ")
        if self.result_kind == "item_summary" and self.details is not None:
            raise ValueError("item summary must not contain clean-temp details")
        if self.result_kind == "clean_temp_summary" and self.details is None:
            raise ValueError("clean-temp summary requires details")
        return self


TaskEvent = Annotated[
    Union[
        RunStarted,
        ItemStarted,
        ItemSucceeded,
        ItemSkipped,
        ItemFailed,
        RunCompleted,
        RunFailed,
    ],
    Field(discriminator="event"),
]
```

普通 item 长任务使用 `result_kind="item_summary"`；`clean-temp` 使用 `result_kind="clean_temp_summary"` 和必填 details。Pydantic 拒绝多余字段；Writer 强制 sequence 从 1 严格递增，每个长任务状态机只允许一个 `run_completed` 或 `run_failed`。这些字段必须在 Task 0 先写入设计文档并冻结，Task 2 只实现已批准协议。

### 4.5 关键服务签名

```python
class ModelFingerprintCache:
    def resolve(self, model_id: str, roots: tuple[ModelRoot, ...], force_rehash: bool = False) -> str: ...


class ManifestStore:
    def load(self, generated_dir: Path) -> Manifest: ...
    def serialize(self, manifest: Manifest) -> bytes: ...
    def validate_manifest(self, manifest: Manifest) -> None: ...


@dataclass(frozen=True)
class PreparedOutput:
    article_bytes: bytes
    assets: dict[str, bytes]
    manifest: Manifest
    warnings: tuple[WarningProblem, ...] = ()


class OutputBuilder:
    def prepare(
        self,
        marker_result: MarkerResult,
        metadata: ItemMetadata,
        attachment: SelectedAttachment,
        identity: ConverterIdentity,
        source: SourceSnapshot,
        converted_at: datetime,
    ) -> PreparedOutput: ...


class VaultExporter:
    def write_staging(self, handle: TransactionHandle, prepared: PreparedOutput, lock: LockIdentity) -> None: ...


class GeneratedOutputValidator:
    def validate(self, generated_dir: Path, manifest: Manifest) -> ValidationResult: ...


class MetadataSynchronizer:
    def prepare(
        self,
        generated_dir: Path,
        metadata: ItemMetadata,
        source: SourceSnapshot,
        refreshed_at: datetime,
    ) -> PreparedOutput: ...


class SimpleWriteLock:
    def acquire(self, vault: Path, run_id: str, command: str) -> LockIdentity: ...
    def release(self, expected_identity: LockIdentity) -> ReleaseResult: ...
    def inspect(self, vault: Path) -> LockInspection: ...
    def clear_stale(self, vault: Path) -> StaleLockClearResult: ...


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
    def convert_one(self, request: ConvertRequest, lock: LockIdentity, workdir: Path) -> ItemOutcome: ...
    def refresh_metadata(self, request: RefreshRequest, lock: LockIdentity) -> ItemOutcome: ...
```

这些跨模块签名使用的 `ConvertRequest`、`RefreshRequest`、`SourceSnapshot`、`ValidationResult`、`LockIdentity`、`ReleaseResult`、`TransactionOperation`、`TransactionHandle`、`RecoveryInspection`、`RecoverySourceContext`、`RecoveryResult`、`PromotionResult`、`NotesInitializationResult`、`LockInspection` 和 `StaleLockClearResult` 在 Task 2 落实为可导入类型；`Manifest` 在 Task 5 首次定义，Task 2 的 Protocol 使用 forward reference。后续任务不得自行改名或退回自由字符串。

## 5. 开发阶段与质量门

| 阶段 | 交付物 | 进入下一阶段的门槛 |
| --- | --- | --- |
| 0 | protocol v1 设计与示例冻结 | 设计重新批准；Python/TypeScript 实现尚未开始 |
| A | 包骨架、配置、领域模型、协议 | Ruff、mypy、unit tests 通过 |
| B | Zotero 只读查询与附件解析 | SQLite fixture 和路径安全测试通过 |
| C | Manifest、frontmatter、模型指纹、Marker adapter | 不加载真实模型的测试通过；Marker smoke 单独可运行 |
| D | 写锁与事务恢复 | 状态矩阵、崩溃注入和所有权测试通过 |
| E | Orchestrator、CLI、doctor/verify/clean-temp | CLI JSON/JSONL 集成测试通过 |
| F | Obsidian 插件 | Vitest、构建和手工桌面验收通过 |
| G | 端到端 | fixture PDF 转换、重复 skip、metadata refresh、恢复演练通过 |

## 6. 逐任务实施计划

### Task 0: 冻结并重新批准公开协议

**Files:**
- Modify: `docs/superpowers/specs/2026-07-10-literature-pipeline-design.md`
- Create: `docs/protocol-v1-examples/list-items-success.json`
- Create: `docs/protocol-v1-examples/inspect-item-success.json`
- Create: `docs/protocol-v1-examples/doctor-check-failed.json`
- Create: `docs/protocol-v1-examples/query-error.json`
- Create: `docs/protocol-v1-examples/item-task.jsonl`
- Create: `docs/protocol-v1-examples/task-unexpected-failure.jsonl`
- Create: `docs/protocol-v1-examples/clean-temp-task.jsonl`
- Create: `docs/protocol-v1-examples/batch-request.json`

- [ ] **Step 1: 固定查询、长任务和 batch request 的 v1 结构**

设计文档必须在实现前明确：查询响应使用顶层字段，不使用 `result` wrapper；`list-items` 使用 `has_convertible_pdf`；inspect-item 固定 `attachment_kind`、`selected_by_default`、`selection_reason` 和 nullable `filename`，linked 可展示但永不默认；Doctor 检查失败只写入 `checks`；查询执行失败使用 `QueryErrorResponse`。长任务保留七种 event 与 `result_kind`，固定 item/clean-temp summary、sequence 严格递增和唯一 terminal，并冻结 `ProtocolOutput -> JsonlWriter -> TaskProtocolSession` 的唯一所有权：查询错误由 `run_cli()` 输出，长任务从 run_started 起的全部终态只由同一 session 输出。生产 main 与测试共用 `run_cli(args, protocol_output, run_context)`；插件除逐行 schema 外必须验证 run_id、连续 sequence、item 生命周期与唯一 run terminal。batch request 固定为：

```json
{
  "schema_version": 1,
  "items": [
    {
      "item_key": "ABCD1234",
      "attachment_key": "EFGH5678"
    }
  ]
}
```

错误码同步加入 `AMBIGUOUS_ASSET_REFERENCE`、`ATTACHMENT_IDENTITY_CHANGED` 和 `INTERNAL_ERROR`。实现开始前仍使用 `protocol_version=1`；Task 1 后的非兼容修改必须引入版本迁移。

- [ ] **Step 2: 写逐字段协议示例并交叉检查**

每个 JSON/JSONL 示例必须能被设计文档中的 schema 逐字段解释；`doctor-check-failed.json` 使用 `ok=false` 与 `checks[].code=MARKER_MODEL_DOWNLOAD_REQUIRED`，不得出现 `DoctorResponse.error`。`inspect-item-success.json` 同时包含 stored 和 linked candidate，并断言 linked 的 `selected_by_default=false`。`item-task.jsonl` 与 `clean-temp-task.jsonl` 分别覆盖两种 `result_kind`；`task-unexpected-failure.jsonl` 固定为 `run_started sequence=1`、`item_started sequence=2`、`run_failed sequence=3`，三行 run_id 相同且不存在第二 terminal。Python session 测试与插件 ProtocolState 测试必须同时接受该示例。

- [ ] **Step 3: 重新批准协议后再进入 Task 1**

逐项审查设计文档、开发文档和示例的字段名、nullable/optional、枚举与错误码；审查记录必须明确“protocol v1 已冻结”。未获得重新批准时不得开始 Task 1。

- [ ] **Step 4: 提交协议冻结文档**

```powershell
git add docs/superpowers/specs/2026-07-10-literature-pipeline-design.md docs/protocol-v1-examples
git commit -m "docs: freeze phase one protocol"
```

### Task 1: 项目骨架与开发工具

**Files:**
- Create: `environment.yml`
- Create: `pyproject.toml`
- Create: `.env.example`
- Create: `.gitignore`
- Create: `src/literature_pipeline/__init__.py`
- Create: `src/literature_pipeline/config.py`
- Create: `src/literature_pipeline/logging_config.py`
- Create: `src/literature_pipeline/diagnostics/redaction.py`
- Create: `tests/unit/test_config.py`
- Create: `tests/unit/test_logging_config.py`
- Create: `tests/unit/diagnostics/test_redaction.py`

- [ ] **Step 1: 写配置失败测试**

```python
from pathlib import Path

from literature_pipeline.config import Settings


def test_cli_values_override_environment(monkeypatch) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_OUTPUT_ROOT", "环境目录")
    settings = Settings(output_root="命令目录")
    assert settings.output_root == Path("命令目录")


def test_settings_reject_empty_output_root() -> None:
    try:
        Settings(output_root="")
    except ValueError as exc:
        assert "output_root" in str(exc)
    else:
        raise AssertionError("empty output_root must fail")


def test_settings_read_plugin_environment(monkeypatch) -> None:
    monkeypatch.setenv("LITERATURE_PIPELINE_ZOTERO_DB", "C:/Zotero/zotero.sqlite")
    monkeypatch.setenv("LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES", "false")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_MAX_BYTES", "1048576")
    monkeypatch.setenv("LITERATURE_PIPELINE_LOG_RETENTION_DAYS", "30")
    settings = Settings()
    assert settings.zotero_db == Path("C:/Zotero/zotero.sqlite")
    assert settings.allow_external_images is False
    assert settings.log_max_bytes == 1048576
    assert settings.log_retention_days == 30


def test_marker_options_are_canonical_json() -> None:
    first = Settings(marker_options_json='{"force_ocr":true,"output_format":"markdown"}')
    second = Settings(marker_options_json='{"output_format":"markdown", "force_ocr": true}')
    assert first.marker_options_json == second.marker_options_json
```

- [ ] **Step 2: 运行测试并确认因包不存在而失败**

Run: `conda run -n literature_database python -m pytest tests/unit/test_config.py -v`

Expected: FAIL，包含 `ModuleNotFoundError: No module named 'literature_pipeline'`。

- [ ] **Step 3: 创建环境文件、包配置和最小 Settings**

环境文件和 `pyproject.toml` 使用第 2 节的完整内容。`config.py`：

```python
from pathlib import Path

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class MarkerOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    output_format: Literal["markdown"] = "markdown"
    force_ocr: bool = False
    strip_existing_ocr: bool = False
    redo_inline_math: bool = False
    disable_image_extraction: bool = False
    paginate_output: bool = False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LITERATURE_PIPELINE_",
        extra="forbid",
    )

    zotero_db: Path | None = None
    zotero_data_dir: Path | None = None
    output_root: Path = Path("文献库")
    log_level: str = "INFO"
    marker_options_json: str = '{"output_format":"markdown"}'
    allow_external_images: bool = True
    log_max_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    log_backup_count: int = Field(default=3, ge=1, le=20)
    log_retention_days: int = Field(default=14, ge=1, le=365)

    @field_validator("output_root", mode="before")
    @classmethod
    def reject_empty_output_root(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            raise ValueError("output_root must not be empty")
        return value

    @field_validator("marker_options_json")
    @classmethod
    def normalize_marker_options(cls, value: str) -> str:
        try:
            options = MarkerOptions.model_validate(json.loads(value))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise ValueError("marker_options_json must be valid JSON") from exc
        return json.dumps(options.model_dump(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
```

`config.py` 同时导入 `json` 和 `ValidationError`。CLI 显式参数在构造 Settings 时传入，因此覆盖环境变量。

`configure_logging(settings) -> tuple[WarningProblem, ...]` 使用 `platformdirs.user_log_path("literature-pipeline")` 和 `RotatingFileHandler(maxBytes=settings.log_max_bytes, backupCount=settings.log_backup_count)`；只给文件和 stderr 安装 handler，永不把 logging handler 挂到 stdout。初始化日志或运行 doctor 时删除该应用日志目录中 `mtime` 超过 `log_retention_days` 的轮换日志；清理失败追加 `LOG_WRITE_WARNING` 并返回，不得阻塞转换。composition root 把该 tuple 注入 orchestrator 的 `startup_warnings`，不得只写日志后丢弃。`redaction.py` 用已知配置路径替换用户目录、Vault、Zotero DB/data、PDF、Python executable 和模型缓存根目录，诊断导出前再次脱敏。

`__init__.py`：

```python
__version__ = "0.1.0"
```

- [ ] **Step 4: 安装开发依赖并执行基础质量检查**

Run:

```powershell
conda env update -n literature_database -f environment.yml
conda run -n literature_database python -m pip install -e ".[dev]"
conda run -n literature_database python -m pytest tests/unit/test_config.py -v
conda run -n literature_database ruff check src tests
conda run -n literature_database mypy src
```

Expected: 配置、日志轮换、保留天数、路径脱敏测试通过；Ruff 和 mypy exit code 0。Task 1 只验证 logging handler 不绑定 stdout；Python `print()`、原生 fd 1 和 CLI 协议 stdout 隔离分别留到 Task 6 与 Task 13 验证。

- [ ] **Step 5: 提交项目骨架**

```powershell
git add environment.yml pyproject.toml .env.example .gitignore src/literature_pipeline tests/unit/test_config.py tests/unit/test_logging_config.py tests/unit/diagnostics/test_redaction.py
git commit -m "build: scaffold literature pipeline package"
```

### Task 2: 领域模型、ProtocolOutput、JSONL Writer 和 TaskProtocolSession

**Files:**
- Create: `src/literature_pipeline/domain/__init__.py`
- Create: `src/literature_pipeline/domain/errors.py`
- Create: `src/literature_pipeline/domain/contracts.py`
- Create: `src/literature_pipeline/domain/models.py`
- Create: `src/literature_pipeline/domain/ports.py`
- Create: `src/literature_pipeline/domain/warnings.py`
- Create: `src/literature_pipeline/protocol/__init__.py`
- Create: `src/literature_pipeline/protocol/events.py`
- Create: `src/literature_pipeline/protocol/output.py`
- Create: `src/literature_pipeline/protocol/queries.py`
- Create: `src/literature_pipeline/protocol/session.py`
- Create: `src/literature_pipeline/protocol/writer.py`
- Create: `tests/unit/protocol/test_output.py`
- Create: `tests/unit/protocol/test_session.py`
- Create: `tests/unit/protocol/test_writer.py`
- Create: `tests/unit/domain/test_contracts.py`

- [ ] **Step 1: 写协议失败测试**

```python
import json
from io import StringIO

import pytest

from literature_pipeline.domain.errors import WarningCode, WarningProblem
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary, ItemRunSummary
from literature_pipeline.protocol.output import ProtocolOutput


def test_writer_emits_monotonic_valid_jsonl() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-1")
    writer.item_succeeded("ABCD1234", warnings=[])
    writer.item_skipped(
        "EFGH5678",
        reason="fingerprints_match",
        warnings=[WarningProblem(code=WarningCode.PDF_METADATA_MISMATCH, message="m", suggestion="s")],
    )
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [row["sequence"] for row in rows] == [1, 2]
    assert rows[0]["warnings"] == []
    assert rows[1]["event"] == "item_skipped"
    assert rows[1]["warnings"][0]["code"] == "PDF_METADATA_MISMATCH"


def test_summary_uses_five_mutually_exclusive_counts() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-2")
    writer.item_run_completed(ItemRunSummary(
        total=5, succeeded=1, succeeded_with_warnings=1,
        skipped=1, skipped_with_warnings=1, failed=1,
    ))
    payload = json.loads(output.getvalue())
    assert payload["result_kind"] == "item_summary"
    summary = payload["summary"]
    counts = {key: value for key, value in summary.items() if key != "total"}
    assert sum(counts.values()) == summary["total"]


def test_clean_temp_uses_distinct_summary() -> None:
    output = StringIO()
    writer = ProtocolOutput(output).create_jsonl_writer(run_id="run-3")
    writer.clean_temp_run_completed(
        CleanTempSummary(deleted_count=2, skipped_active_count=1, skipped_uncertain_count=1, failed_count=0),
        details=CleanTempDetails(deleted=[], skipped_active=[], skipped_uncertain=[], errors=[]),
    )
    payload = json.loads(output.getvalue())
    assert payload["result_kind"] == "clean_temp_summary"
    assert "total" not in payload["summary"]


def test_item_summary_rejects_counts_that_do_not_equal_total() -> None:
    with pytest.raises(ValueError):
        ItemRunSummary(
            total=2, succeeded=1, succeeded_with_warnings=0,
            skipped=0, skipped_with_warnings=0, failed=0,
        )
```

- [ ] **Step 2: 运行协议测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/protocol/test_output.py tests/unit/protocol/test_writer.py -v`

Expected: FAIL，缺少 `literature_pipeline.protocol.output` 和 `literature_pipeline.protocol.writer`。

- [ ] **Step 3: 实现严格事件模型和 Writer**

先创建 `domain/contracts.py`，把跨 Task 共享的类型一次落地，确保 Task 2 结束时可独立运行 mypy：

```python
class ConvertRequest(StrictModel):
    item_key: str
    vault: Path
    attachment_key: str | None = None
    force: bool = False


class RefreshRequest(StrictModel):
    item_key: str
    vault: Path
    attachment_key: str | None = None


class TempWorkdirKind(StrEnum):
    MARKER_WORKDIR = "marker_workdir"
    DIAGNOSTIC_WORKDIR = "diagnostic_workdir"


class TransactionOperation(StrEnum):
    FULL_CONVERSION = "full_conversion"
    METADATA_REFRESH = "metadata_refresh"


class JournalState(StrEnum):
    STAGING_CREATED = "staging_created"
    STAGING_VALIDATED = "staging_validated"
    BACKUP_MOVE_PENDING = "backup_move_pending"
    BACKUP_MOVED = "backup_moved"
    PROMOTION_PENDING = "promotion_pending"
    PROMOTED = "promoted"
    BACKUP_CLEANUP_PENDING = "backup_cleanup_pending"
    COMPLETED = "completed"
    ROLLBACK_PENDING = "rollback_pending"
    ROLLBACK_COMPLETED = "rollback_completed"
    ROLLBACK_FAILED = "rollback_failed"


class RecoveryAction(StrEnum):
    NO_ACTION = "no_action"
    RESTART_CONVERSION = "restart_conversion"
    RESTORE_BACKUP = "restore_backup"
    VALIDATE_PROMOTED = "validate_promoted"
    VALIDATE_COMPLETED = "validate_completed"
    MANUAL_RECOVERY = "manual_recovery"


class LockProcessState(StrEnum):
    RUNNING = "running"
    STALE = "stale"
    UNCERTAIN = "uncertain"
    MISSING = "missing"


class StaleLockStatus(StrEnum):
    NO_LOCK = "no_lock"
    ACTIVE_LOCK = "active_lock"
    STALE_LOCK_CLEARED = "stale_lock_cleared"
    UNCERTAIN = "uncertain"


class StaleLockSuccessCode(StrEnum):
    STALE_WRITE_LOCK_CLEARED = "STALE_WRITE_LOCK_CLEARED"


class ValidationResult(StrictModel):
    valid: bool
    error: ErrorProblem | None = None
    warnings: tuple[WarningProblem, ...] = ()

    @model_validator(mode="after")
    def validate_state(self) -> "ValidationResult":
        if self.valid and self.error is not None:
            raise ValueError("valid result cannot contain error")
        if not self.valid and self.error is None:
            raise ValueError("invalid result requires error")
        return self

    def raise_for_error(self) -> None:
        if not self.valid:
            assert self.error is not None
            raise PipelineError(self.error)


class LockIdentity(StrictModel):
    vault: Path
    lock_path: Path
    run_id: str
    pid: int
    process_started_at: datetime
    file_identity: str | None = None


class ReleaseResult(StrictModel):
    released: bool
    warning: WarningProblem | None = None
    error: ErrorProblem | None = None

    @model_validator(mode="after")
    def validate_state(self) -> "ReleaseResult":
        if self.released and self.error is not None:
            raise ValueError("released result cannot contain error")
        if not self.released and self.error is None:
            raise ValueError("unreleased result requires error")
        return self


class RecoveryInspection(StrictModel):
    item_dir: Path
    journal_state: JournalState | None
    requires_source_check: bool
    source_required_reason: str | None = None
    has_unique_backup: bool
    safe_action: RecoveryAction | None = None


class RecoverySourceContext(StrictModel):
    accessible: bool
    source: SourceSnapshot | None = None

    @model_validator(mode="after")
    def validate_state(self) -> "RecoverySourceContext":
        if self.accessible and self.source is None:
            raise ValueError("accessible recovery source requires snapshot")
        if not self.accessible and self.source is not None:
            raise ValueError("inaccessible recovery source must not contain snapshot")
        return self


class RecoveryResult(StrictModel):
    action: RecoveryAction
    warnings: tuple[WarningProblem, ...] = ()


class PromotionResult(StrictModel):
    warnings: tuple[WarningProblem, ...] = ()


class TransactionHandle(StrictModel):
    run_id: str
    operation: TransactionOperation
    item_dir: Path
    staging_dir: Path
    had_previous_generated: bool


class NotesInitializationResult(StrictModel):
    created: bool
    warnings: tuple[WarningProblem, ...] = ()


class LockInspection(StrictModel):
    exists: bool
    valid_metadata: bool
    process_state: LockProcessState
    run_id: str | None = None
    pid: int | None = None


class StaleLockClearResult(StrictModel):
    status: StaleLockStatus
    code: ErrorCode | StaleLockSuccessCode | None = None

    @model_validator(mode="after")
    def validate_state(self) -> "StaleLockClearResult":
        expected = {
            StaleLockStatus.NO_LOCK: {None},
            StaleLockStatus.STALE_LOCK_CLEARED: {StaleLockSuccessCode.STALE_WRITE_LOCK_CLEARED},
            StaleLockStatus.ACTIVE_LOCK: {ErrorCode.WRITE_TASK_ALREADY_RUNNING},
            StaleLockStatus.UNCERTAIN: {
                ErrorCode.LOCK_METADATA_INVALID,
                ErrorCode.PROCESS_IDENTITY_UNAVAILABLE,
                ErrorCode.LOCK_CHANGED_DURING_CLEANUP,
            },
        }
        if self.code not in expected[self.status]:
            raise ValueError("stale lock status and code differ")
        return self
```

该文件从标准库导入 `datetime`、`StrEnum`、`Path`，并从领域模块导入 `StrictModel`、`SourceSnapshot`、`ErrorCode`、`ErrorProblem`、`PipelineError`、`WarningProblem` 和 `model_validator`。`Manifest` 留在 Task 5 定义；Task 2 的 Protocol 只用字符串 forward reference，不能导入尚不存在的类。

`domain/warnings.py` 提供唯一 warning 合并函数，identity 固定为 `(code, message, suggestion)`，保留首次出现顺序：

```python
from collections.abc import Iterable

from literature_pipeline.domain.errors import WarningCode, WarningProblem


def merge_warnings(*groups: Iterable[WarningProblem]) -> tuple[WarningProblem, ...]:
    merged: list[WarningProblem] = []
    seen: set[tuple[WarningCode, str, str]] = set()
    for group in groups:
        for warning in group:
            identity = (warning.code, warning.message, warning.suggestion)
            if identity not in seen:
                seen.add(identity)
                merged.append(warning)
    return tuple(merged)
```

测试验证 warning 去重但不排序；`ValidationResult`、`ReleaseResult`、`RecoverySourceContext` 和 `StaleLockClearResult` 的所有矛盾组合均被模型 validator 拒绝。`PromotionResult` 成功即返回 warnings，任何 promotion 失败统一抛 `PipelineError`，不保留可矛盾的 `promoted` bool。随后使用第 4 节事件模型；`writer.py` 只负责单调 sequence 的底层事件序列化，所有 writer 必须由 `ProtocolOutput.create_jsonl_writer()` 构造，禁止业务代码自行绑定 stdout；长任务生命周期由 `TaskProtocolSession` 唯一管理：

```python
import json
from datetime import UTC, datetime
from io import TextIOBase
from literature_pipeline.domain.errors import WarningProblem
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary, EventBase, ItemRunSummary


class JsonlWriter:
    def __init__(self, stream: TextIOBase, run_id: str) -> None:
        self._stream = stream
        self._run_id = run_id
        self._sequence = 0

    @property
    def run_id(self) -> str:
        return self._run_id

    def _emit(self, event: EventBase) -> None:
        self._sequence += 1
        row = event.model_copy(update={
            "run_id": self._run_id,
            "sequence": self._sequence,
            "timestamp": datetime.now(UTC),
        })
        self._stream.write(row.model_dump_json() + "\n")
        self._stream.flush()

    def item_succeeded(self, item_key: str, warnings: list[WarningProblem]) -> None:
        self._emit(ItemSucceeded(run_id=self._run_id, sequence=0, timestamp=datetime.now(UTC), item={"item_key": item_key}, warnings=warnings))

    def item_skipped(self, item_key: str, reason: str, warnings: list[WarningProblem]) -> None:
        self._emit(ItemSkipped(run_id=self._run_id, sequence=0, timestamp=datetime.now(UTC), item={"item_key": item_key}, reason=reason, warnings=warnings))

    def item_run_completed(self, summary: ItemRunSummary) -> None:
        self._emit(RunCompleted(run_id=self._run_id, sequence=0, timestamp=datetime.now(UTC), result_kind="item_summary", summary=summary))

    def clean_temp_run_completed(self, summary: CleanTempSummary, details: CleanTempDetails) -> None:
        self._emit(RunCompleted(run_id=self._run_id, sequence=0, timestamp=datetime.now(UTC), result_kind="clean_temp_summary", summary=summary, details=details))
```

代码文件补齐示例所需 imports，并为 `run_started`、`item_started`、`item_failed`、`run_failed` 增加对称 Writer 方法。`TaskProtocolSession.__init__()` 必须验证 `writer.run_id == run_context.run_id`。`TaskEvent` 必须包含全部七种事件；`tests/unit/protocol/test_session.py` 通过 `ProtocolOutput(StringIO()).create_jsonl_writer(run_context.run_id)` 构造唯一 session，覆盖 `run_started sequence=1 -> item_started sequence=2 -> unexpected error -> run_failed sequence=3`、writer/context run_id mismatch、double start、item 未 started、double item terminal、double run terminal、terminal 后继续事件、尚未 start 的 `fail_run()`、run_id 不变和 sequence 连续。查询错误测试断言不创建 task event，INTERNAL_ERROR 测试断言只输出一次。实现必须逐字段匹配 Task 0 已批准的协议示例，不得在本 Task 临时修改设计。

`ProtocolOutput.from_stdout_fd()` 固定执行 `protocol_fd = os.dup(1)` 后以 UTF-8、LF、line buffering 打开独立 stream；`write_json()` 只接受 Pydantic model，输出恰好一个 JSON document 加 LF。`tests/unit/protocol/test_output.py` 覆盖：创建后重定向 `sys.stdout` 或临时重定向 fd 1 时协议仍写入原 stdout、`os.write(1, ...)` 不进入协议 stream、查询单 JSON、长任务 JSONL、关闭后拒绝再次写入。`RunContext(run_id, started_at)` 与 `ProtocolOutput` 在参数解析前构造；Task 13 再覆盖 PipelineError、INTERNAL_ERROR 和 Click 参数错误均使用同一实例。

```python
@classmethod
def from_stdout_fd(cls) -> "ProtocolOutput":
    protocol_fd = os.dup(1)
    protocol_stream = os.fdopen(
        protocol_fd,
        "w",
        encoding="utf-8",
        newline="\n",
        buffering=1,
    )
    return cls(stream=protocol_stream)
```

- [ ] **Step 4: 验证协议和静态类型**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/protocol -v
conda run -n literature_database python -m pytest tests/unit/domain/test_contracts.py -v
conda run -n literature_database ruff check src/literature_pipeline/domain src/literature_pipeline/protocol tests/unit/domain tests/unit/protocol
conda run -n literature_database mypy src/literature_pipeline/domain src/literature_pipeline/protocol
```

Expected: tests passed；Windows 与 POSIX 的查询 JSON/JSONL 都只使用 LF，每个 document/event 恰好一个末尾 LF且不出现 `\r\n`；stdout 中每行可独立 `json.loads()`；静态检查 exit code 0。

- [ ] **Step 5: 提交领域契约**

```powershell
git add src/literature_pipeline/domain src/literature_pipeline/protocol tests/unit/domain tests/unit/protocol
git commit -m "feat: define domain and JSONL contracts"
```

### Task 3: Zotero Schema Mapper、只读 Repository 和 Cursor

**Files:**
- Create: `src/literature_pipeline/zotero/__init__.py`
- Create: `src/literature_pipeline/zotero/schema.py`
- Create: `src/literature_pipeline/zotero/repository.py`
- Create: `tests/fixtures/zotero/build_fixture.py`
- Create: `tests/integration/zotero/test_repository.py`

- [ ] **Step 1: 创建最小 Zotero SQLite fixture builder**

`build_fixture.py` 使用 `sqlite3` 建立 `items`、`itemTypes`、`fields`、`itemData`、`itemDataValues`、`creators`、`itemCreators`、`creatorTypes`、`itemAttachments`、`collections`、`collectionItems` 表，并插入：两个相同 `dateModified` 的普通文献、带“Full Text”标题和主全文标记的 stored PDF、带“Supplementary”标题的 stored PDF、一个 linked PDF 和两级 collection。fixture builder 只在测试临时目录运行，不提交二进制数据库。

```python
from pathlib import Path
import sqlite3


def build_zotero_db(path: Path) -> Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE items (itemID INTEGER PRIMARY KEY, itemTypeID INTEGER, key TEXT, dateModified TEXT);
        CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
        CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
        CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
        CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
        CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT, fieldMode INTEGER);
        CREATE TABLE creatorTypes (creatorTypeID INTEGER PRIMARY KEY, creatorType TEXT);
        CREATE TABLE itemCreators (itemID INTEGER, creatorID INTEGER, creatorTypeID INTEGER, orderIndex INTEGER);
        CREATE TABLE itemAttachments (itemID INTEGER PRIMARY KEY, parentItemID INTEGER, linkMode INTEGER, contentType TEXT, path TEXT);
        CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, parentCollectionID INTEGER, collectionName TEXT, key TEXT);
        CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER);
        """
    )
    connection.executemany(
        "INSERT INTO itemTypes VALUES (?, ?)",
        [(1, "journalArticle"), (2, "attachment")],
    )
    connection.executemany(
        "INSERT INTO items VALUES (?, ?, ?, ?)",
        [
            (1, 1, "ABCD1234", "2026-07-10T10:00:00Z"),
            (2, 1, "EFGH5678", "2026-07-10T10:00:00Z"),
            (3, 2, "PDF00001", "2026-07-10T10:01:00Z"),
            (4, 2, "LINK0001", "2026-07-10T10:02:00Z"),
            (5, 2, "PDF00002", "2026-07-10T10:03:00Z"),
        ],
    )
    connection.execute("INSERT INTO fields VALUES (?, ?)", (1, "title"))
    connection.executemany(
        "INSERT INTO itemDataValues VALUES (?, ?)",
        [(1, "Publisher Full Text"), (2, "Linked Full Text"), (3, "Supplementary Material")],
    )
    connection.executemany(
        "INSERT INTO itemData VALUES (?, ?, ?)",
        [(3, 1, 1), (4, 1, 2), (5, 1, 3)],
    )
    connection.executemany(
        "INSERT INTO itemAttachments VALUES (?, ?, ?, ?, ?)",
        [
            (3, 1, 0, "application/pdf", "storage:paper.pdf"),
            (4, 1, 2, "application/pdf", "C:/linked/paper.pdf"),
            (5, 1, 0, "application/pdf", "storage:supplement.pdf"),
        ],
    )
    connection.commit()
    connection.close()
    return path
```

- [ ] **Step 2: 写只读与分页失败测试**

```python
import sqlite3

import pytest

from literature_pipeline.zotero.repository import ZoteroRepository
from tests.fixtures.zotero.build_fixture import build_zotero_db


def test_repository_opens_database_query_only(tmp_path) -> None:
    database = build_zotero_db(tmp_path / "zotero.sqlite")
    repository = ZoteroRepository(database)
    assert repository.connection.execute("PRAGMA query_only").fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError):
        repository.connection.execute("DELETE FROM items")


def test_keyset_cursor_orders_equal_timestamps_by_item_key(tmp_path) -> None:
    repository = ZoteroRepository(build_zotero_db(tmp_path / "zotero.sqlite"))
    first = repository.list_items(limit=1)
    second = repository.list_items(limit=1, cursor=first.next_cursor)
    assert [first.items[0].item_key, second.items[0].item_key] == ["ABCD1234", "EFGH5678"]
```

- [ ] **Step 3: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/integration/zotero/test_repository.py -v`

Expected: FAIL，缺少 repository 模块。

- [ ] **Step 4: 实现只读连接、schema 检查和 keyset cursor**

`schema.py` 集中保存必需表名、字段名和 SQL；`repository.py` 使用：

```python
import base64
import binascii
import json
import sqlite3
from pathlib import Path, PurePath

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError


def encode_cursor(date_modified: str, item_key: str) -> str:
    payload = json.dumps(
        {"cursor_version": 1, "date_modified": date_modified, "item_key": item_key},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> tuple[str, str]:
    try:
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        payload = json.loads(decoded.decode("utf-8"))
        if set(payload) != {"cursor_version", "date_modified", "item_key"}:
            raise ValueError("cursor fields differ")
        if payload["cursor_version"] != 1:
            raise ValueError("cursor version differs")
        return str(payload["date_modified"]), str(payload["item_key"])
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PipelineError(ErrorProblem(
            code=ErrorCode.INVALID_CURSOR,
            message="Cursor is invalid or incompatible.",
            suggestion="Restart pagination without a cursor.",
            retryable=False,
        )) from exc


def file_uri(path: PurePath) -> str:
    if not path.is_absolute():
        raise PipelineError(ErrorProblem(
            code=ErrorCode.ZOTERO_DB_UNREADABLE,
            message="Zotero database path must be absolute.",
            suggestion="Select zotero.sqlite again.",
            retryable=False,
        ))
    return path.as_uri()


def open_read_only(database: Path) -> sqlite3.Connection:
    try:
        uri = f"{file_uri(database.resolve(strict=True))}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 3000")
        return connection
    except (OSError, sqlite3.OperationalError) as exc:
        raise PipelineError(ErrorProblem(
            code=ErrorCode.ZOTERO_DB_UNREADABLE,
            message="Zotero database cannot be opened read-only.",
            suggestion="Check the configured database path and permissions.",
            retryable=True,
        )) from exc
```

附件查询 SQL 必须实际 join 父 item、attachment item、`itemAttachments` 和 title field，返回父文献 key、附件 key、附件标题、content type、stored filename（linked 时允许为 `None`）、`attachment_kind`、可推断主全文标记和可访问状态，并把 Zotero `linkMode` 映射为公开模型的 `stored`/`linked`；不得只在文字中声明这些字段。`ListItemResult.has_convertible_pdf` 只对存在 stored PDF 的文献为 true，linked-only 为 false。分页 SQL 固定：

```sql
WHERE i.itemTypeID != :attachment_type
  AND (
    :cursor_date IS NULL
    OR i.dateModified < :cursor_date
    OR (i.dateModified = :cursor_date AND i.key > :cursor_key)
  )
ORDER BY i.dateModified DESC, i.key ASC
LIMIT :limit_plus_one
```

- [ ] **Step 5: 增加 schema、cursor、特殊路径和查询限制测试并运行**

非法 cursor 测试捕获 `PipelineError` 并断言 `ErrorCode.INVALID_CURSOR`。URI builder 分别使用 `PureWindowsPath`/`PurePosixPath` 覆盖中文、空格、`#`、`?`、`%`、Windows drive；实际临时数据库再次验证 `mode=ro` 和 `PRAGMA query_only=1`。`limit` 仅允许 1..200，越界转换为 `INVALID_REQUEST`；schema 缺失和 SQLite OperationalError 分别映射稳定 `PipelineError`。

Run: `conda run -n literature_database python -m pytest tests/integration/zotero -v`

Expected: 所有测试通过；fixture 数据库文件 hash 在测试前后相同。

- [ ] **Step 6: 提交 Zotero repository**

```powershell
git add src/literature_pipeline/zotero tests/fixtures/zotero tests/integration/zotero
git commit -m "feat: read personal Zotero library"
```

### Task 4: Stored PDF AttachmentResolver

**Files:**
- Create: `src/literature_pipeline/zotero/attachments.py`
- Create: `tests/unit/zotero/test_attachments.py`

- [ ] **Step 1: 写路径安全和候选选择失败测试**

```python
from pathlib import Path
from typing import Literal

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import AttachmentCandidate
from literature_pipeline.zotero.attachments import choose_default, discover_all_pdf_candidates, validate_selected_candidate


def attachment_row(
    key: str,
    filename: str | None,
    content_type: str | None,
    *,
    title: str = "Full Text",
    kind: Literal["stored", "linked"] = "stored",
    parent_item_key: str = "ABCD1234",
    primary: bool = False,
) -> AttachmentCandidate:
    return AttachmentCandidate(
        parent_item_key=parent_item_key,
        attachment_key=key,
        title=title,
        content_type=content_type,
        stored_filename=filename,
        attachment_kind=kind,
        is_primary_full_text=primary,
        accessible=True,
    )


def test_discovers_by_mime_then_warns_about_extension(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    pdf = storage / "PDF00001" / "paper.bin"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.7\nfixture")
    rows = [attachment_row("PDF00001", "paper.bin", "application/pdf")]
    selected = choose_default(discover_all_pdf_candidates(rows))
    assert selected is not None
    result = validate_selected_candidate(storage, selected)
    assert result.attachment.source_path == pdf.resolve()
    assert result.warnings[0].code == WarningCode.PDF_METADATA_MISMATCH


def test_does_not_discover_magic_only_file() -> None:
    rows = [attachment_row("PDF00001", "paper.bin", "application/octet-stream")]
    assert discover_all_pdf_candidates(rows) == ()


def test_linked_full_text_never_becomes_default() -> None:
    rows = [
        attachment_row("LINK0001", None, "application/pdf", title="Publisher Full Text", kind="linked"),
        attachment_row("PDF00002", "supplement.pdf", "application/pdf", title="Supplementary Material"),
    ]
    candidates = discover_all_pdf_candidates(rows)
    assert choose_default(candidates).attachment_key == "PDF00002"


def test_linked_only_has_no_default() -> None:
    candidates = discover_all_pdf_candidates([
        attachment_row("LINK0001", None, "application/pdf", title="Full Text", kind="linked"),
    ])
    assert choose_default(candidates) is None


@pytest.mark.parametrize(
    "filename",
    ["../paper.pdf", "..\\paper.pdf", "C:/paper.pdf", "C:\\paper.pdf", "C:paper.pdf", "/tmp/paper.pdf", "\\\\server\\share\\paper.pdf", ".", ".."],
)
def test_rejects_escape_paths(tmp_path: Path, filename: str) -> None:
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(tmp_path / "storage", attachment_row("PDF00001", filename, "application/pdf"))
    assert exc_info.value.problem.code == ErrorCode.INVALID_STORED_ATTACHMENT_PATH


def test_rejects_non_pdf_magic(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    pdf = storage / "PDF00001" / "paper.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"not a pdf")
    with pytest.raises(PipelineError) as exc_info:
        validate_selected_candidate(storage, attachment_row("PDF00001", "paper.pdf", "application/pdf"))
    assert exc_info.value.problem.code == ErrorCode.PDF_SIGNATURE_INVALID
```

- [ ] **Step 2: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/zotero/test_attachments.py -v`

Expected: FAIL，缺少候选发现和内容确认接口。

- [ ] **Step 3: 实现 stored path 和 magic bytes 校验**

```python
from collections.abc import Iterable
from pathlib import Path, PurePosixPath, PureWindowsPath

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningCode, WarningProblem
from literature_pipeline.domain.models import AttachmentCandidate, ResolvedAttachment, SelectedAttachment


def discover_all_pdf_candidates(rows: Iterable[AttachmentCandidate]) -> tuple[AttachmentCandidate, ...]:
    candidates = [
        row
        for row in rows
        if row.content_type == "application/pdf"
        or (row.stored_filename is not None and Path(row.stored_filename).suffix.lower() == ".pdf")
    ]
    return tuple(sorted(candidates, key=candidate_sort_key))


def choose_default(candidates: Iterable[AttachmentCandidate]) -> AttachmentCandidate | None:
    convertible = tuple(row for row in candidates if row.attachment_kind == "stored")
    return min(convertible, key=candidate_sort_key, default=None)


def _validate_leaf(value: str, code: ErrorCode) -> None:
    windows = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if value in {"", ".", ".."} or "/" in value or "\\" in value or windows.drive or windows.is_absolute() or posix.is_absolute():
        raise PipelineError(ErrorProblem(code=code, message="Stored attachment path contains a path component.", suggestion="Repair the attachment in Zotero storage.", retryable=False))


def validate_selected_candidate(storage_root: Path, selected: AttachmentCandidate) -> ResolvedAttachment:
    if selected.attachment_kind != "stored":
        raise PipelineError(ErrorProblem(code=ErrorCode.UNSUPPORTED_ATTACHMENT_TYPE, message="Linked PDFs cannot be converted in Phase 1.", suggestion="Store the PDF in Zotero and select the stored attachment.", retryable=False))
    if selected.stored_filename is None:
        raise PipelineError(ErrorProblem(code=ErrorCode.INVALID_STORED_ATTACHMENT_PATH, message="Stored attachment has no filename.", suggestion="Repair the attachment in Zotero storage.", retryable=False))
    _validate_leaf(selected.attachment_key, ErrorCode.INVALID_ATTACHMENT_KEY)
    _validate_leaf(selected.stored_filename, ErrorCode.INVALID_STORED_ATTACHMENT_PATH)
    mime_pdf = selected.content_type == "application/pdf"
    extension_pdf = Path(selected.stored_filename).suffix.lower() == ".pdf"
    if not (mime_pdf or extension_pdf):
        raise PipelineError(ErrorProblem(code=ErrorCode.UNSUPPORTED_ATTACHMENT_TYPE, message="Attachment was not discovered as a PDF candidate.", suggestion="Select a stored attachment with PDF MIME or .pdf extension.", retryable=False))
    root = storage_root.resolve(strict=True)
    attachment_dir = (root / selected.attachment_key).resolve(strict=True)
    if not attachment_dir.is_relative_to(root):
        raise PipelineError(ErrorProblem(code=ErrorCode.ATTACHMENT_PATH_ESCAPE, message="Attachment directory escapes Zotero storage.", suggestion="Move the PDF back into Zotero storage.", retryable=False))
    candidate = (attachment_dir / selected.stored_filename).resolve(strict=True)
    if not candidate.is_relative_to(attachment_dir):
        raise PipelineError(ErrorProblem(code=ErrorCode.ATTACHMENT_PATH_ESCAPE, message="Attachment file escapes its storage directory.", suggestion="Repair the stored attachment.", retryable=False))
    if not candidate.is_file():
        raise PipelineError(ErrorProblem(code=ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE, message="Stored PDF is not accessible.", suggestion="Verify Zotero attachment storage.", retryable=True))
    with candidate.open("rb") as stream:
        signature = stream.read(5)
    if signature != b"%PDF-":
        raise PipelineError(ErrorProblem(code=ErrorCode.PDF_SIGNATURE_INVALID, message="Selected attachment does not begin with %PDF-.", suggestion="Select a valid PDF attachment.", retryable=False))
    warning = None if mime_pdf == extension_pdf else WarningProblem(code=WarningCode.PDF_METADATA_MISMATCH, message="PDF MIME and extension metadata differ.", suggestion="Correct the attachment metadata in Zotero.")
    attachment = SelectedAttachment(**selected.model_dump(), source_path=candidate)
    warnings = () if warning is None else (warning,)
    return ResolvedAttachment(attachment=attachment, warnings=warnings)
```

`candidate_sort_key` 只使用公开模型中真实存在的字段，排序固定为：`is_primary_full_text=True` 优先；标题包含 `publisher version` 或 `full text` 等主全文提示时优先；`supplementary`、`supporting information`、`appendix`、`附件`、`补充材料` 降权；最后按 NFC + casefold 规范化标题和 attachment key 排序。inspect-item 可展示 `discover_all_pdf_candidates()` 的 stored/linked 全集，但只有 `choose_default()` 的 stored 结果能设置 `selected_by_default=True`；linked 不参与 stored 默认排序。测试覆盖 linked full text + stored supplementary 时 stored 仍默认、linked-only 无默认且 `has_convertible_pdf=false`、主全文优先、supplementary 降权、相同标题 tie-breaker、四行 warning 矩阵、symlink/junction/reparse-point 逃逸和 override；override linked 返回 `UNSUPPORTED_ATTACHMENT_TYPE`，override 其他父文献返回 `INVALID_REQUEST`。

正式函数从 `collections.abc` 导入 `Iterable`，并在公开边界捕获 `OSError`、`RuntimeError` 和平台路径解析错误，统一转换为 `PipelineError(PDF_ATTACHMENT_NOT_ACCESSIBLE | INVALID_STORED_ATTACHMENT_PATH | ATTACHMENT_PATH_ESCAPE)`；不得把 filesystem 原生异常泄漏给 orchestrator。

- [ ] **Step 4: 运行 AttachmentResolver 测试**

Run: `conda run -n literature_database python -m pytest tests/unit/zotero/test_attachments.py -v`

Expected: 所有参数化用例通过。

- [ ] **Step 5: 提交附件解析器**

```powershell
git add src/literature_pipeline/zotero/attachments.py tests/unit/zotero/test_attachments.py
git commit -m "feat: resolve safe Zotero stored PDFs"
```

### Task 5: Frontmatter、Manifest 和增量模型指纹缓存

**Files:**
- Create: `src/literature_pipeline/vault/__init__.py`
- Create: `src/literature_pipeline/vault/frontmatter.py`
- Create: `src/literature_pipeline/vault/manifest.py`
- Create: `src/literature_pipeline/conversion/__init__.py`
- Create: `src/literature_pipeline/conversion/model_fingerprint.py`
- Create: `src/literature_pipeline/conversion/source_snapshot.py`
- Create: `tests/unit/vault/test_frontmatter.py`
- Create: `tests/unit/vault/test_manifest.py`
- Create: `tests/unit/conversion/test_model_fingerprint.py`
- Create: `tests/unit/conversion/test_source_snapshot.py`

- [ ] **Step 1: 写 frontmatter body-preservation 测试**

```python
import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.vault.frontmatter import replace_frontmatter, split_article


def test_replace_frontmatter_preserves_body_bytes() -> None:
    article = b"---\ntitle: Old\n---\n\nBody\n\n"
    before = split_article(article).body
    updated = replace_frontmatter(article, {"title": "中文: 标题", "authors": ["A"]})
    after = split_article(updated).body
    assert after == before
    assert updated.startswith(b"---\n")


def test_serialized_frontmatter_has_exact_body_separator() -> None:
    frontmatter_bytes = serialize_frontmatter({"title": "Paper"})
    article_bytes = frontmatter_bytes + b"\n" + b"Body\n"
    assert frontmatter_bytes.endswith(b"---\n")
    assert b"---\n\nBody\n" in article_bytes
    assert b"---\n\n\nBody\n" not in article_bytes


def test_missing_or_broken_frontmatter_fails() -> None:
    with pytest.raises(PipelineError) as exc_info:
        split_article(b"Body only")
    assert exc_info.value.problem.code == ErrorCode.FRONTMATTER_PARSE_FAILED
```

- [ ] **Step 2: 写模型缓存增量哈希测试**

```python
from pathlib import Path

from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache
from literature_pipeline.domain.models import ModelRoot


def test_second_resolve_reuses_cached_file_hashes(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    (model / "model.safetensors").write_bytes(b"weights")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    first = cache.resolve("marker-model", roots)
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", roots)
    assert second == first
    spy.assert_not_called()


def test_changed_file_only_rehashes_that_file(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    config = model / "config.json"
    weights = model / "model.safetensors"
    config.write_text("{}", encoding="utf-8")
    weights.write_bytes(b"weights")
    cache = ModelFingerprintCache(tmp_path / "state")
    roots = (ModelRoot(root_id="layout", path=model),)
    cache.resolve("marker-model", roots)
    config.write_text('{"revision":2}', encoding="utf-8")
    spy = mocker.spy(cache, "_hash_file")
    cache.resolve("marker-model", roots)
    assert [call.args[0].name for call in spy.call_args_list] == ["config.json"]


def test_same_relative_path_in_two_roots_does_not_collide(tmp_path: Path, mocker) -> None:
    layout = tmp_path / "layout"
    recognition = tmp_path / "recognition"
    layout.mkdir()
    recognition.mkdir()
    (layout / "config.json").write_text('{"model":"layout"}', encoding="utf-8")
    (recognition / "config.json").write_text('{"model":"recognition"}', encoding="utf-8")
    roots = (ModelRoot(root_id="layout", path=layout), ModelRoot(root_id="recognition", path=recognition))
    cache = ModelFingerprintCache(tmp_path / "state")
    first = cache.resolve("marker-model", roots)
    (layout / "config.json").write_text('{"model":"layout-v2"}', encoding="utf-8")
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", roots)
    assert first != second
    assert [call.args[0] for call in spy.call_args_list] == [layout / "config.json"]
```

`tests/unit/conversion/test_source_snapshot.py` 覆盖正常 snapshot、hash 期间文件变化后重试一次、第二次仍变化时返回结构化错误，以及相同 size/mtime 但内容不同得到不同 sha256。

- [ ] **Step 3: 运行测试并确认失败**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/vault tests/unit/conversion/test_model_fingerprint.py -v
```

Expected: FAIL，缺少 frontmatter、manifest、fingerprint 和 source snapshot 模块。

- [ ] **Step 4: 实现稳定 YAML、Manifest 校验和缓存算法**

Frontmatter 使用 `yaml.safe_load`/`safe_dump(sort_keys=False, allow_unicode=True)`，先定位两个独立的 `---\n` 分隔符，再原样拼接 body bytes。`serialize_frontmatter()` 返回开始分隔符、YAML、结束分隔符和末尾恰好一个 LF，不包含 body 前的空白行；调用方固定执行 `frontmatter_bytes + b"\n" + body_bytes`，因此 serializer 与插入分隔共同形成固定 `---\n\n` 边界。Windows 输入统一为 LF；测试覆盖普通 body 前恰好两个 LF且无额外空行、空 body、body 本身以 LF 开头时第三个 LF 属于未修改的 body，以及 metadata refresh 前后 body bytes 不变。Manifest 使用 Pydantic `extra="forbid"`，原子写入只允许 staging。

YAML、UTF-8 和 Pydantic validation 原生异常在 frontmatter/manifest 公开边界转换为 `PipelineError(FRONTMATTER_PARSE_FAILED | MARKER_OUTPUT_INVALID)`。`ManifestStore` 只负责 load、parse、migrate、serialize、manifest schema validation 和 manifest internal field validation；公开接口为 `load()`、`serialize()`、`validate_manifest()`。它不得读取 article body、计算 article/body hash、访问 assets、解析 Markdown 引用或检查 generated 路径/symlink；generated 文件系统完整性统一留给 Task 8 的 `GeneratedOutputValidator`。ManifestStore 单元测试用受监控的 filesystem fixture 断言除 `manifest.json` 外不访问 article/assets，并且全文不提供第二个 output validation 接口。

模型缓存核心算法：

```python
def resolve(self, model_id: str, roots: tuple[ModelRoot, ...], force_rehash: bool = False) -> str:
    snapshot = self._scan_metadata(model_id, roots)
    cached = None if force_rehash else self._load_valid_cache(snapshot.model_set_key)
    entries = []
    for file in snapshot.files:
        key = (file.root_id, file.relative_path)
        previous = cached.by_key.get(key) if cached else None
        if previous is not None and previous.identity_tuple == file.identity_tuple:
            digest = previous.sha256
        else:
            digest = self._stable_hash(file.absolute_path)
        entries.append(file.with_sha256(digest))
    aggregate = self._aggregate(model_id, entries)
    self._atomic_write(snapshot.model_set_key, model_id, entries, aggregate)
    return f"cache-sha256:{aggregate}"
```

`_scan_metadata()` 按 `root_id` 排序，每个 entry 都保存 `root_id`，缓存和内存索引的唯一键固定为 `(root_id, relative_path)`；root_id 使用 Marker artifact key 或稳定逻辑名称，不包含绝对路径，root_id 变化必须改变 aggregate。两个 root 同时存在 `config.json` 时必须产生两个 entry，不得由 `by_path` 覆盖。`_stable_hash()` 必须执行 hash 前后 stat；变化时重试一次。`_atomic_write()` 使用 `.tmp`、flush、`os.fsync()`、`os.replace()`。缓存解析、schema 或 aggregate 校验失败按 cache miss 重建。

同一 Task 实现 source 唯一快照入口：

```python
def snapshot_source_pdf(path: Path) -> SourceSnapshot:
    for attempt in range(2):
        before = stat_identity(path)
        digest = sha256_stream(path)
        after = stat_identity(path)
        if before == after:
            return SourceSnapshot(size=after.size, mtime_ns=after.mtime_ns, sha256=digest)
    raise PipelineError(ErrorProblem(
        code=ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
        message="Source PDF changed while it was being read.",
        suggestion="Wait for Zotero synchronization to finish and retry.",
        retryable=True,
    ))
```

`stat_identity()` 比较 size、mtime_ns 和平台可用的 file identity。该 `SourceSnapshot` 是增量决策、OutputBuilder、ManifestBuilder、recovery source context 与 frontmatter source hash 的唯一输入；后续组件不得重新 stat 或 hash PDF。

`resolve()` 捕获文件读取、stat、JSON、fsync 和 replace 的原生异常；安全重建仍失败时只抛 `PipelineError(CONVERTER_FINGERPRINT_INVALID)`。缓存损坏不得向 CLI 泄漏 `OSError`/JSON exception，也不得使用旧 aggregate 继续 skip。

- [ ] **Step 5: 增加 Manifest 决策表测试**

参数化覆盖：source hash 变化、attachment identity 变化、converter fingerprint 变化、metadata-only 变化、article/body hash 不一致、资源缺失、全部一致 skip。断言返回枚举只允许 `FULL_CONVERSION`、`METADATA_REFRESH`、`SKIP`、`REPORT_ONLY`。

同一测试阶段完整覆盖 frontmatter/metadata fingerprint：条件字段为 `None` 时省略；authors、collection keys/paths 永远为数组；DOI trim；中文、冒号、引号、换行；稳定字段顺序、UTF-8、LF、frontmatter 后固定一个空行；collection 输入顺序不同得到相同 fingerprint；authors 顺序保留。以单一 `FRONTMATTER_SOURCE_FIELDS` 映射驱动 frontmatter 和 fingerprint，测试断言每个写入字段都在 fingerprint payload 中，新增可选字段但未加入映射时测试失败。

- [ ] **Step 6: 运行单元测试和类型检查**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/vault tests/unit/conversion/test_model_fingerprint.py tests/unit/conversion/test_source_snapshot.py -v
conda run -n literature_database ruff check src/literature_pipeline/vault src/literature_pipeline/conversion tests/unit/vault tests/unit/conversion
conda run -n literature_database mypy src/literature_pipeline/vault src/literature_pipeline/conversion
```

Expected: 所有测试通过；第二次缓存读取未调用 `_hash_file`。

- [ ] **Step 7: 提交 Manifest 与模型指纹**

```powershell
git add src/literature_pipeline/vault src/literature_pipeline/conversion/model_fingerprint.py src/literature_pipeline/conversion/source_snapshot.py tests/unit/vault tests/unit/conversion
git commit -m "feat: add manifests and converter fingerprints"
```

### Task 6: Marker runtime、模型指纹与 MarkerAdapter

**Files:**
- Create: `src/literature_pipeline/conversion/marker_adapter.py`
- Modify: `src/literature_pipeline/conversion/model_fingerprint.py`
- Create: `src/literature_pipeline/conversion/markdown.py`
- Create: `src/literature_pipeline/conversion/temp_workdir.py`
- Create: `tests/fixtures/marker/build_minimal_pdf.py`
- Create: `tests/fixtures/marker/rendered_output.py`
- Create: `tests/unit/conversion/test_marker_adapter.py`
- Create: `tests/unit/conversion/test_markdown.py`
- Create: `tests/unit/conversion/test_temp_workdir.py`
- Create: `tests/marker/test_marker_compatibility.py`
- Create: `tests/marker/test_real_marker.py`

- [ ] **Step 1: 写 Marker 延迟加载测试**

```python
from pathlib import Path

from literature_pipeline.conversion.marker_adapter import MarkerAdapter
from literature_pipeline.conversion.temp_workdir import TempWorkdir
from literature_pipeline.domain.contracts import TempWorkdirKind
from literature_pipeline.domain.models import MarkerRuntimeDescriptor, ModelRoot


def test_adapter_loads_converter_once_for_batch(mocker, tmp_path: Path, lock_identity) -> None:
    factory = mocker.Mock()
    factory.return_value.return_value = object()
    extractor = mocker.Mock(return_value=("# Paper", {}, {"image.png": b"png"}))
    adapter = MarkerAdapter(
        options={"output_format": "markdown"},
        runtime_inspector=mocker.Mock(),
        fingerprint_cache=mocker.Mock(),
        converter_factory=factory,
        output_extractor=extractor,
        runtime_descriptor_factory=lambda: MarkerRuntimeDescriptor(
            package_version="test",
            model_id="fake-model",
            model_roots=(ModelRoot(root_id="fake-layout", path=tmp_path / "fake-model"),),
            effective_options={"output_format": "markdown"},
        ),
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.7\nfixture")
    run_workdir = TempWorkdir.create("run", lock_identity, kind=TempWorkdirKind.MARKER_WORKDIR, temp_root=tmp_path)
    first_workdir = run_workdir.item_marker_dir("ABCD1234")
    second_workdir = run_workdir.item_marker_dir("EFGH5678")
    adapter.convert(pdf, first_workdir)
    adapter.convert(pdf, second_workdir)
    assert factory.call_count == 1
    assert extractor.call_count == 2


def test_fake_descriptor_identity_does_not_call_runtime_inspector(fake_adapter, runtime_inspector) -> None:
    fake_adapter.identity()
    runtime_inspector.describe.assert_not_called()


def test_real_artifact_identity_inspects_once(real_path_adapter, runtime_inspector, fingerprint_cache) -> None:
    first = real_path_adapter.identity()
    second = real_path_adapter.identity()
    assert first == second
    runtime_inspector.describe.assert_called_once()
    fingerprint_cache.resolve.assert_called_once_with(
        first.model_id,
        runtime_inspector.describe.return_value.model_roots,
        force_rehash=False,
    )
```

同一 Task 实现 `TempWorkdir.create(run_id, lock_identity: LockIdentity | None, kind, temp_root=None)`、原子 owner metadata、marker kind 专用的 `item_marker_dir()` 和 best-effort cleanup，owner kind 只接受 Task 2 的 `MARKER_WORKDIR`/`DIAGNOSTIC_WORKDIR`。marker kind 强制要求有效 lock identity；只读的 doctor full 可用 `lock_identity=None` 创建 diagnostic kind，但仍写进程身份 owner。Task 6 单元测试两类 owner 的完整 schema，Task 12 的 Cleaner 只消费该已冻结协议。第一个测试步骤还创建 `build_minimal_pdf.py`，使用 ReportLab `canvas.Canvas` 生成合法一页 PDF；禁止用只有 `%PDF-` 文本头的伪 PDF。

- [ ] **Step 2: 写 Markdown AST 和 asset 安全测试**

```python
import pytest

from literature_pipeline.conversion.markdown import MarkerMarkdownNormalizer
from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import ExternalImagePolicy, MarkerAsset


def test_code_fence_image_syntax_is_ignored(tmp_path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize("```md\n![x](../escape.png)\n```", ())
    assert "![x](../escape.png)" in result.markdown


def test_html_and_obsidian_images_become_canonical_markdown(tmp_path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "a b.png").write_bytes(b"png")
    result = MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(
        '<img src="assets/a%20b.png">\n![[assets/a b.png]]',
        (MarkerAsset(original_name="a b.png", content=b"png", source_index=0),),
    )
    assert result.markdown.count("![") == 2
    assert result.missing_assets == ()


@pytest.mark.parametrize(
    "target",
    ["../x.png", "C:/x.png", "C:\\x.png", "file:///tmp/x.png", "assets/x.png?q=1"],
)
def test_unsafe_local_targets_are_rejected(target: str) -> None:
    normalizer = MarkerMarkdownNormalizer(
        external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
    )
    with pytest.raises(PipelineError) as exc_info:
        normalizer.normalize(f"![x]({target})", ())
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


@pytest.mark.parametrize("target", ["https://example.test/a.png", "http://example.test/a.png"])
def test_external_image_policy_allow_and_reject(target: str) -> None:
    allowed = MarkerMarkdownNormalizer(ExternalImagePolicy.ALLOW_WITH_WARNING).normalize(f"![x]({target})", ())
    assert allowed.warnings[0].code == WarningCode.EXTERNAL_ASSET_REFERENCE
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(ExternalImagePolicy.REJECT).normalize(f"![x]({target})", ())
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID


@pytest.mark.parametrize("policy", list(ExternalImagePolicy))
def test_file_url_is_always_rejected(policy: ExternalImagePolicy) -> None:
    with pytest.raises(PipelineError) as exc_info:
        MarkerMarkdownNormalizer(policy).normalize("![x](file:///tmp/x.png)", ())
    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID
```

- [ ] **Step 3: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/conversion/test_marker_adapter.py tests/unit/conversion/test_markdown.py -v`

Expected: FAIL，模块尚未实现。

- [ ] **Step 4: 实现 Marker 适配器**

```python
from collections.abc import Callable
from pathlib import Path
from typing import Any

from literature_pipeline.domain.models import MarkerResult


class MarkerAdapter:
    def __init__(
        self,
        options: dict[str, object],
        runtime_inspector: MarkerRuntimeInspector,
        fingerprint_cache: ModelFingerprintCache,
        converter_factory: Callable[[], Any] | None = None,
        output_extractor: Callable[[Any], tuple[str, dict[str, object], dict[str, bytes]]] | None = None,
        runtime_descriptor_factory: Callable[[], MarkerRuntimeDescriptor] | None = None,
    ) -> None:
        self._options = options
        self._runtime_inspector = runtime_inspector
        self._fingerprints = fingerprint_cache
        self._converter_factory = converter_factory
        self._output_extractor = output_extractor
        self._runtime_descriptor_factory = runtime_descriptor_factory
        self._converter: Any | None = None
        self._runtime_descriptor: MarkerRuntimeDescriptor | None = None
        self._identity: ConverterIdentity | None = None

    def _load_runtime(self) -> None:
        if self._converter is not None:
            return
        try:
            with self._third_party_output_guard():
                if self._converter_factory is None:
                    from marker.config.parser import ConfigParser
                    from marker.converters.pdf import PdfConverter
                    from marker.models import create_model_dict
                    from marker.output import text_from_rendered

                    parser = ConfigParser(self._options)
                    artifacts = create_model_dict()
                    self._runtime_descriptor = self._runtime_inspector.describe(
                        artifacts=artifacts,
                        package_version=version("marker-pdf"),
                        effective_options=self._options,
                    )
                    self._converter_factory = lambda: PdfConverter(
                        config=parser.generate_config_dict(), artifact_dict=artifacts,
                        processor_list=parser.get_processors(), renderer=parser.get_renderer(),
                        llm_service=parser.get_llm_service(),
                    )
                    self._output_extractor = text_from_rendered
                self._converter = self._converter_factory()
                if self._runtime_descriptor is None and self._runtime_descriptor_factory is not None:
                    self._runtime_descriptor = self._runtime_descriptor_factory()
        except ImportError as exc:
            raise marker_error(ErrorCode.MARKER_NOT_AVAILABLE, exc) from exc
        except PipelineError:
            raise
        except Exception as exc:
            raise marker_error(ErrorCode.MARKER_MODEL_LOAD_FAILED, exc) from exc

    def identity(self, *, force_rehash: bool = False) -> ConverterIdentity:
        self._load_runtime()
        if self._runtime_descriptor is None:
            raise marker_error(ErrorCode.MODEL_IDENTITY_UNAVAILABLE)
        if self._identity is not None and not force_rehash:
            return self._identity
        revision = self._fingerprints.resolve(
            self._runtime_descriptor.model_id,
            self._runtime_descriptor.model_roots,
            force_rehash=force_rehash,
        )
        self._identity = build_converter_identity(self._runtime_descriptor, revision)
        return self._identity

    def convert(self, pdf_path: Path, workdir: Path) -> MarkerResult:
        self._load_runtime()
        if self._output_extractor is None:
            raise marker_error(ErrorCode.MARKER_OUTPUT_INVALID)
        try:
            validated_workdir = require_controlled_item_workdir(workdir)
            with self._third_party_output_guard(), self._marker_workdir_guard(validated_workdir):
                rendered = self._converter(str(pdf_path))
                markdown, metadata, images = self._output_extractor(rendered)
            return MarkerResult(markdown=markdown, metadata=metadata, images=self._encode_images(images))
        except PipelineError:
            raise
        except Exception as exc:
            raise marker_error(ErrorCode.MARKER_CONVERSION_FAILED, exc) from exc
```

`MarkerRuntimeInspector.describe()` 只检查 `create_model_dict()` 返回的实际已加载 artifact：从 artifact 或其 `.model` 的 config 读取 `_name_or_path` 和 `_commit_hash`。每个 root 使用 artifact key 作为 `ModelRoot.root_id`；Hugging Face repo ID 使用已加载 repo ID/commit 定位 snapshot，不发起网络请求。fake converter 路径由 `runtime_descriptor_factory` 直接提供 descriptor，必须断言 `runtime_inspector.describe()` 未调用；real/artifact 路径不使用 descriptor factory，必须断言 inspector 只调用一次。两种 identity 测试不得混用预期。

`_marker_workdir_guard()` 验证 workdir 位于 `<system-temp>/literature-pipeline/<run-id>/<item-key>/marker/`，将 compatibility probe 已证明可配置的临时/output/cache-scratch 路径指向该目录，并在 finally 恢复进程环境；模型缓存根不迁移。项目只保证流水线显式创建的转换工作文件位于受控 workdir，第三方模型缓存遵循 Marker/Hugging Face 官方缓存机制，不承诺无法验证的“全部临时文件”均可重定向。fake converter 测试记录收到的 workdir，断言两个 item 使用不同目录、同一 batch 仍复用一个 converter，且临时输出不在 Vault。

`model_id` 固定为 `marker-runtime:<sha256>`：digest 输入是按 artifact key 排序的 `{artifact_key, repo_id_or_local_kind, commit_hash_or_null}` 稳定 JSON，不包含绝对本机路径；实际 root 路径只传给 ModelFingerprintCache，其变化通过 model-set-key 和内容 revision 体现。

普通 `convert`/`convert-batch` 首次调用 `identity()` 时允许 Marker 按官方默认行为下载缺失模型；普通 `doctor`、所有 unit/integration 测试和未授权的 `doctor --full` 不得触发下载。`doctor --full --allow-model-download` 可主动完成下载和验证。`_third_party_output_guard()` 同时重定向 Python `sys.stdout` 和可用时的 OS fd 1 到 stderr，覆盖 Marker、PyTorch、Hugging Face 和原生扩展输出；退出时在 finally 恢复。CLI Writer 写入启动时 `os.dup(1)` 得到的独立协议 stream，不受临时 fd 重定向影响。测试在 fake converter 内同时执行 `print("noise")` 和 `os.write(1, b"native-noise\n")`，断言二者只在 stderr/log，stdout 仍逐行是协议 JSONL。

`Settings.allow_external_images` 映射为 `ExternalImagePolicy.ALLOW_WITH_WARNING` 或 `ExternalImagePolicy.REJECT`，composition root 以构造参数注入 `MarkerMarkdownNormalizer`。`build_converter_identity()` 对 Settings 已规范化的 options JSON 与 `external_image_policy` 一起做稳定 UTF-8 JSON 编码并计算 `config_hash`，同一 canonical payload 参与完整 fingerprint。测试必须证明键顺序变化不改变 config hash，任一 option 内容或 external-image policy 变化都会改变 config hash 和 `fingerprint_sha256`，防止相同 PDF/Marker 在策略改变后错误 skip。

```python
external_image_policy = (
    ExternalImagePolicy.ALLOW_WITH_WARNING
    if settings.allow_external_images
    else ExternalImagePolicy.REJECT
)
normalizer = MarkerMarkdownNormalizer(external_image_policy)
```

- [ ] **Step 5: 实现 parser 驱动的 Markdown 规范化**

`NormalizedMarkdown` 只包含 `markdown`/`body_bytes`、canonical `assets`、`missing_assets` 和 `warnings`；不得包含 `unsafe_asset_references` 或以其他字段表达“危险引用但继续转换”。实现 `MarkerMarkdownNormalizer.__init__(external_image_policy)` 与 `normalize(markdown, assets) -> NormalizedMarkdown`：使用 `MarkdownIt("commonmark")` 解析 Markdown token；HTML token 交给 `BeautifulSoup(html_fragment, "html.parser")`；Obsidian embed 通过 markdown-it 自定义 inline rule 转成 image token。HTTP/HTTPS 在 allow 策略下保留并产生 `EXTERNAL_ASSET_REFERENCE`，在 reject 策略下抛 `MARKER_OUTPUT_INVALID`；`file://`、绝对/drive 本地路径、含 query 的本地路径和 `../` escaping path 在两种策略下都立即抛以下固定错误，不得返回正常结果：

```python
raise PipelineError(
    ErrorProblem(
        code=ErrorCode.MARKER_OUTPUT_INVALID,
        message="Markdown contains an unsafe local asset reference.",
        suggestion="Remove absolute, file://, query-bearing, or escaping asset references.",
        retryable=False,
    )
)
```

该组件只负责图片映射、canonical asset 命名、HTML/Obsidian 转换与 external warning，不读取 generated，也不判断最终 orphan asset。对解析后的 URL 做一次 percent-decode、`\` 转 `/`、移除 fragment；query 必须在移除前判定并拒绝，不得把 query-bearing 本地路径规范化成安全路径；不得对全文使用图片正则扫描。生成后 article/body/hash、asset existence、path containment、symlink/reparse-point 和 orphan asset 校验由 Task 8 的 `GeneratedOutputValidator` 负责。`unsafe_asset_references` 只允许出现在 `GeneratedOutputValidator` 的 verify/report-only 只读结果，用于诊断已有文件，绝不参与转换阶段放行或 promotion。

- [ ] **Step 6: 运行无模型单元测试**

Run: `conda run -n literature_database python -m pytest tests/unit/conversion -v -m "not marker"`

Expected: 单元测试通过且不创建 Marker 模型缓存目录；fake converter 的 `convert()` 可复用同一实例，`identity()` 连续调用只 inspect/hash 一次，`force_rehash=True` 触发 fingerprint cache 重新解析。

- [ ] **Step 7: 运行 Marker 1.10.2 compatibility probe 与显式 smoke test**

`tests/marker/test_marker_compatibility.py` 锁定 Marker 1.10.2，实测 `PdfConverter` 构造参数、`ConfigParser` 可用字段、`output_dir` 是否生效、artifact dict 结构、artifact config 的 `_name_or_path`/`_commit_hash`，并记录实际转换期间产生的文件位置。探针结果决定 `huggingface-hub` 和 `Pillow` 的最终直接依赖版本范围；凡生产代码直接 import 的包都必须在 `pyproject.toml` 直接声明，不依赖 Marker 的传递依赖。`tests/marker/test_real_marker.py` 必须带 `@pytest.mark.marker`，先调用 `build_minimal_pdf.py` 生成合法 PDF，再断言 Markdown 非空、图片映射可序列化。模型不存在时由测试明确 skip，只有设置 `LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD=1` 才允许下载。

Run:

```powershell
conda run -n literature_database python -m pip install -e ".[marker]"
$env:LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD='1'
conda run -n literature_database python -m pytest tests/marker/test_marker_compatibility.py tests/marker/test_real_marker.py -v -m marker
```

Expected: compatibility probe 与 smoke test 通过；生成的 Markdown 不包含绝对 PDF、staging 或 Python 临时路径，并形成可验证的受控 workdir 能力记录。模型指纹测试还必须覆盖文件新增/删除、缓存 JSON 损坏、模型根变化、hash 期间文件变化、并发确定性、external-image policy 变化和 `force_rehash=True`。

- [ ] **Step 8: 提交 Marker 边界**

```powershell
git add src/literature_pipeline/conversion tests/fixtures/marker tests/unit/conversion tests/marker
git commit -m "feat: adapt Marker and normalize markdown"
```

### Task 7: 最小事务启动与 staging journal

**Files:**
- Create: `src/literature_pipeline/vault/paths.py`
- Create: `src/literature_pipeline/vault/transaction.py`
- Create: `tests/unit/vault/test_paths.py`
- Create: `tests/unit/vault/test_transaction_begin.py`

- [ ] **Step 1: 写首次 item root、begin 顺序与失败测试**

```python
def test_begin_creates_item_root_for_first_import(transaction_manager, vault, lock) -> None:
    item_dir = vault / "_items" / "ABCD1234"
    assert not item_dir.exists()

    handle = transaction_manager.begin(
        vault, "ABCD1234", "r1", TransactionOperation.FULL_CONVERSION, lock,
    )

    assert item_dir.is_dir()
    assert (item_dir / ".transaction.json").is_file()
    assert handle.staging_dir.is_dir()


def test_begin_writes_journal_before_creating_staging(transaction_manager, vault, lock, mocker) -> None:
    item_dir = vault / "_items" / "ABCD1234"
    original_mkdir = Path.mkdir

    def assert_journal_then_mkdir(path: Path, *args, **kwargs) -> None:
        if path.name.startswith(".staging-"):
            assert (item_dir / ".transaction.json").is_file()
        original_mkdir(path, *args, **kwargs)

    mocker.patch.object(Path, "mkdir", autospec=True, side_effect=assert_journal_then_mkdir)
    handle = transaction_manager.begin(vault, "ABCD1234", "r1", TransactionOperation.FULL_CONVERSION, lock)
    assert handle.staging_dir == item_dir / ".staging-r1"


def test_begin_staging_mkdir_failure_keeps_recovery_evidence(transaction_manager, vault, lock, mocker) -> None:
    item_dir = vault / "_items" / "ABCD1234"
    mocker.patch.object(transaction_manager, "_mkdir_staging", side_effect=OSError("disk"))
    with pytest.raises(PipelineError):
        transaction_manager.begin(vault, "ABCD1234", "r1", TransactionOperation.FULL_CONVERSION, lock)
    assert (item_dir / ".transaction.json").is_file()
```

同组测试还必须覆盖：空 item key、`.`、`..`、`../x`、含 `/`、含反斜杠、drive/绝对路径和不匹配 `^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$` 的 Zotero item key 均拒绝；`_items` 或其父路径为 symlink/junction/reparse escape；output root 不可写；item root mkdir 失败返回 `OUTPUT_ROOT_NOT_WRITABLE` 或 `PATH_OUTSIDE_VAULT`；journal 原子写失败保留安全空 item root、返回 `TRANSACTION_JOURNAL_WRITE_FAILED` 且不创建 staging；staging mkdir 失败保留 journal；已有活动 journal 拒绝 begin；空 item root 可由后续 begin 安全复用；run_id 与 `.staging-<run-id>` 一致；未持有正确锁时拒绝；`mark_staging_validated()` 从 `staging_created` 更新 journal，以及不同 run_id/operation/item_dir/staging_dir 的非当前 handle 不能更新 journal。

- [ ] **Step 2: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/vault/test_paths.py tests/unit/vault/test_transaction_begin.py -v`

Expected: FAIL，最小 transaction 模块尚不存在。

- [ ] **Step 3: 实现最小 begin 与 validated 状态**

```python
class TransactionManager:
    def begin(
        self,
        vault: Path,
        item_key: str,
        run_id: str,
        operation: TransactionOperation,
        lock: LockIdentity,
    ) -> TransactionHandle: ...

    def mark_staging_validated(
        self,
        handle: TransactionHandle,
        lock: LockIdentity,
    ) -> None: ...
```

`TransactionManager.begin()` 是首次导入 item root 的唯一创建者。固定顺序为：验证 `LockIdentity` 与磁盘上的活动锁所有权 -> 验证 vault/output root -> 验证 `item_key` 匹配 `^[23456789ABCDEFGHIJKLMNPQRSTUVWXYZ]{8}$` 且是安全 leaf（非 `.`/`..`、无 `/` 或 `\`、无 drive、非绝对路径）-> 计算 `<vault>/_items/<item-key>` -> 验证 `_items`、父目录及 real path 无 symlink/junction/reparse escape -> `mkdir item_dir` -> 平台支持时 fsync 父目录 -> 确认无活动 journal -> 原子写 `journal(state=staging_created)` -> 创建 `.staging-<run-id>` -> 返回 `TransactionHandle`。`_write_journal()` 使用同目录 tmp、flush、fsync、`os.replace()`；item root 创建失败映射为 `OUTPUT_ROOT_NOT_WRITABLE` 或 `PATH_OUTSIDE_VAULT`，journal 写失败保留安全空 item root且不得创建 staging，staging mkdir 失败必须保留 journal。首次导入与已有 item 复用同一流程。Task 7 直接验证锁文件 metadata，不依赖尚未实现的 `SimpleWriteLock` 类；测试 fixture 写入真实锁 metadata，而不是绕过所有权检查。

`mark_staging_validated()` 重新验证磁盘锁、journal 与完整 handle identity，只允许当前 `staging_created` handle 原子更新为 `staging_validated`。本 Task 暂不实现 backup move、promotion、rollback、completed-invalid recovery 或完整恢复矩阵，这些保留到 Task 9。

- [ ] **Step 4: 运行并提交最小事务启动**

```powershell
conda run -n literature_database python -m pytest tests/unit/vault/test_paths.py tests/unit/vault/test_transaction_begin.py -v
git add src/literature_pipeline/vault/paths.py src/literature_pipeline/vault/transaction.py tests/unit/vault/test_paths.py tests/unit/vault/test_transaction_begin.py
git commit -m "feat: register transaction staging before output"
```

Expected: Task 8 开始前，`TransactionManager.begin()` 与 `mark_staging_validated()` 已可真实调用并通过锁、原子 journal、失败现场和 handle 所有权测试。

### Task 8: OutputBuilder、VaultExporter 和 GeneratedOutputValidator

**Files:**
- Create: `src/literature_pipeline/conversion/output_builder.py`
- Create: `src/literature_pipeline/vault/exporter.py`
- Create: `src/literature_pipeline/vault/generated_validator.py`
- Create: `src/literature_pipeline/vault/metadata_sync.py`
- Create: `tests/unit/conversion/test_output_builder.py`
- Create: `tests/unit/vault/test_exporter.py`
- Create: `tests/unit/vault/test_generated_validator.py`
- Create: `tests/unit/vault/test_metadata_sync.py`

- [ ] **Step 1: 写确定性输出和 external policy 贯通测试**

构造含同名图片、重复引用、中文/空格图片名、Markdown/HTML/Obsidian 图片和 HTTP/HTTPS image 的 `MarkerResult`。两次调用 `OutputBuilder.prepare()`，断言 article/assets/manifest/hash 完全相同；allow 策略的 `EXTERNAL_ASSET_REFERENCE` 进入 `PreparedOutput.warnings`，reject 策略已在 normalizer 失败。orphan asset 另由 GeneratedOutputValidator fixture 验证并产生 `ORPHAN_ASSET_FOUND`；策略变化必须改变 converter fingerprint。

```python
def test_output_builder_is_byte_deterministic(builder, marker_result, context) -> None:
    first = builder.prepare(marker_result=marker_result, **context)
    second = builder.prepare(marker_result=marker_result, **context)
    assert first.article_bytes == second.article_bytes
    assert first.assets == second.assets
    assert first.manifest == second.manifest
    assert first.manifest.outputs.article_sha256 == sha256_bytes(first.article_bytes)
    assert first.manifest.outputs.asset_count == len(first.assets)
```

- [ ] **Step 2: 固定 canonical 图片与 frontmatter 规则**

Marker 图片统一编码为 PNG。`OutputBuilder` 对原始名称做 Unicode NFC 和 `/` 规范化，按 `(normalized_name, content_sha256, original_index)` 排序并命名 `image-NNNN.png`。重复引用不重复消费，同名同 hash 去重，同名异内容按 source identity 映射，无法唯一映射则 `AMBIGUOUS_ASSET_REFERENCE`。`OutputBuilder` 固定执行 `frontmatter_bytes = serialize_frontmatter(...)` 和 `article_bytes = frontmatter_bytes + b"\n" + body_bytes`；serializer 尾部恰好一个 LF，普通 body 前恰好两个连续 LF且没有额外空行，body 自身以 LF 开头时不得吞掉或折叠该 body-owned LF。

- [ ] **Step 3: 实现 PreparedOutput、OutputBuilder 与 MetadataSynchronizer**

```python
class OutputBuilder:
    def prepare(self, marker_result: MarkerResult, metadata: ItemMetadata, attachment: SelectedAttachment, identity: ConverterIdentity, source: SourceSnapshot, converted_at: datetime) -> PreparedOutput:
        normalized = self.markdown.normalize(marker_result.markdown, marker_result.images)
        frontmatter_bytes = self.frontmatter.serialize(metadata, attachment, source.sha256, converted_at)
        article_bytes = frontmatter_bytes + b"\n" + normalized.body_bytes
        manifest = self.manifests.build(metadata, attachment, identity, source, article_bytes, normalized.assets, converted_at)
        return PreparedOutput(article_bytes=article_bytes, assets=normalized.assets, manifest=manifest, warnings=normalized.warnings)
```

OutputBuilder 只在内存组装，不创建 staging/generated/journal，也不重新 stat/hash PDF。MetadataSynchronizer 严格解析现有 frontmatter，只替换 metadata，保持 body bytes、assets、`converted_at`，并使用同一 `SourceSnapshot` 更新 source/hash/fingerprint/`metadata_refreshed_at`。测试覆盖 Windows CRLF 输入统一为 LF、空 body、以 LF 开头的 body，以及 refresh 后 body bytes 不变。

- [ ] **Step 4: 实现受登记 staging 的 VaultExporter**

```python
class VaultExporter:
    def write_staging(
        self,
        handle: TransactionHandle,
        prepared: PreparedOutput,
        lock: LockIdentity,
    ) -> None: ...
```

Exporter 只接受 Task 7 `begin()` 返回的完整 `TransactionHandle`，写入前逐项验证：`handle.run_id == lock.run_id`；`handle.staging_dir` 是 `handle.item_dir` 的直接子目录且名称恰为 `.staging-<run-id>`；当前 journal 的 `run_id/operation/state/staging_dir` 分别等于 handle 的 `run_id/operation/staging_created/staging_dir`；staging real path 未逃逸。随后写 `article.md`、`assets/`、`manifest.json`，不得根据裸路径推断事务、不得自行决定目录名、创建 transaction root、写 journal、验证 generated 或 promotion。测试覆盖正常 handle、错误 run_id、错误 operation、非当前 journal、staging 路径被替换、其他 item 的 handle 和 lock ownership mismatch；未登记目录、中断写入和 manifest 写入前失败均保留 journal/staging 供 Task 9 recovery。

- [ ] **Step 5: 实现唯一 generated 文件系统校验器**

```python
class GeneratedOutputValidator:
    def validate(self, generated_dir: Path, manifest: Manifest) -> ValidationResult: ...
```

它唯一负责 article hash、body hash、frontmatter、asset existence/count、Markdown 图片引用、path containment、symlink/junction/reparse point 和 orphan asset；warnings 原样进入 `ValidationResult.warnings`。它不改写 Markdown。verify/report-only 的只读报告可包含 `unsafe_asset_references` 以诊断已有文件；转换 staging 中发现同类危险引用时 `ValidationResult` 必须 invalid，绝不允许 promotion。`ManifestStore` 只验证 manifest 自身，`VaultExporter` 不提供 validate facade；调用方直接调用 `GeneratedOutputValidator.validate()`。

- [ ] **Step 6: 运行输出链测试并提交**

```powershell
conda run -n literature_database python -m pytest tests/unit/conversion/test_output_builder.py tests/unit/vault/test_exporter.py tests/unit/vault/test_generated_validator.py tests/unit/vault/test_metadata_sync.py -v
git add src/literature_pipeline/conversion/output_builder.py src/literature_pipeline/vault/exporter.py src/literature_pipeline/vault/generated_validator.py src/literature_pipeline/vault/metadata_sync.py tests/unit/conversion/test_output_builder.py tests/unit/vault/test_exporter.py tests/unit/vault/test_generated_validator.py tests/unit/vault/test_metadata_sync.py
git commit -m "feat: prepare validate and export deterministic outputs"
```

Expected: Task 8 可独立调用 Task 7 的 begin/write/validate/mark 链；canonical 命名、策略 warning、唯一校验职责、staging containment 和 body preservation 全部通过。

### Task 9: 锁与完整事务恢复

**Files:**
- Create: `src/literature_pipeline/locking/__init__.py`
- Create: `src/literature_pipeline/locking/process_identity.py`
- Create: `src/literature_pipeline/locking/write_lock.py`
- Modify: `src/literature_pipeline/vault/transaction.py`
- Create: `tests/unit/locking/test_write_lock.py`
- Create: `tests/integration/vault/test_transaction.py`

- [ ] **Step 1: 写锁互斥、所有权和 journal 原子性测试**

```python
import json
from pathlib import Path

import pytest

from literature_pipeline.domain.contracts import JournalState
from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError
from literature_pipeline.locking.write_lock import SimpleWriteLock
from literature_pipeline.vault.transaction import Journal, TransactionManager


def test_failed_replace_preserves_previous_journal(tmp_path: Path, mocker) -> None:
    manager = TransactionManager()
    path = tmp_path / ".transaction.json"
    old = Journal(run_id="r1", operation="full_conversion", state=JournalState.STAGING_CREATED, had_previous_generated=False)
    manager._write_journal(path, old)
    mocker.patch("literature_pipeline.vault.transaction.os.replace", side_effect=OSError("disk"))
    new = old.model_copy(update={"state": JournalState.STAGING_VALIDATED})
    with pytest.raises(PipelineError) as exc_info:
        manager._write_journal(path, new)
    assert exc_info.value.problem.code == ErrorCode.TRANSACTION_JOURNAL_WRITE_FAILED
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "staging_created"


def test_second_writer_cannot_acquire_same_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = SimpleWriteLock(tmp_path / "state")
    identity = lock.acquire(vault, "run-1", "convert")
    with pytest.raises(PipelineError) as exc_info:
        lock.acquire(vault, "run-2", "convert")
    assert exc_info.value.problem.code == ErrorCode.WRITE_TASK_ALREADY_RUNNING
    assert lock.release(identity).released is True
```

同组锁测试覆盖 non-owner release、missing-lock warning、不同 Vault 可并行、Vault symlink/别名归一化、PID reuse、损坏 JSON、file identity mismatch 和删除权限失败。Task 7 的 begin 顺序与 handle 测试不得移回本 Task。

- [ ] **Step 2: 写状态恢复参数化测试**

```python
import pytest


@pytest.mark.parametrize(
    ("state", "generated", "staging", "backup", "expected"),
    [
        ("staging_created", True, True, False, "restart_conversion"),
        ("backup_move_pending", False, True, True, "restore_backup"),
        ("promotion_pending", True, False, True, "validate_promoted"),
        ("rollback_failed", True, True, True, "manual_recovery"),
        ("completed", True, False, False, "validate_completed"),
    ],
)
def test_recovery_matrix(transaction_case, state, generated, staging, backup, expected) -> None:
    case = transaction_case(state=state, generated=generated, staging=staging, backup=backup)
    inspection = case.manager.inspect_recovery(case.item_dir, case.lock_identity)
    assert case.manager.apply_recovery(inspection, None, case.lock_identity).action == expected
```

- [ ] **Step 3: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/locking tests/integration/vault/test_transaction.py -v`

Expected: FAIL，locking 模块和完整 recovery 尚未实现；Task 7 的最小 begin 测试保持通过。

- [ ] **Step 4: 实现进程身份、原子锁并扩展完整事务**

`process_identity.py` 使用 `psutil.Process(pid).create_time()`，UTC 序列化保留微秒。`SimpleWriteLock.acquire()` 使用 `os.O_CREAT | os.O_EXCL | os.O_WRONLY` 原子建锁并 flush/fsync；其 metadata schema 必须与 Task 7 `TransactionManager` 已验证的锁 fixture 完全一致，集成测试先真实 acquire，再调用 begin/mark/promote。release 固定执行 read -> schema validate -> run_id/pid/process_started_at compare -> file identity compare -> unlink，禁止直接删除。`inspect()`/`clear_stale()` 使用 Task 2 的枚举结果；双次读取变化、metadata 损坏或进程身份不确定时保留锁。

Task 9 在 Task 7 已通过测试的 `begin()`/`mark_staging_validated()` 上扩展 Journal v2、promotion、rollback 与 recovery，不重新实现或改名这两个接口。完整 Vault 写链固定为：begin -> `VaultExporter.write_staging(handle, ...)` -> `GeneratedOutputValidator.validate()` -> `ValidationResult.raise_for_error()` -> mark_staging_validated -> promote。恢复遇到 `staging_created + staging absent` 时确认 generated/backup 未变，将失败 journal 原子重命名为 recovery evidence 后允许重新开始；其他 transaction 目录或状态不符返回 `TRANSACTION_STATE_MISMATCH`。

`promote(handle, lock)` 只接受状态为 `STAGING_VALIDATED` 的同一 handle；每个文件操作前写 pending，操作成功后写 applied。路径只能是 handle 中的 `.staging-<run-id>`、对应 `.backup-<run-id>` 和固定 journal。promotion 将 staging 整体重命名为 `generated/`；旧 generated 整体重命名为 backup。

- [ ] **Step 5: 实现两阶段恢复决策映射**

`inspect_recovery(item_dir, lock)` 只检查 journal、generated/staging/backup 的存在性和验证结果，并返回是否需要 source context；它不得猜测 source 是否可访问。orchestrator 在 `requires_source_check=True` 时必须通过 Task 11 的 `_resolve_recovery_source()` 构造真实可达的 `RecoverySourceContext(accessible, source=SourceSnapshot | None)`，随后调用 `apply_recovery(inspection, source, lock)`。每个状态使用独立 handler；未列出的组合统一抛 `PipelineError(TRANSACTION_STATE_MISMATCH)`，多个 staging/backup 不猜测。

`completed + invalid generated` 的固定矩阵：source accessible 且无 backup 时，把 completed-invalid journal 原子保留为 `.transaction.completed-invalid-<run-id>.json` 并允许新转换；source unavailable 返回 `TRANSACTION_RECOVERY_REQUIRED`；存在唯一 backup 时不自动覆盖，返回人工恢复；多个 backup 返回 `TRANSACTION_STATE_MISMATCH`。`rollback_failed` 与损坏 journal 保留全部现场并禁止新事务。新 journal 的 `recovery_evidence` 引用 evidence 文件；新转换成功且 generated 验证通过后才清理，失败时保留。

- [ ] **Step 6: 完成崩溃注入矩阵**

参数化 fixture builder 生成以下笛卡尔维度，但只保留设计定义的合法组合和必须拒绝的非法组合：`operation={full_conversion,metadata_refresh}`、`had_previous_generated={true,false}`、11 个 journal state、generated/staging/backup 的 `{absent,valid,invalid}`，以及 staging/backup 的 `{one,multiple}`。崩溃注入覆盖 journal 写入前、journal 写入后/staging 创建前、staging 创建后/article 写入前、article 写入中、manifest 写入前、staging 验证前、`staging_validated` journal 写入前后，以及后续每个 pending/applied 边界。

显式用例必须包含：completed+invalid 下 source accessible/unavailable、backup none/one/multiple、source hash 可读/读取失败、evidence 创建后新转换失败、evidence 在新转换成功后删除、promotion_pending 首次转换、promotion_pending 已有旧结果、rollback_completed、rollback_failed、journal run_id 与目录名不一致、多个 staging、截断 tmp、损坏正式 journal。全部用例断言旧 generated 优先、`rollback_failed` 全现场保留、`notes.md`/`derived/` hash 不变。

Run: `conda run -n literature_database python -m pytest tests/integration/vault/test_transaction.py -v`

Expected: 状态和崩溃矩阵全部通过。

- [ ] **Step 7: 提交锁与完整事务管理器**

```powershell
git add src/literature_pipeline/locking src/literature_pipeline/vault/transaction.py tests/unit/locking tests/integration/vault/test_transaction.py
git commit -m "feat: add locking and crash-safe transaction recovery"
```

### Task 10: Notes 所有权与 metadata transaction integration

**Files:**
- Create: `src/literature_pipeline/vault/notes.py`
- Create: `tests/unit/vault/test_notes.py`
- Create: `tests/integration/vault/test_metadata_transaction.py`

本 Task 只集成 Task 8 已实现的 `MetadataSynchronizer`、`VaultExporter` 和 `GeneratedOutputValidator`，不得重新实现其基础逻辑；职责限于 notes 首次初始化/删除后不重建、notes warning 合并，以及 metadata refresh 的完整 transaction integration。

- [ ] **Step 1: 写 notes 所有权测试**

```python
from literature_pipeline.vault.notes import initialize_notes_after_commit


def test_notes_are_created_once_and_never_overwritten(tmp_path, lock_identity) -> None:
    item = tmp_path / "_items" / "ABCD1234"
    first = initialize_notes_after_commit(item, "ABCD1234", lock_identity, full_conversion_committed=True, had_historical_success_manifest=False)
    assert first.created is True
    assert first.warnings == ()
    notes = item / "notes.md"
    notes.write_text("用户内容", encoding="utf-8")
    assert initialize_notes_after_commit(item, "ABCD1234", lock_identity, full_conversion_committed=True, had_historical_success_manifest=True).created is False
    assert notes.read_text(encoding="utf-8") == "用户内容"


def test_deleted_notes_are_not_recreated_by_automatic_flow(tmp_path, lock_identity) -> None:
    item = tmp_path / "_items" / "ABCD1234"
    item.mkdir(parents=True)
    initialize_notes_after_commit(item, "ABCD1234", lock_identity, full_conversion_committed=True, had_historical_success_manifest=True)
    assert not (item / "notes.md").exists()
```

- [ ] **Step 2: 固定 notes 历史状态规则**

`initialize_notes_after_commit()` 返回 `NotesInitializationResult`。`had_historical_success_manifest` 在新事务前计算：当前有效 success manifest、唯一有效 backup 或当前 recovery evidence 任一存在即为 true。自动 notes 初始化只在 `full_conversion_committed and not had_historical_success_manifest and not notes_path.exists()` 时执行。创建使用排他模式；失败返回 `created=False` 和 `NOTES_INITIALIZATION_FAILED` warning，不改变已提交 generated。metadata refresh、force 重转和 verify 不调用自动初始化；`init-notes` 是唯一显式重建入口。

- [ ] **Step 3: 补齐八种 notes 测试**

覆盖首次成功创建、创建失败但转换成功、用户编辑后 force 不覆盖、用户删除后普通转换/metadata refresh/force 均不重建、`init-notes` 显式创建、已有 notes 时 `init-notes` 不覆盖。

- [ ] **Step 4: 验证 metadata-only 完整事务**

集成测试通过 MetadataSynchronizer 生成 PreparedOutput，随后执行 `TransactionManager.begin(vault, item_key, ...)` -> `VaultExporter.write_staging(handle, ...)` -> `GeneratedOutputValidator.validate()` -> `mark_staging_validated()` -> `promote(handle)`；将 metadata、validator、promotion 和 notes warnings 经 `merge_warnings()` 合并。断言 body bytes 和 assets 不变、`converted_at` 不变、`metadata_refreshed_at` 更新、旧 generated 在失败时恢复、notes/derived hash 不变。

- [ ] **Step 5: 运行并提交 Task 10**

Run: `conda run -n literature_database python -m pytest tests/unit/vault/test_notes.py tests/integration/vault/test_metadata_transaction.py -v`

Expected: 八种 notes 所有权和 metadata transaction 测试通过。

```powershell
git add src/literature_pipeline/vault/notes.py tests/unit/vault/test_notes.py tests/integration/vault/test_metadata_transaction.py
git commit -m "feat: preserve notes and metadata body ownership"
```

### Task 11: ConversionOrchestrator

**Files:**
- Create: `src/literature_pipeline/conversion/orchestrator.py`
- Create: `tests/unit/conversion/test_orchestrator.py`
- Create: `tests/integration/conversion/test_conversion_flow.py`

- [ ] **Step 1: 写增量决策、显式 refresh 和 Marker 失败测试**

使用 fake repository、resolver、converter、OutputBuilder、VaultExporter、transaction 和 manifest store：首次转换断言 converter 收到 item workdir；相同 source/converter/output 断言 skip；自动 metadata-only 决策不调用 Marker；显式 `refresh_metadata()` 不调用 Marker且不自动回退 full conversion；Marker 抛 `PipelineError` 时旧 generated hash 不变。另构造单项同时产生 `PDF_METADATA_MISMATCH`、`EXTERNAL_ASSET_REFERENCE`、`ORPHAN_ASSET_FOUND`、`BACKUP_CLEANUP_PENDING`、`NOTES_INITIALIZATION_FAILED`，断言去重后按来源顺序进入 item terminal，summary 计入 `succeeded_with_warnings`。

```python
def test_matching_fingerprints_skip_without_marker(orchestrator, converter, lock_identity, tmp_path) -> None:
    outcome = orchestrator.convert_one(
        request_for("ABCD1234"),
        lock_identity,
        tmp_path / "run-workdir" / "ABCD1234",
    )
    assert outcome.kind == "skipped"
    assert outcome.reason == "fingerprints_match"
    converter.convert.assert_not_called()
```

- [ ] **Step 2: 实现纯协调流程**

`convert_one()` 固定执行：验证 lock -> inspect recovery -> 必要时 `_resolve_recovery_source()` -> apply recovery -> 补齐 metadata/attachment/source snapshot -> converter identity -> manifest/output validation -> decision。full 分支必须先在系统 workdir 完成 Marker convert 与 `OutputBuilder.prepare()`，仅在准备写 Vault 时 begin transaction；metadata 分支也先完成 `MetadataSynchronizer.prepare()`，再使用同一 begin/write/validate/mark/promote 链。Orchestrator 不拼 YAML、不重命名图片、不执行底层 rename/unlink、不发现 Marker 模型目录。所有测试调用 `convert_one()` 都必须显式传入 `tmp_path / "run-workdir" / item_key`，workdir 不得改成 optional。

```python
def convert_one(self, request: ConvertRequest, lock: LockIdentity, workdir: Path) -> ItemOutcome:
    self.locks.assert_owned(lock, request.vault)
    item_dir = self.paths.item_dir(request.vault, request.item_key)
    inspection = self.transactions.inspect_recovery(item_dir, lock)
    resolved = None
    source = None
    if inspection.requires_source_check:
        resolved, source_context = self._resolve_recovery_source(request)
        source = source_context.source
    else:
        source_context = None
    recovery = self.transactions.apply_recovery(inspection, source_context, lock)
    if resolved is None:
        resolved = self.attachments.resolve(request.item_key, request.attachment_key)
        source = snapshot_source_pdf(resolved.attachment.source_path)
    assert resolved is not None and source is not None
    metadata = self.repository.get_item(request.item_key)
    identity = self.converter.identity()
    decision = self.manifests.decide(item_dir, metadata, resolved.attachment, source, identity, request.force, recovery)
    if decision.kind == DecisionKind.SKIP:
        warnings = merge_warnings(recovery.warnings, resolved.warnings, decision.warnings, self.startup_warnings)
        return ItemOutcome(kind="skipped", item_key=request.item_key, reason="fingerprints_match", warnings=warnings)
    if decision.kind == DecisionKind.METADATA_REFRESH:
        return self._refresh(request, lock, item_dir, metadata, resolved, source, recovery.warnings)
    return self._full_conversion(request, lock, item_dir, metadata, resolved, source, identity, recovery.warnings, workdir)

def _resolve_recovery_source(
    self,
    request: ConvertRequest | RefreshRequest,
) -> tuple[ResolvedAttachment | None, RecoverySourceContext]:
    try:
        resolved = self.attachments.resolve(request.item_key, request.attachment_key)
        source = snapshot_source_pdf(resolved.attachment.source_path)
        return resolved, RecoverySourceContext(accessible=True, source=source)
    except PipelineError as exc:
        if exc.problem.code in {
            ErrorCode.MISSING_PDF_ATTACHMENT,
            ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
            ErrorCode.PDF_SIGNATURE_INVALID,
        }:
            return None, RecoverySourceContext(accessible=False, source=None)
        raise
```

`_resolve_recovery_source()` 只把 `MISSING_PDF_ATTACHMENT`、`PDF_ATTACHMENT_NOT_ACCESSIBLE`、`PDF_SIGNATURE_INVALID` 转换为 inaccessible；其他 `PipelineError` 原样抛出。固定顺序必须是 inspect recovery -> 若 requires source check 则 resolve recovery source -> apply recovery -> recovery 完成 -> 若新转换仍需要 source 且 resolved 为 None，则重新执行正常 attachment resolution/snapshot 并返回原始 source 错误。测试覆盖 source accessible/missing/unreadable/signature invalid、unrelated error 不被吞掉、completed-invalid + inaccessible 返回人工恢复，以及恢复完成后新转换仍返回实际 source 错误。

`_full_conversion()` 固定调用顺序：`converter.convert(source_path, workdir)` -> `OutputBuilder.prepare()` -> `TransactionManager.begin(request.vault, request.item_key, ..., FULL_CONVERSION)` -> `write_staging(handle, ...)` -> `GeneratedOutputValidator.validate(handle.staging_dir, prepared.manifest)` -> `mark_staging_validated()` -> `promote(handle)` -> notes initialization。Marker 或 OutputBuilder 失败时不得存在 journal/staging；begin 后失败才按事务恢复。最终 warnings 只通过 `merge_warnings()` 按 recovery、attachment、output normalization、generated validation、promotion、notes、startup/logging 顺序合并；external-image allow warning 由 output normalization 进入 item terminal。任何 begin 后失败不得丢弃已创建的 journal/staging evidence。

- [ ] **Step 3: 完整实现显式 refresh-metadata**

```python
def refresh_metadata(self, request: RefreshRequest, lock: LockIdentity) -> ItemOutcome:
    self.locks.assert_owned(lock, request.vault)
    item_dir = self.paths.item_dir(request.vault, request.item_key)
    inspection = self.transactions.inspect_recovery(item_dir, lock)
    resolved = None
    source = None
    if inspection.requires_source_check:
        resolved, source_context = self._resolve_recovery_source(request)
        source = source_context.source
    else:
        source_context = None
    recovery = self.transactions.apply_recovery(inspection, source_context, lock)
    generated = item_dir / "generated"
    if not generated.is_dir():
        raise PipelineError(ErrorProblem(code=ErrorCode.GENERATED_OUTPUT_NOT_FOUND, message="Generated output does not exist.", suggestion="Run a full conversion before refreshing metadata.", retryable=False))
    if resolved is None:
        resolved = self.attachments.resolve(request.item_key, request.attachment_key)
        source = snapshot_source_pdf(resolved.attachment.source_path)
    assert resolved is not None and source is not None
    metadata = self.repository.get_item(request.item_key)
    manifest = self.manifests.load(generated)
    existing_validation = self.generated_validator.validate(generated, manifest)
    existing_validation.raise_for_error()
    if not manifest.matches_attachment(resolved.attachment, source):
        raise PipelineError(ErrorProblem(
            code=ErrorCode.ATTACHMENT_IDENTITY_CHANGED,
            message="The source attachment identity changed.",
            suggestion="Run a full conversion for this item.",
            retryable=False,
        ))
    prepared = self.metadata_sync.prepare(generated, metadata, source, self.clock.now())
    handle = self.transactions.begin(request.vault, request.item_key, lock.run_id, TransactionOperation.METADATA_REFRESH, lock)
    self.exporter.write_staging(handle, prepared, lock)
    staging_validation = self.generated_validator.validate(handle.staging_dir, prepared.manifest)
    staging_validation.raise_for_error()
    self.transactions.mark_staging_validated(handle, lock)
    promotion = self.transactions.promote(handle, lock)
    warnings = merge_warnings(
        recovery.warnings, resolved.warnings, existing_validation.warnings, prepared.warnings,
        staging_validation.warnings, promotion.warnings, self.startup_warnings,
    )
    return ItemOutcome(kind="succeeded", item_key=request.item_key, warnings=warnings)
```

显式 refresh 固定先 recovery、再检查 generated，不调用 `converter.identity()` 或 `converter.convert()`，也不自动回退 full conversion。测试构造 `journal=backup_moved + generated absent + backup/staging present`，断言先恢复旧 generated 后完成 metadata refresh，而非返回 `GENERATED_OUTPUT_NOT_FOUND`。成功时 body bytes 与 `converted_at` 不变，更新 `metadata_refreshed_at` 和 metadata fingerprint，并使用完整 begin/staging/validated/promotion 事务。

- [ ] **Step 4: 完成核心集成场景**

自动测试完整转换、重复 skip 前重新 snapshot、相同 size/mtime 不同内容重转、单次 snapshot 不重复读取 PDF、自动 metadata-only、显式 refresh 正常与 backup_moved recovery、generated 缺失、manifest/frontmatter/body 损坏、source 不可访问、attachment identity 变化、Marker mock 断言未调用、八类 converter 字段变化、article/asset/symlink 损坏、warning 聚合和 release 前 item terminal 保留。输出损坏不得 skip。

`ConversionOrchestrator.__init__()` 接收 `startup_warnings: tuple[WarningProblem, ...]`，由 composition root 传入日志 retention/初始化产生的 warnings；所有 item 通过 `merge_warnings` 在最后一组聚合它们。配置集成用例从环境构造真实 Settings/container：自定义 `output_root` 改变 item 输出位置；Marker options 改变 converter fingerprint；`allow_external_images=false` 使 HTTP image 阻塞而 true 产生 warning；Zotero DB/data 指向 fixture；日志轮换值传入 logging setup。由此证明插件暴露的每个 Phase 1 设置都会作用于 Python 运行时。

- [ ] **Step 5: 运行并提交 Task 11**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/conversion/test_orchestrator.py tests/integration/conversion/test_conversion_flow.py -v
```

Expected: 首次、skip、metadata refresh、force、converter 变化、输出损坏和 Marker failure 用例全部通过。

```powershell
git add src/literature_pipeline/conversion/orchestrator.py tests/unit/conversion/test_orchestrator.py tests/integration/conversion
git commit -m "feat: orchestrate incremental conversions"
```

### Task 12: Doctor、Verify Repair 与 Clean-temp

**Files:**
- Create: `src/literature_pipeline/diagnostics/__init__.py`
- Create: `src/literature_pipeline/diagnostics/doctor.py`
- Create: `src/literature_pipeline/diagnostics/verifier.py`
- Create: `src/literature_pipeline/diagnostics/cleaner.py`
- Create: `tests/unit/diagnostics/test_doctor.py`
- Create: `tests/integration/diagnostics/test_verifier.py`
- Create: `tests/integration/diagnostics/test_cleaner.py`

- [ ] **Step 1: 写 doctor 模型下载边界测试**

```python
def test_basic_doctor_never_loads_marker(doctor, marker) -> None:
    result = doctor.run(full=False, allow_model_download=False, rehash_models=False)
    assert result.ok is True
    marker.load.assert_not_called()
    marker.download.assert_not_called()


def test_full_without_model_reports_download_required(doctor, marker) -> None:
    marker.models_present.return_value = False
    result = doctor.run(full=True, allow_model_download=False, rehash_models=False)
    check = next(row for row in result.checks if row.name == "marker-models")
    assert result.ok is False
    assert check.status == "error"
    assert check.code == "MARKER_MODEL_DOWNLOAD_REQUIRED"
    marker.download.assert_not_called()


def test_rehash_requires_full(doctor) -> None:
    with pytest.raises(PipelineError) as exc_info:
        doctor.run(full=False, allow_model_download=False, rehash_models=True)
    assert exc_info.value.problem.code == ErrorCode.INVALID_REQUEST


def test_clear_stale_lock_delegates_to_lock_service(doctor, write_lock, vault) -> None:
    doctor.run(vault=vault, full=False, allow_model_download=False, rehash_models=False, clear_stale_lock=True)
    write_lock.clear_stale.assert_called_once_with(vault)
```

- [ ] **Step 2: 写 verify hash 不采纳测试**

```python
def test_repair_does_not_adopt_modified_body(verifier, item_fixture) -> None:
    original_manifest = item_fixture.manifest_bytes()
    item_fixture.replace_body("用户手动改写")
    verifier.source_available.return_value = False
    result = verifier.verify(item_fixture.item_dir, repair=True)
    assert result.error.code == "SOURCE_UNAVAILABLE_FOR_REPAIR"
    assert item_fixture.manifest_bytes() == original_manifest
```

该测试文件明确包含：source 可访问时 full conversion；article hash 变化但 body 相同时 metadata refresh；损坏 journal 只报告；多个 backup 不猜测；`notes.md`/`derived/` bytes 不变。

- [ ] **Step 3: 写 clean-temp 保守删除测试**

创建 completed+valid、completed+invalid、active PID、rollback_failed、unknown owner 五类临时目录；只允许删除 completed+valid 的匹配残留，其他进入 `skipped_active` 或 `skipped_uncertain`。

每个长任务的 Marker 临时目录固定为：

```text
<system-temp>/literature-pipeline/<run-id>/
  .owner.json
  <item-key>/
    marker/
```

`TempWorkdir.create(run_id, lock_identity, kind=TempWorkdirKind.MARKER_WORKDIR)` 创建一次 run root 并原子写 `.owner.json`：`schema_version=1`、run_id、pid、process_started_at、created_at、kind。`item_marker_dir(item_key)` 仅允许 marker kind，校验 item key 为安全叶名称后创建独立 `<item-key>/marker/`。diagnostic kind 使用 `lock_identity=None`，不提供 item marker 子目录。同一 batch 对每项只调用一次并传给 `ConverterPort.convert(pdf_path, workdir)`；run 正常结束递归清理，异常结束在 finally 尽力清理，失败保留 owner 供 clean-temp。

Cleaner 对 `marker_workdir` 与 `diagnostic_workdir` 使用同一验证流程：schema_version、run_id、pid、process_started_at、created_at、kind、real path containment 和删除前后双次读取一致性；只有进程 identity 已失效且超过安全最小年龄才能删除。active process 不删，未知/损坏 owner 计入 `skipped_uncertain_count`。两类目录统一进入 `deleted_count/skipped_active_count/skipped_uncertain_count/failed_count`。测试分别构造两种 owner，断言统计一致，并覆盖两个 marker item 子目录不同、fake Marker 收到各自 workdir、同一 converter 复用、workdir 不在 Vault、崩溃残留可识别。

转换命令调用 `TempWorkdir.create(run_id, lock_identity, kind=MARKER_WORKDIR)`，验证 lock 属于当前命令 Vault 后创建目录；MarkerAdapter 只接收已创建的 item marker dir，不自行选择系统路径。若 `doctor --full` 需要临时目录，固定调用 `TempWorkdir.create(run_id, None, kind=DIAGNOSTIC_WORKDIR)` 创建 `<system-temp>/literature-pipeline/<run-id>/` 并写 diagnostic owner，不得写 Vault 文献。

clean-temp 测试必须解析最终 `RunCompleted(result_kind="clean_temp_summary")`，验证 `CleanTempSummary` 和 details；不得使用五类 item summary。

- [ ] **Step 4: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/diagnostics tests/integration/diagnostics -v`

Expected: FAIL，diagnostics 模块不存在。

- [ ] **Step 5: 实现三个服务**

- Doctor 基础模式只检查 import spec、路径、SQLite、Vault、磁盘、锁和 journal；full 模式才加载模型。检查正常执行但某项不通过时返回 `DoctorResponse(ok=False, checks=...)`，不得增加 `DoctorResponse.error`。参数非法或服务无法执行时抛 `PipelineError`，由查询入口包装为 `QueryErrorResponse`，包括 `INVALID_REQUEST`、`ZOTERO_DB_UNREADABLE`、`VAULT_NOT_ACCESSIBLE`、`INTERNAL_ERROR`。`clear_stale_lock=True` 时必须实际调用 `write_lock.clear_stale(vault)` 并把结果映射为 check；active、metadata invalid、process identity unavailable、双读变化和删除失败都保留锁文件。
- Verifier 默认只读；repair 先获取写锁，只执行确定性 recovery、manifest migration、metadata refresh 或 full conversion。
- Cleaner 先获取写锁；删除前再次验证 owner、journal 和 generated；永不删除 generated、derived、notes、rollback_failed 或归属不明目录。
- Cleaner 对 Vault transaction residue 只识别 item 根下的 `.staging-<run-id>/` 与 `.backup-<run-id>/`，使用与 TransactionManager 相同的路径解析器；不得期待 staging 内存在 `generated/` 子目录。
- Diagnostics export 使用 `redaction.py` 替换用户目录、Vault/Zotero/PDF/Python/model cache 绝对路径；日志只位于系统应用日志目录并按 Task 1 设置轮换。日志初始化和 doctor 清理 `mtime` 超过 `log_retention_days` 的轮换文件，失败只追加 `LOG_WRITE_WARNING`。

`verify --repair` 决策必须直接编码为枚举分支，不允许“重新计算后写回当前 article/body hash”的代码路径。

- [ ] **Step 6: 运行诊断测试**

Run: `conda run -n literature_database python -m pytest tests/unit/diagnostics tests/integration/diagnostics -v`

Expected: 所有诊断、repair、stale-lock 调用链、临时目录 owner、独立 clean-temp summary、日志脱敏、保留天数和清理安全测试通过。

- [ ] **Step 7: 提交诊断服务**

```powershell
git add src/literature_pipeline/diagnostics tests/unit/diagnostics tests/integration/diagnostics
git commit -m "feat: add safe diagnostics and repair"
```

### Task 13: Typer CLI 命令装配

**Files:**
- Create: `src/literature_pipeline/__main__.py`
- Create: `src/literature_pipeline/cli/__init__.py`
- Create: `src/literature_pipeline/cli/app.py`
- Create: `src/literature_pipeline/cli/dependencies.py`
- Create: `src/literature_pipeline/cli/query_commands.py`
- Create: `src/literature_pipeline/cli/task_commands.py`
- Create: `tests/unit/cli/test_query_commands.py`
- Create: `tests/unit/cli/test_run_cli.py`
- Create: `tests/unit/cli/test_module_entry.py`
- Create: `tests/integration/cli/test_entrypoints.py`
- Create: `tests/support/entrypoint_probe.py`
- Create: `tests/integration/cli/test_task_commands.py`

- [ ] **Step 1: 写查询命令 JSON 测试**

```python
import json
from datetime import UTC, datetime
from io import StringIO

from literature_pipeline.cli.app import run_cli
from literature_pipeline.protocol.output import ProtocolOutput, RunContext


def invoke_operational(args: list[str]):
    stream = StringIO()
    exit_code = run_cli(
        args,
        ProtocolOutput(stream),
        RunContext(run_id="test-run", started_at=datetime.now(UTC)),
    )
    return exit_code, stream.getvalue()


def test_list_items_outputs_one_json_document(monkeypatch, repository_page) -> None:
    monkeypatch.setattr(
        "literature_pipeline.cli.dependencies.build_repository",
        lambda: repository_page.repository,
    )
    exit_code, stdout = invoke_operational(["list-items", "--limit", "1"])
    assert exit_code == 0
    payload = json.loads(stdout)
    assert payload["protocol_version"] == 1
    assert len(payload["items"]) == 1
    assert stdout.count("\n") == 1


def test_invalid_cursor_returns_stable_json_error() -> None:
    exit_code, stdout = invoke_operational(["list-items", "--cursor", "not-base64"])
    assert exit_code != 0
    assert json.loads(stdout)["error"]["code"] == "INVALID_CURSOR"
```

- [ ] **Step 2: 写长任务 JSONL 测试**

```python
def test_convert_emits_single_item_terminal_and_run_terminal(monkeypatch, fake_container, tmp_path) -> None:
    monkeypatch.setattr("literature_pipeline.cli.dependencies.build_container", lambda: fake_container)
    exit_code, stdout = invoke_operational(
        ["convert", "--item-key", "ABCD1234", "--vault", str(tmp_path)],
    )
    assert exit_code == 0
    rows = [json.loads(line) for line in stdout.splitlines()]
    assert [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
    item_terminals = [row for row in rows if row["event"] in {"item_succeeded", "item_skipped", "item_failed"}]
    assert len(item_terminals) == 1
    assert rows[-1]["event"] == "run_completed"
```

- [ ] **Step 3: 写真实入口 subprocess 错误协议测试**

`tests/unit/cli/test_run_cli.py` 直接调用 `run_cli(args, ProtocolOutput(StringIO()), run_context)`；`tests/integration/cli/test_entrypoints.py` 用 `subprocess.run()` 分别启动 `literature-pipeline` 和 `sys.executable -m literature_pipeline`。三种路径参数化覆盖缺少 `--vault`、未知参数、非法整数、损坏 request file、query `PipelineError`、task `PipelineError` 和 unexpected exception；`run_cli()` 与两个真实入口必须得到相同 exit code 和等价 payload，且 stdout 不含 usage/traceback。裸 CliRunner app 调用不得用于证明参数解析错误经过 main wrapper。

`tests/support/entrypoint_probe.py` 只允许从 repository test root 加载：它先把 composition root 的一个依赖替换为抛 `RuntimeError("probe")` 的函数，再通过 `runpy.run_module("literature_pipeline", run_name="__main__")` 进入同一个包级 `main()`；subprocess 断言输出 `INTERNAL_ERROR` 且 traceback 只在脱敏日志/stderr。该 probe 不注册 console script，不增加生产 CLI 参数或环境开关。

- [ ] **Step 4: 运行 CLI 测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/cli tests/integration/cli -v`

Expected: FAIL，CLI app 尚不存在。

- [ ] **Step 5: 实现显式 app 和命令模块**

`app.py` 抽出生产与测试共用入口：

```python
import typer

from literature_pipeline.cli.query_commands import register_query_commands
from literature_pipeline.cli.task_commands import register_task_commands


app = typer.Typer(no_args_is_help=False, add_completion=True)
register_query_commands(app)
register_task_commands(app)

TASK_COMMANDS = frozenset({
    "convert", "convert-batch", "refresh-metadata", "init-notes", "verify", "clean-temp",
})


@dataclass(frozen=True)
class CliContext:
    protocol_output: ProtocolOutput
    run: RunContext
    task_session: TaskProtocolSession | None


def build_task_session_if_task(
    command: str,
    protocol_output: ProtocolOutput,
    run_context: RunContext,
) -> TaskProtocolSession | None:
    if command not in TASK_COMMANDS:
        return None
    writer = protocol_output.create_jsonl_writer(run_context.run_id)
    return TaskProtocolSession(writer, run_context)


def run_cli(
    args: list[str],
    protocol_output: ProtocolOutput,
    run_context: RunContext,
) -> int:
    command = args[0] if args else ""
    task_session = build_task_session_if_task(command, protocol_output, run_context)
    context = CliContext(
        protocol_output=protocol_output,
        run=run_context,
        task_session=task_session,
    )
    try:
        app(args=args, standalone_mode=False, obj=context)
        return 0
    except click.exceptions.Exit as exc:
        return exc.exit_code
    except PipelineError as exc:
        if task_session is not None:
            task_session.fail_run(exc.problem)
        else:
            protocol_output.write_json(QueryErrorResponse(error=exc.problem))
        return 2
    except click.ClickException as exc:
        problem = ErrorProblem(code=ErrorCode.INVALID_REQUEST, message=exc.format_message(), suggestion="Check the command arguments.", retryable=False)
        if task_session is not None:
            task_session.fail_run(problem)
        else:
            protocol_output.write_json(QueryErrorResponse(error=problem))
        return 2
    except Exception as exc:
        log_unexpected_exception(exc)
        problem = ErrorProblem(code=ErrorCode.INTERNAL_ERROR, message="Unexpected command failure.", suggestion="Inspect the diagnostic log and export a redacted diagnostic bundle.", retryable=False)
        if task_session is not None:
            task_session.fail_run(problem)
        else:
            protocol_output.write_json(QueryErrorResponse(error=problem))
        return 1


def main() -> None:
    protocol_output = ProtocolOutput.from_stdout_fd()
    run_context = RunContext.create()
    try:
        exit_code = run_cli(sys.argv[1:], protocol_output, run_context)
    finally:
        protocol_output.close()
    raise SystemExit(exit_code)
```

包级入口固定为：

```python
# src/literature_pipeline/__main__.py
from literature_pipeline.cli.app import main


if __name__ == "__main__":
    main()
```

代码补齐 `sys`、`dataclass`、`click`、`ProtocolOutput`、`RunContext`、`TaskProtocolSession` 和错误模型 imports，并注册 eager `--version` callback。`ProtocolOutput` 与 `RunContext` 必须在 `run_cli()` 参数解析之前创建；查询命令只输出正常响应且不捕获 `PipelineError`，查询错误由 `run_cli()` 写单个 `QueryErrorResponse`。长任务命令只使用注入的唯一 `TaskProtocolSession`，命令开始调用 `start()`，其后所有 item/run terminal 都由 session 发出；`run_cli()` 捕获 task 错误时调用同一 `session.fail_run()`，不得创建第二个 `JsonlWriter` 或直接写 `run_failed`。`click.exceptions.Exit` 必须在通用 exception 前单独返回 exit code，使 help/version/completion 保持人类可读且不被包装成 INTERNAL_ERROR。Typer/Click usage 和 traceback 不得进入 operational command 的 stdout。无参数不是 help/version/completion 例外，必须包装为结构化 `INVALID_REQUEST`。`dependencies.py` 是唯一 composition root，负责从 Settings 构造 repository、resolver、fingerprint cache、external-image policy、Marker adapter、normalizer、manifest store、generated validator、transaction manager、lock 和 services。测试通过 monkeypatch 替换构造函数，不给全局单例打补丁。

composition root 捕获 `pydantic.ValidationError` 并转换为 `PipelineError(INVALID_REQUEST)`，message 只包含字段级摘要，不回显密钥或完整本机路径。由此 CLI 正常错误路径只处理 PipelineError；unexpected fallback 仅用于编程缺陷和未预见第三方异常。

- [ ] **Step 6: 注册全部命令和参数**

必须实现：

```text
list-items [--query] [--collection-key] [--has-convertible-pdf] [--limit] [--cursor]
inspect-item --item-key
doctor --vault [--full] [--allow-model-download] [--rehash-models] [--clear-stale-lock]
convert --item-key --vault [--attachment-key] [--force]
convert-batch --request-file --vault [--force]
refresh-metadata --request-file --vault
init-notes --item-key --vault
verify [--item-key|--all] --vault [--repair]
clean-temp --vault
```

`list-items`、`inspect-item`、`doctor` 分别序列化 `ListItemsResponse`、`InspectItemResponse`、`DoctorResponse`；查询命令不得捕获 `PipelineError`。长任务不得自行捕获后重复输出终态，所有状态变更通过注入的 `TaskProtocolSession`。stdout 禁止日志，stderr 通过 logging handler 输出脱敏日志。

参数错误集成测试覆盖：缺少 `--vault`、`verify --all` 与 `--item-key` 同时出现、rehash 未配 full、batch JSON 语法/schema 错误、attachment key、cursor、limit 越界和未知参数。CliRunner 只用于 callback 参数绑定、成功路径、Typer command 注册、`--help` 和 `--version`；参数解析错误协议优先测试 `run_cli()` 与 subprocess。额外测试临时重定向 Python stdout 和 fd 1，断言正常查询、正常 JSONL、PipelineError、INTERNAL_ERROR 与参数解析错误仍写入同一个原 stdout 协议 stream，且 `ProtocolOutput` 关闭后不能重复写。每次 operational command 都断言 stdout 可按查询 JSON或逐行 JSONL 解析，不含 usage/traceback。

- [ ] **Step 7: 验证批量 workdir、计数和锁释放**

集成测试覆盖：每个写命令以及 `verify --repair` 开始时只获取一次 Vault lock。convert/convert-batch 获取锁后创建一个 run TempWorkdir，为每项创建独立 item marker dir 并传给 orchestrator；同一 container/MarkerAdapter 顺序处理 batch，单项失败后继续。命令在 finally 中先尽力清理 run workdir，再 release lock；workdir 清理失败加入 logging/startup warnings 或留给 clean-temp，不改变已产生的 item terminal。`refresh-metadata` 不创建 Marker workdir。全部 item terminal 后 release；release 成功才发 `run_completed`。五类 summary 由 item warnings 是否为空决定，release 失败最终只发 `run_failed`。

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/cli tests/integration/cli -v
conda run -n literature_database literature-pipeline --help
conda run -n literature_database python -m literature_pipeline --help
conda run -n literature_database literature-pipeline --version
conda run -n literature_database python -m literature_pipeline --version
```

Expected: 测试通过；console script 与 `python -m literature_pipeline` 的 help、version 和 operational command 行为等价并列出九个命令。`--help`、`--version` 和 shell completion 明确断言人类可读文本；其余命令 stdout 严格为 JSON/JSONL。文档、插件和生产 subprocess 不再使用旧的内部 CLI module 路径。

- [ ] **Step 8: 提交 CLI**

```powershell
git add src/literature_pipeline/__main__.py src/literature_pipeline/cli tests/unit/cli tests/integration/cli tests/support/entrypoint_probe.py
git commit -m "feat: expose pipeline CLI commands"
```

### Task 14: Obsidian 插件、协议验证与 CliClient

**Files:**
- Create: `obsidian-plugin/manifest.json`
- Create: `obsidian-plugin/package.json`
- Create: `obsidian-plugin/tsconfig.json`
- Create: `obsidian-plugin/esbuild.config.mjs`
- Create: `obsidian-plugin/src/protocol.ts`
- Create: `obsidian-plugin/src/cli-client.ts`
- Create: `obsidian-plugin/src/request-file-manager.ts`
- Create: `obsidian-plugin/tests/protocol.test.ts`
- Create: `obsidian-plugin/tests/cli-client.test.ts`
- Create: `obsidian-plugin/tests/request-file-manager.test.ts`

- [ ] **Step 1: 创建插件构建配置**

`manifest.json`：

```json
{
  "id": "literature-pipeline",
  "name": "Literature Pipeline",
  "version": "0.1.0",
  "minAppVersion": "1.5.0",
  "description": "Convert Zotero stored PDFs into local Markdown.",
  "author": "Local User",
  "isDesktopOnly": true
}
```

`package.json`：

```json
{
  "name": "literature-pipeline",
  "version": "0.1.0",
  "private": true,
  "type": "module",
  "scripts": {
    "build": "node esbuild.config.mjs production",
    "dev": "node esbuild.config.mjs",
    "test": "vitest run",
    "typecheck": "tsc --noEmit"
  },
  "devDependencies": {
    "@types/node": "^20.17.0",
    "esbuild": "^0.25.0",
    "obsidian": "^1.8.0",
    "typescript": "^5.8.0",
    "vitest": "^3.2.0",
    "zod": "^3.25.0"
  }
}
```

`tsconfig.json` 目标 ES2022，启用 `strict`、`noUncheckedIndexedAccess` 和 Node types；esbuild 将 `obsidian`、`electron` 标为 external，输出 `main.js`。

- [ ] **Step 2: 写 Zod 协议失败测试**

```typescript
import { describe, expect, it } from "vitest";
import { taskEventSchema } from "../src/protocol";

describe("taskEventSchema", () => {
  it("accepts skipped events with warnings", () => {
    const result = taskEventSchema.parse({
      protocol_version: 1,
      run_id: "r1",
      sequence: 1,
      event: "item_skipped",
      timestamp: "2026-07-10T11:00:00Z",
      item: { item_key: "ABCD1234" },
      reason: "fingerprints_match",
      warnings: [],
    });
    expect(result.event).toBe("item_skipped");
  });

  it("rejects skipped events without warnings", () => {
    expect(() => taskEventSchema.parse({ event: "item_skipped" })).toThrow();
  });
});

type ProtocolState = {
  runId: string | null;
  expectedSequence: number;
  runStarted: boolean;
  runTerminal: boolean;
  activeItems: Set<string>;
  terminalItems: Set<string>;
};
```

除单行 Zod schema 外，测试必须通过 `ProtocolState` 验证完整流：正常单项、正常 batch；run_id 改变；sequence 2 后直接 4；第一条不是 run_started；item terminal 无 item_started；double item terminal；run terminal 后事件；两个 run terminal；active item 未结束却 run_completed。任何拒绝均返回稳定的插件协议错误，不把部分流当成成功。

- [ ] **Step 3: 写无 shell 进程客户端测试**

```typescript
import { EventEmitter } from "node:events";
import { describe, expect, it, vi } from "vitest";
import { CliClient } from "../src/cli-client";

type TestChild = EventEmitter & {
  stdout: EventEmitter;
  stderr: EventEmitter;
};

const testSettings = {
  zoteroDatabase: "C:/用户数据/Zotero Library/zotero.sqlite",
  zoteroDataDirectory: "C:/用户数据/Zotero Library",
  vaultOutputRoot: "文献库",
  markerOptionsJson: '{"output_format":"markdown"}',
  allowExternalImages: true,
  logLevel: "INFO",
  logMaxBytes: 5242880,
  logBackupCount: 3,
  logRetentionDays: 14,
};
const runStartedLine = '{"protocol_version":1,"run_id":"r","sequence":1,"event":"run_started","timestamp":"2026-07-10T11:00:00Z"}\n';

function testClient() {
  const child = new EventEmitter() as TestChild;
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  const spawn = vi.fn(() => child);
  return { child, client: new CliClient(spawn), spawn };
}

describe("CliClient", () => {
  it("spawns executable with argument array and parses JSONL", async () => {
    const child = new EventEmitter() as TestChild;
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    const spawn = vi.fn(() => child);
    const client = new CliClient(spawn);
    const promise = client.runTask("C:/Conda Envs/literature_database/python.exe", ["-m", "literature_pipeline", "convert"], testSettings);
    child.stdout.emit("data", Buffer.from('{"protocol_version":1,"run_id":"r","sequence":1,"event":"run_started","timestamp":"2026-07-10T11:00:00Z"}\n'));
    child.stdout.emit("data", Buffer.from('{"protocol_version":1,"run_id":"r","sequence":2,"event":"run_completed","timestamp":"2026-07-10T11:00:01Z","result_kind":"item_summary","summary":{"total":0,"succeeded":0,"succeeded_with_warnings":0,"skipped":0,"skipped_with_warnings":0,"failed":0}}\n'));
    child.emit("close", 0);
    const result = await promise;
    expect(spawn).toHaveBeenCalledWith(
      "C:/Conda Envs/literature_database/python.exe",
      expect.any(Array),
      expect.objectContaining({
        shell: false,
        env: expect.objectContaining({
          LITERATURE_PIPELINE_ZOTERO_DB: testSettings.zoteroDatabase,
          LITERATURE_PIPELINE_MARKER_OPTIONS_JSON: '{"output_format":"markdown"}',
        }),
      }),
    );
    expect(result.events).toHaveLength(2);
  });

  it("rejects exit zero without a run terminal", async () => {
    const { child, client } = testClient();
    const promise = client.runTask("python.exe", ["convert"], testSettings);
    child.stdout.emit("data", Buffer.from(runStartedLine));
    child.emit("close", 0);
    await expect(promise).rejects.toMatchObject({ code: "CLI_PROTOCOL_TERMINAL_MISSING" });
  });
});
```

- [ ] **Step 4: 安装 npm 依赖并确认测试失败**

Run:

```powershell
Set-Location obsidian-plugin
npm install
npm test
```

Expected: FAIL，protocol 和 client 模块不存在；生成并提交 `package-lock.json`。

- [ ] **Step 5: 实现 Zod 联合、查询客户端和流式任务客户端**

`protocol.ts` 对七种 event 建立严格 schema，并新增 `ListItemsResponse`、`InspectItemResponse`、`DoctorResponse`、`QueryErrorResponse` 的 Zod schema；字段、nullable/optional 和 stored/linked 枚举必须与 Python 查询模型一致。`run_completed` 再按 `result_kind` 验证 item summary 或 clean-temp summary，禁止多余字段。每个 `runTask` 创建独立 `ProtocolState`：首条必须是 run_started；锁定 run_id；`expectedSequence` 从 1 严格逐条加一；`activeItems`/`terminalItems` 验证 item 生命周期；run terminal 只能出现一次；run_completed 时 activeItems 必须为空；run terminal 后拒绝任何事件。`cli-client.ts` 使用 `child_process.spawn(executable, args, {shell: false, windowsHide: true, env})`；`runTask` 按换行缓冲 stdout，逐行 parse + Zod validate + protocol state transition；`runQuery` 收集完整 stdout，trim 前后空白后只接受一个 JSON document并用命令对应 schema 校验。stderr 只进入日志回调。

```typescript
export class CliClient {
  constructor(private readonly spawnProcess = spawn) {}

  runQuery<T>(
    executable: string,
    args: readonly string[],
    settings: PluginSettings,
    schema: z.ZodType<T>,
  ): Promise<T> {
    const env = buildPipelineEnvironment(process.env, settings);
    const child = this.spawnProcess(executable, [...args], { shell: false, windowsHide: true, env });
    return collectSingleJson(child, schema, queryErrorResponseSchema);
  }

  runTask(executable: string, args: readonly string[], settings: PluginSettings, onEvent?: (event: TaskEvent) => void): Promise<RunResult> {
    const env = buildPipelineEnvironment(process.env, settings);
    const child = this.spawnProcess(executable, [...args], { shell: false, windowsHide: true, env });
    return collectJsonLines(child, taskEventSchema, onEvent);
  }
}
```

`buildPipelineEnvironment` 将 Zotero DB/data、output root、稳定 Marker options JSON、external-image policy、log level/max bytes/backup count 写入对应 `LITERATURE_PIPELINE_*` 环境变量。Marker options 先由 Zod allowlist parse，再递归按键排序并 `JSON.stringify`；不把设置拼入 shell command。

```typescript
export function buildPipelineEnvironment(base: NodeJS.ProcessEnv, settings: PluginSettings): NodeJS.ProcessEnv {
  return {
    ...base,
    LITERATURE_PIPELINE_ZOTERO_DB: settings.zoteroDatabase,
    LITERATURE_PIPELINE_ZOTERO_DATA_DIR: settings.zoteroDataDirectory,
    LITERATURE_PIPELINE_OUTPUT_ROOT: settings.vaultOutputRoot,
    LITERATURE_PIPELINE_MARKER_OPTIONS_JSON: normalizeMarkerOptions(settings.markerOptionsJson),
    LITERATURE_PIPELINE_ALLOW_EXTERNAL_IMAGES: String(settings.allowExternalImages),
    LITERATURE_PIPELINE_LOG_LEVEL: settings.logLevel,
    LITERATURE_PIPELINE_LOG_MAX_BYTES: String(settings.logMaxBytes),
    LITERATURE_PIPELINE_LOG_BACKUP_COUNT: String(settings.logBackupCount),
    LITERATURE_PIPELINE_LOG_RETENTION_DAYS: String(settings.logRetentionDays),
  };
}
```

`runQuery` 测试覆盖 list-items 正常分页与 cursor 传递、inspect-item 多附件、doctor 正常与查询错误、前后空白、两个 JSON document、普通文本污染、非零退出但带结构化错误、schema 不匹配；非零退出时优先解析 `QueryErrorResponse`，stderr 不参与结果解析。`runTask` 状态机测试覆盖正常单项、正常 batch、正常 run_failed、run_id 改变、sequence 重复/跳号、第一条非 run_started、item terminal 无 start、double item terminal、terminal missing、双 run terminal、terminal 后事件、active item 未结束却 completed、损坏 JSON、stdout 普通文本、stderr 隔离、非零退出且已有/没有 terminal。`dispose()` 终止所有活动 child；插件 `onunload()` 必须调用它并使 UI `running=false`。

- [ ] **Step 6: 实现 batch request file 生命周期**

```typescript
type BatchRequestItem = {
  item_key: string;
  attachment_key?: string;
};

class RequestFileManager {
  async createBatchRequest(items: readonly BatchRequestItem[]): Promise<string>;
  async remove(path: string): Promise<void>;
}
```

`createBatchRequest(items)` 只序列化 `{"schema_version":1,"items":[{"item_key":"ABCD1234","attachment_key":"EFGH5678"}]}`；`attachment_key` 未选择时省略。文件位于 OS temp 或插件专用系统 cache，不得写入 Vault，也不得包含 PDF、Zotero DB、Vault、Python 环境的绝对路径。实现顺序固定为：随机临时文件 -> UTF-8 写入 -> flush/fsync/close -> 原子 rename 为正式 request file -> 启动 CLI -> 调用方 `finally` 执行 `remove(path)`；删除失败只写插件日志，不改变 run terminal。插件卸载时清理本插件本次会话尚存的 request files。

测试覆盖中文/空格 temp 路径、写完后才 spawn、spawn 失败清理、任务中途失败清理、插件卸载清理和清理失败不改变任务结果。

- [ ] **Step 7: 运行插件测试和构建**

Run:

```powershell
npm test
npm run typecheck
npm run build
```

Expected: Vitest 通过；TypeScript 0 errors；生成 `obsidian-plugin/main.js`。

- [ ] **Step 8: 提交插件协议层**

```powershell
Set-Location ..
git add obsidian-plugin/manifest.json obsidian-plugin/package.json obsidian-plugin/package-lock.json obsidian-plugin/tsconfig.json obsidian-plugin/esbuild.config.mjs obsidian-plugin/src/protocol.ts obsidian-plugin/src/cli-client.ts obsidian-plugin/src/request-file-manager.ts obsidian-plugin/tests
git commit -m "feat: add desktop plugin CLI client"
```

#### Task 14.2: Obsidian 设置、文献选择与进度 UI

**Files:**
- Create: `obsidian-plugin/src/settings.ts`
- Create: `obsidian-plugin/src/item-picker.ts`
- Create: `obsidian-plugin/src/progress-view.ts`
- Create: `obsidian-plugin/src/main.ts`
- Create: `obsidian-plugin/tests/settings.test.ts`
- Create: `obsidian-plugin/tests/progress-view.test.ts`
- Create: `obsidian-plugin/tests/model-download-flow.test.ts`

- [ ] **Step 1: 写设置校验测试**

```typescript
import { describe, expect, it } from "vitest";
import { settingsSchema } from "../src/settings";

describe("settingsSchema", () => {
  it("requires desktop paths and defaults the conda environment", () => {
    const settings = settingsSchema.parse({
      pythonExecutable: "C:/Miniconda/envs/literature_database/python.exe",
      cliExecutable: "literature-pipeline",
      zoteroDatabase: "C:/Users/me/Zotero/zotero.sqlite",
      zoteroDataDirectory: "C:/Users/me/Zotero",
      vaultOutputRoot: "文献库",
      markerOptionsJson: '{"output_format":"markdown"}',
      allowExternalImages: true,
      logLevel: "INFO",
      logMaxBytes: 5242880,
      logBackupCount: 3,
      logRetentionDays: 14,
    });
    expect(settings.condaEnvironment).toBe("literature_database");
  });
});
```

- [ ] **Step 2: 写进度 reducer 测试**

将协议 event 归约为 UI state；测试 succeeded、succeeded_with_warnings、skipped、skipped_with_warnings、failed 五类；进程异常退出时 `running=false` 且保留最后 sequence。

```typescript
it("stops running after an abnormal process exit", () => {
  const state = reduceRunState(initialRunState, { type: "process_closed", exitCode: 2 });
  expect(state.running).toBe(false);
  expect(state.error?.code).toBe("CLI_PROCESS_EXITED");
});
```

- [ ] **Step 3: 运行测试并确认失败**

Run: `Set-Location obsidian-plugin; npm test`

Expected: FAIL，settings 和 progress reducer 尚不存在。

- [ ] **Step 4: 实现设置页和命令启动优先级**

设置字段：Zotero DB、Zotero data directory、Python executable、CLI executable、可选 Conda executable、环境名、Vault output root、Marker options JSON、external-image policy、日志级别/轮换大小/保留数量/保留天数。启动优先级固定：直接 CLI -> 指定 Python `-m literature_pipeline` -> `conda run -n literature_database python -m literature_pipeline`。所有路径作为独立 args，不拼接 shell 字符串。设置保存/恢复、稳定 options JSON、日志 retention days 和中文/空格 executable 路径均有 Vitest。

- [ ] **Step 5: 实现 ItemPickerModal**

Modal 打开时通过 `runQuery` 调用 `list-items --limit 50`；支持搜索、collection filter、has-convertible-pdf filter、下一页 cursor；选择 item 后通过 `runQuery` 调用 `inspect-item`，多 PDF 显示附件标题、stored/linked 类型、默认选择和选择原因。linked PDF 不允许提交转换，linked-only item 的 `has_convertible_pdf=false` 且无默认项。提交单项或批量 request 时只传 item/attachment key；批量命令使用 `RequestFileManager` 创建文件，并在 `runTask` 的 `finally` 中删除。

- [ ] **Step 6: 实现 ProgressView 和主插件**

`main.ts` 注册：

```typescript
this.addCommand({ id: "open-literature-picker", name: "选择 Zotero 文献", callback: () => this.openPicker() });
this.addCommand({ id: "run-literature-doctor", name: "检查文献流水线环境", callback: () => this.runDoctor() });
this.addRibbonIcon("library", "文献转换", () => this.openPicker());
```

进度 UI 显示总数、当前 item、五类终态计数和可展开 warnings；clean-temp 按独立 summary 显示清理计数；不在 UI 中重复实现增量决策。`run_failed`、terminal missing、双 terminal、异常退出和 JSON 解析错误都必须清除 running 状态。

Doctor UI 通过 `runQuery` 调用普通 doctor，并在 `DoctorResponse.checks` 中查找 `name="marker-models"` 且 `code="MARKER_MODEL_DOWNLOAD_REQUIRED"` 的 check；不得访问不存在的 `DoctorResponse.error`。发现该 check 时显示确认对话框，明确网络、磁盘和耗时风险；只有用户确认后才调用 `doctor --full --allow-model-download`，完成后重新运行普通 doctor。用户取消时不 spawn 下载进程、UI 回到 idle，且不合成 `run_failed`。测试覆盖确认、取消、下载失败、下载成功后复查，以及任何无确认路径都不得带 `--allow-model-download`。

- [ ] **Step 7: 运行插件测试、类型检查和构建**

Run:

```powershell
npm test
npm run typecheck
npm run build
```

Expected: 所有 reducer/settings/client 测试通过；构建生成单个 `main.js`。

- [ ] **Step 8: 手工加载插件**

将 `main.js`、`manifest.json` 放入测试 Vault 的 `.obsidian/plugins/literature-pipeline/`，重载 Obsidian。确认插件只在桌面端启用、设置页可保存、列表可分页、异常 CLI 路径能显示错误且不永久 running。

- [ ] **Step 9: 提交插件 UI**

```powershell
Set-Location ..
git add obsidian-plugin/src obsidian-plugin/tests
git commit -m "feat: add literature selection and progress UI"
```

### Task 15: 端到端验收、覆盖率与发布检查

**Files:**
- Create: `tests/e2e/test_pipeline.py`
- Create: `tests/e2e/test_release_pipeline.py`
- Create: `tests/__init__.py`
- Create: `tests/support/__init__.py`
- Create: `tests/support/fake_cli.py`
- Create: `tests/support/fakes.py`
- Create: `scripts/check_coverage_thresholds.py`
- Create: `docs/development.md`
- Create: `docs/manual-test-checklist.md`
- Modify: `pyproject.toml`

- [ ] **Step 1: 创建测试专用 fake composition root**

`tests.support.fake_cli` 复用生产 Typer app 和协议 Writer，但把 `dependencies.build_container()` 替换为内存 fake repository、合法 stored PDF fixture 和确定性 fake converter。它只能通过 `python -m tests.support.fake_cli` 运行，不注册 console script、不接受启用 fake 的生产 CLI 参数，并设置 guard 拒绝从 site-packages/生产安装位置加载。subprocess E2E 明确断言 Marker import/model cache/download 均未发生。

```python
from pathlib import Path

from literature_pipeline.cli import dependencies
from tests.support.fakes import build_fake_container


def main() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    if Path.cwd().resolve() != repository_root:
        raise SystemExit("fake CLI is only available from the repository test root")
    dependencies.build_container = build_fake_container
    from literature_pipeline.cli.app import main as production_main
    production_main()


if __name__ == "__main__":
    main()
```

`tests/support/fakes.py` 中的 fake converter 实现 `convert(pdf_path, workdir)`，返回固定 Markdown/PNG bytes，并把收到的 item workdir 写入测试状态文件；构造 `MarkerAdapter` 时同时注入 fake `runtime_inspector`、`fingerprint_cache` 和 `runtime_descriptor_factory`，因此 subprocess fake 的 `identity()` 可稳定执行且不加载 Marker。E2E 断言两个 batch item 收到不同 `<run-id>/<item-key>/marker` 目录、目录不在 Vault、converter factory 只调用一次、没有 `marker` module import 和模型缓存目录。

- [ ] **Step 2: 写端到端测试**

```python
import hashlib
import json
import subprocess
import sys


def test_fake_subprocess_convert_then_skip(e2e_workspace) -> None:
    command = [
        sys.executable,
        "-m",
        "tests.support.fake_cli",
        "convert",
        "--item-key",
        "ABCD1234",
        "--vault",
        str(e2e_workspace.vault),
    ]
    first = subprocess.run(command, check=True, capture_output=True, text=True)
    first_events = [json.loads(line) for line in first.stdout.splitlines()]
    assert any(row["event"] == "item_succeeded" for row in first_events)
    article = e2e_workspace.article
    first_hash = hashlib.sha256(article.read_bytes()).hexdigest()

    second = subprocess.run(command, check=True, capture_output=True, text=True)
    second_events = [json.loads(line) for line in second.stdout.splitlines()]
    assert any(row["event"] == "item_skipped" for row in second_events)
    assert hashlib.sha256(article.read_bytes()).hexdigest() == first_hash
```

该测试是真实 subprocess，不依赖 pytest monkeypatch 跨进程传播。真实 Marker 测试标记为 `marker`；默认 CI 运行 fake composition root，手工发布门运行真实 Marker e2e。

- [ ] **Step 3: 完成手工恢复清单**

`docs/manual-test-checklist.md` 必须逐项记录：Windows/macOS/Linux、中文/空格路径、真实 Zotero DB 只读、首次转换、批量单项失败继续、skip、force、metadata refresh、notes 保护、锁竞争、stale lock、每个 transaction 状态、completed-invalid、repair 不采纳正文、clean-temp 保守删除、模型缓存复用和 `--rehash-models`。

- [ ] **Step 4: 编写开发运行文档**

`docs/development.md` 包含：环境更新命令、安装命令、`literature-pipeline ...` 与 `python -m literature_pipeline ...` 两种等价 CLI 示例、插件构建/加载、测试分层、模型下载授权、日志位置、fixture 更新流程和故障诊断入口。不得记录个人 Zotero/Vault 绝对路径，也不得示例内部 CLI module 路径。

- [ ] **Step 5: 运行 Python 全量自动检查**

Run:

```powershell
conda run -n literature_database ruff check src tests
conda run -n literature_database mypy src
conda run -n literature_database python -m pytest -m "not marker" --cov=src/literature_pipeline --cov-report=term-missing --cov-report=json --cov-fail-under=85
conda run -n literature_database python scripts/check_coverage_thresholds.py coverage.json
```

`check_coverage_thresholds.py` 读取 coverage JSON，按路径后缀查找 `transaction.py`、`write_lock.py`、`verifier.py`，任一 `summary.percent_covered < 90` 即打印文件和实际值并 exit 1。Expected: Ruff/mypy exit code 0；非 Marker 测试全部通过；总体至少 85%，三个关键文件各自至少 90%。

```python
import json
import sys
from pathlib import Path


THRESHOLDS = {"transaction.py": 90.0, "write_lock.py": 90.0, "verifier.py": 90.0}


def main(report_path: Path) -> int:
    files = json.loads(report_path.read_text(encoding="utf-8"))["files"]
    failures: list[str] = []
    for suffix, minimum in THRESHOLDS.items():
        matches = [data for name, data in files.items() if Path(name).name == suffix]
        if len(matches) != 1:
            failures.append(f"{suffix}: expected one coverage entry, found {len(matches)}")
            continue
        actual = float(matches[0]["summary"]["percent_covered"])
        if actual < minimum:
            failures.append(f"{suffix}: {actual:.2f}% < {minimum:.2f}%")
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
```

- [ ] **Step 6: 运行插件全量检查**

Run:

```powershell
Set-Location obsidian-plugin
npm ci
npm test
npm run typecheck
npm run build
Set-Location ..
```

Expected: Vitest、TypeScript 和 esbuild 全部 exit code 0。

- [ ] **Step 7: 运行真实 CLI + Marker 发布门**

`tests/e2e/test_release_pipeline.py` 同时标记 `@pytest.mark.marker` 和 `@pytest.mark.release`。测试通过 `sys.executable -m literature_pipeline convert ...` 启动真实 CLI、真实 composition root 和真实 Marker，使用临时 Vault 与 Zotero fixture，断言完整链路产生 `generated/article.md`、`generated/assets/`、`generated/manifest.json`，不存在 `generated/generated/`；第二次执行得到 `item_skipped` 且正文 hash 不变。该测试不得 monkeypatch converter 或绕过 OutputBuilder、VaultExporter、TransactionManager。

Run:

```powershell
$env:LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD='1'
if (-not $env:LITERATURE_PIPELINE_TEST_VAULT) { throw 'Set LITERATURE_PIPELINE_TEST_VAULT to an existing test Vault path.' }
conda run -n literature_database python -m pytest tests/marker -m marker -v
conda run -n literature_database python -m pytest tests/e2e/test_release_pipeline.py -m "marker and release" -v
conda run -n literature_database python -m literature_pipeline doctor --vault $env:LITERATURE_PIPELINE_TEST_VAULT --full --rehash-models
```

Expected: adapter smoke 与真实 CLI 全链路通过；doctor 返回成功 JSON；第二次真实 CLI 转换 skip 并复用模型指纹缓存，不重新读取全部权重。

- [ ] **Step 8: 执行设计验收矩阵**

逐条对照设计文档第 22 节，将每条映射到自动测试名称或手工检查记录。没有证据的条目不得标记完成。

- [ ] **Step 9: 提交端到端与文档**

```powershell
git add tests/e2e tests/support tests/__init__.py scripts/check_coverage_thresholds.py docs/development.md docs/manual-test-checklist.md pyproject.toml
git commit -m "test: verify phase one pipeline end to end"
```

## 7. 测试分层与执行频率

| 测试层 | 是否加载 Marker | 运行时机 | 命令 |
| --- | --- | --- | --- |
| Unit | 否 | 每个任务 | `python -m pytest tests/unit -q` |
| Integration | 否，使用 fake adapter | 每个 Python 提交 | `python -m pytest tests/integration -q` |
| Plugin | 否，模拟 child process | 每个插件提交 | `npm test` |
| Marker smoke | 是 | MarkerAdapter 变更、发布前 | `python -m pytest tests/marker -m marker -v` |
| Fake E2E | 否 | 普通 CI | `python -m pytest tests/e2e -m "not marker" -v` |
| Release E2E | 是 | Phase 1 发布前 | `python -m pytest tests/e2e/test_release_pipeline.py -m "marker and release" -v` |

禁止让普通 unit/integration 测试隐式下载模型。所有真实模型测试必须有 `marker` 标记和显式环境变量授权。

## 8. Fixture 设计

- Zotero fixture：由 Python builder 动态生成，包含普通 item、相同修改时间、stored/linked attachment、多 PDF、collection 层级和特殊字符元数据。
- PDF fixture：Task 6 的 ReportLab builder 在测试临时目录生成项目自有合法 PDF，包含文本、表格和图片；不提交伪造 PDF 二进制。
- Marker fixture：保存经过人工检查的抽象 `MarkerResult`，不提交第三方模型或大文件。
- Vault fixture：按每个事务状态动态生成，测试后断言 `notes.md` 与 `derived/` 内容 hash。
- Lock fixture：使用当前测试进程和伪造 process-start time，避免依赖 sleep 或真实陈旧时间。

## 9. 评审修订完成检查

- [x] 危险本地 Markdown 引用在转换 normalizer 中统一立即抛 `MARKER_OUTPUT_INVALID`；`unsafe_asset_references` 仅属于 GeneratedOutputValidator verify/report-only 诊断。
- [x] `RecoverySourceContext` 有 accessible/source 一致性 validator，`_resolve_recovery_source()` 让 inaccessible 在 completed-invalid recovery 前真实可达且不吞 unrelated error。
- [x] `TaskProtocolSession` 是长任务唯一状态机与 terminal owner；同一 writer 保持 run_id/sequence，顶层不重复输出 task error。
- [x] `run_cli(args, protocol_output, run_context)` 统一生产与测试入口；参数错误由 run_cli/subprocess 验证，CliRunner 不冒充 main wrapper。
- [x] `VaultExporter.write_staging()` 接收完整 `TransactionHandle`，并验证 handle/journal/lock/operation/item/containment 后写入。
- [x] `TransactionManager.begin()` 验证安全 item key 与 `_items` real path并负责首次创建 item root；空 root、journal/staging 失败语义可恢复。
- [x] 所有 orchestrator `convert_one()` 测试显式传入 item workdir，workdir 不降级为 optional。
- [x] Marker conversion 与 OutputBuilder prepare 在 begin 前完成，事务现场只覆盖真正的 Vault 写入阶段。
- [x] ProtocolOutput 以 UTF-8、`newline="\n"` 打开，查询 JSON 与每条 JSONL 均恰好一个 LF且 Windows 不产生 CRLF。
- [x] ReleaseResult、RecoverySourceContext、StaleLockClearResult 有状态 validator；PromotionResult 删除 promoted bool，失败统一抛 PipelineError。
- [x] 插件 `ProtocolState` 验证完整 JSONL 流的 run_id、sequence、item 生命周期和唯一 run terminal，而不只校验单行 Zod schema。
- [x] Task 7 先实现可独立测试的 begin/mark_staging_validated；Task 8 不再反向依赖 Task 9，完整 recovery 留在 Task 9。
- [x] ManifestStore 只处理 manifest schema/内部字段；GeneratedOutputValidator 是 generated 文件系统输出的唯一校验组件。
- [x] ProtocolOutput 与 RunContext 在参数解析前创建，正常查询、JSONL、PipelineError、INTERNAL_ERROR 和 Click 参数错误共用唯一 duplicated stdout stream。
- [x] ExternalImagePolicy 从 Settings 映射并构造注入 normalizer，HTTP/HTTPS allow/reject、永久拒绝本地危险路径、fingerprint 变化和 terminal warning 均有测试。
- [x] Task 6 增加 Marker 1.10.2 compatibility probe，并把临时文件保证限定为流水线显式创建的受控 workdir。
- [x] marker-pdf、huggingface-hub 与 Pillow 按生产直接 import 显式声明，最终范围由 compatibility probe 锁定。
- [x] Task 10 只负责 Notes 所有权与 metadata transaction integration，不重复实现 exporter、synchronizer 或 validator。
- [x] help/version/shell completion 明确排除在业务协议外，operational commands 仍严格使用 JSON/JSONL。
- [x] frontmatter serializer 的末尾 LF、额外分隔 LF、Windows 规范化、空 body 与 body-owned LF 契约已冻结。
- [x] temp owner kind 区分 marker_workdir/diagnostic_workdir，两类使用相同安全校验和 clean-temp summary。
- [x] TransactionManager.begin 在 staging 写入前原子创建 journal，并分配 TransactionHandle/staging_dir；journal 有而 staging 无的恢复规则已定义。
- [x] attachment、PreparedOutput、ValidationResult、PromotionResult、notes 与 logging warnings 均有承载模型，merge_warnings 保序去重并驱动 with_warnings summary。
- [x] ConverterPort/MarkerAdapter 接收 item workdir；batch run root、owner metadata、item 子目录、finally 清理和 Cleaner 协议一致。
- [x] Task 0 在实现前冻结查询、长任务、batch、inspect-item 与错误码协议；Task 2 不再临时修改设计。
- [x] DoctorResponse 只使用 ok/checks，检查失败与 QueryErrorResponse 的执行失败语义分离。
- [x] 显式 refresh 在 generated 检查前恢复 backup_moved 等事务状态。
- [x] linked candidate 只展示、不参与 stored 默认选择；linked-only 的 has_convertible_pdf 为 false。
- [x] CliRunner 与真实 console/module subprocess 共同覆盖错误包装，unexpected exception 使用 INTERNAL_ERROR。
- [x] 模型指纹以 (root_id, relative_path) 为文件键，多 root 同名文件不冲突。
- [x] SourceSnapshot 是 source size/mtime/hash 的唯一入口，hash 前后 stat 并拒绝不一致快照。
- [x] MarkerMarkdownNormalizer 与 GeneratedOutputValidator 职责分离；contracts 自由状态字符串已枚举化并由模型 validator 保证一致性。
- [x] AttachmentCandidate 含 parent item、title、stored/linked、主全文标记；inspect-item 的 Python/Zod schema 和排序字段一致。
- [x] MarkerAdapter 显式注入 runtime inspector、fingerprint cache 和 fake runtime descriptor，真实、unit fake、subprocess fake 都可生成 identity。
- [x] staging 根直接包含 article/assets/manifest，promotion 不会产生 `generated/generated/`。
- [x] transaction recovery 拆为 inspect/apply 两阶段，completed-invalid 使用 source accessibility 和 backup 数量做确定性决策。
- [x] 插件使用 `runQuery` 处理单 JSON 查询、`runTask` 处理 JSONL 长任务，两条协议路径分别校验。
- [x] console script 和 `python -m literature_pipeline` 入口等价，插件与文档不再启动 `literature_pipeline.cli.app` module。
- [x] RequestFileManager 定义原子写入、最小字段、finally 清理、卸载清理和清理失败语义。
- [x] 显式 refresh-metadata 不调用 Marker、不回退 full conversion，异常矩阵和 batch 继续语义完整。
- [x] doctor 的 `--clear-stale-lock` 实际调用锁服务，并覆盖 active/stale/invalid/uncertain/changed 状态。
- [x] Task 2 创建跨模块 contracts 并设置独立 mypy 门，不再承诺未定义类型。
- [x] 同一图片重复引用不消费 asset；同名同内容去重，同名异内容按 identity 或明确报 ambiguous。
- [x] TaskEvent 包含七种事件，summary/details/sequence/terminal 约束完整，`result_kind` 纳入 Task 0 协议冻结。
- [x] 日志保留天数贯通 Settings、环境变量、插件和 doctor 清理；模型下载需要插件显式确认。
- [x] Task 1 不再提前测试第三方 stdout；真实 CLI + Marker + promotion + skip 作为可选发布门。
- [x] 公开业务接口只抛 `PipelineError`，原生异常在 adapter/repository/store 边界转换。
- [x] ErrorProblem 与 WarningProblem 使用枚举 code，unexpected fallback 不输出 traceback 到 stdout。
- [x] 完整 Settings、插件 env 注入、Marker options 稳定 JSON/config hash/fingerprint 链路已定义。
- [x] MarkerAdapter identity、实际 runtime model roots、同进程复用、下载策略和第三方 stdout 隔离已定义。
- [x] OutputBuilder、PreparedOutput、VaultExporter、MetadataSynchronizer、图片命名和 staging 验证已定义。
- [x] item task 与 clean-temp 使用严格且不同的 summary，每个长任务只有一个 run terminal。
- [x] PDF 候选 discovery 与 magic validation 分离，warning 矩阵和跨平台 Windows 路径规则已定义。
- [x] batch 全程持有一次 Vault lock，release 失败只发 `run_failed`，stale cleanup 使用 process identity 双检。
- [x] notes 由历史 success manifest 驱动，用户删除后自动流程不重建，仅 `init-notes` 显式创建。
- [x] 插件 terminal success/missing/double/failure、JSON 噪声、exit code、dispose 和 running reset 测试已定义。
- [x] SQLite URI 使用 `as_uri()` 百分号编码并覆盖中文、空格、`#`、`?`、`%` 和 Windows drive。
- [x] rotating log、诊断脱敏、Marker temp owner metadata 和 clean-temp 保守删除已定义。
- [x] 合法 PDF builder 在 Marker smoke 前创建，fake subprocess composition root 不进入生产命令。
- [x] frontmatter/fingerprint 完整字段测试和 transaction 参数化崩溃矩阵已展开。
- [x] Typer/Click 参数错误结构化，关键文件单独 90% 覆盖率脚本可执行。

## 10. Definition of Done

Phase 1 只有同时满足以下条件才完成：

- 九个 CLI 命令与设计契约一致，查询 JSON 和长任务 JSONL 均可严格解析。
- 正常与异常 operational protocol 输出只通过一个 `ProtocolOutput` stream；help/version/completion 保持人类可读。
- 长任务只由一个 `TaskProtocolSession` 管理 run/item 状态和 terminal；查询错误不创建 task event，所有 INTERNAL_ERROR 只输出一次。
- `run_cli()` 与 console/module 入口对缺参、未知参数、非法值、request file、PipelineError 和 unexpected exception 产生等价 payload。
- Task 0 已完成并有 protocol v1 重新批准记录；Python Pydantic、插件 Zod 和协议示例逐字段一致。
- console script 与 `python -m literature_pipeline` 等价；插件对查询调用 `runQuery`、对长任务调用 `runTask`。
- inspect-item 展示 stored/linked、多附件标题和默认选择原因，但 linked attachment 不进入转换。
- 所有非失败 item 终态含 warnings，五类 summary 计数互斥且总和正确。
- Zotero SQLite 在集成和真实检查中保持只读。
- source PDF 在 skip 前通过唯一 `snapshot_source_pdf()` 生成 size/mtime_ns/sha256，一次执行内不重复 hash。
- converter fingerprint 覆盖 Marker package、模型内容、配置、external-image policy 和全部规范化版本；正常启动复用持久化模型缓存。
- 模型文件缓存键包含逻辑 root_id，多 artifact 中同名相对路径不会互相覆盖。
- metadata refresh 前后 Markdown body bytes 完全一致。
- frontmatter serializer 固定输出末尾一个 LF，article assembler 只追加一个分隔 LF；空 body 与 body-owned leading LF 测试通过。
- 显式 metadata refresh 不调用 Marker、不自动 full conversion，batch 单项失败后继续。
- ManifestStore 不访问 article/assets；所有 generated 文件系统完整性只由 GeneratedOutputValidator 验证。
- 危险本地 Markdown 引用在转换阶段立即失败；仅 verify/report-only 可报告 `unsafe_asset_references`。
- Marker 与 OutputBuilder 在 Vault 事务开始前完成；准备写 Vault 时 TransactionManager 安全创建/复用 item root、写 journal 并分配 staging，再经过验证、staging_validated 和 promotion，失败时不覆盖旧输出。
- staging 内没有嵌套 generated；completed-invalid recovery 基于 source context 决策并正确管理 evidence。
- completed-invalid recovery 可真实收到 `RecoverySourceContext(accessible=False, source=None)`，恢复优先于后续新转换的 source 错误。
- lock acquire/release/stale cleanup 都通过 owner 和 process identity 测试。
- `verify --repair` 不通过改写 manifest hash 采纳未知正文。
- `clean-temp` 不删除 generated、derived、notes、活动事务或不确定现场。
- Marker 临时目录按 run/item 隔离，doctor 诊断目录使用独立 owner kind；两类 active/uncertain workdir 均不被 Cleaner 删除。
- Marker 1.10.2 compatibility probe 已记录构造参数、配置字段、artifact identity、output_dir 与实际文件位置；所有生产直接 import 均有直接依赖声明。
- Obsidian 插件 `isDesktopOnly=true`，无 shell 启动 CLI，异常退出后 UI 停止 running。
- 插件除逐行 Zod 校验外还验证完整 JSONL 状态机，拒绝 run_id/sequence/item lifecycle/run terminal 冲突。
- 插件 batch request file 原子创建且 finally/卸载清理；模型下载未经用户确认不得启动。
- 插件所有 Phase 1 设置通过受控环境变量传入 Python，Marker options 规范化后参与 config hash 和完整 fingerprint。
- Marker identity 来自实际加载 runtime，MarkerResult 经 OutputBuilder/VaultExporter/TransactionManager 到 generated 的调用链完整。
- item task 与 clean-temp 使用各自严格 summary；所有来源 warning 保序去重进入 item terminal；Typer 参数错误和 INTERNAL_ERROR 不污染 stdout。
- Python 自动测试、静态检查、插件测试与构建全部通过，真实 Marker smoke 和真实 CLI release E2E 有发布记录。

## 11. 推荐实施顺序

严格按 Task 0 -> 15 执行。Task 0 先冻结公开协议（含 TaskProtocolSession/run_cli 与完整插件流状态机）并重新批准；Task 1-5 完成基础与数据契约；Task 6 验证 Marker runtime；Task 7 完成安全 item root 与最小事务启动，Task 8 构建并验证输出，Task 9 完成锁与完整恢复，Task 10-11 完成 notes/metadata 集成与协调；Task 12-13 完成诊断与 CLI；Task 14 实现插件；Task 15 统一验收。Task 0 未批准不得开始 Task 1，也不得为了先看到 UI 而在插件中复制 Python 的业务决策。
