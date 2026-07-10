# 文献转换流水线 Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**状态：已批准进入 Phase 1 实现**

**批准依据：全部 P0 修订项已完成，关键接口、协议和测试链路一致。**

**Goal:** 在个人单机环境中实现可由 Obsidian 桌面插件调用的 Zotero stored PDF -> Marker -> Markdown 流水线，并满足已批准设计中的事务、锁、增量转换、诊断和 JSON/JSONL 契约。

**Architecture:** Python 包承担全部数据访问、转换决策、文件事务和诊断逻辑，通过 Typer CLI 暴露查询与长任务命令。Obsidian 插件只负责配置、文献选择、进程启动和协议事件展示；Marker 被隔离在延迟加载的 `MarkerAdapter` 中，核心业务通过 Protocol 接口和测试替身验证。

**Tech Stack:** Python 3.11、marker-pdf 1.10.2、Typer、Pydantic v2、PyYAML、markdown-it-py、Beautiful Soup、SQLite、pytest、Ruff、mypy；TypeScript、Obsidian API、Node.js 20、esbuild、Vitest、Zod。

---

## 1. 实施边界与依据

本计划实现 [设计方案](../specs/2026-07-10-literature-pipeline-design.md) 的 Phase 1，不增加 Group Library、linked attachment、catalog、collection index、分布式锁、AI 摘要或知识图谱。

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
marker = ["marker-pdf==1.10.2"]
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
  config.py
  logging_config.py
  domain/
    errors.py
    models.py
    ports.py
  protocol/
    events.py
    writer.py
  zotero/
    schema.py
    repository.py
    attachments.py
  conversion/
    marker_adapter.py
    model_fingerprint.py
    markdown.py
    output_builder.py
    temp_workdir.py
    orchestrator.py
  vault/
    paths.py
    frontmatter.py
    manifest.py
    exporter.py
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
    SOURCE_UNAVAILABLE_FOR_REPAIR = "SOURCE_UNAVAILABLE_FOR_REPAIR"
    COMPLETED_OUTPUT_INVALID = "COMPLETED_OUTPUT_INVALID"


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

unexpected exception 由 CLI 最外层捕获：stdout 仅输出 `run_failed` 或查询错误 JSON，不输出 traceback；完整 traceback 经脱敏后写入 rotating log 和 stderr。

### 4.2 领域模型

`src/literature_pipeline/domain/models.py` 的最小公开模型：

```python
from datetime import datetime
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
    item_key: str
    attachment_key: str
    content_type: str | None
    stored_filename: str
    accessible: bool
    selection_reason: str | None = None


class SelectedAttachment(AttachmentCandidate):
    source_path: Path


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
    fingerprint_sha256: str


class MarkerAsset(StrictModel):
    original_name: str
    content: bytes
    source_index: int


class MarkerResult(StrictModel):
    markdown: str
    images: tuple[MarkerAsset, ...]
    metadata: dict[str, object] = Field(default_factory=dict)


class MarkerRuntimeDescriptor(StrictModel):
    package_version: str
    model_id: str
    model_roots: tuple[Path, ...]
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
    SelectedAttachment,
)


class ZoteroRepositoryPort(Protocol):
    def get_item(self, item_key: str) -> ItemMetadata: ...
    def list_attachments(self, item_key: str) -> tuple[AttachmentCandidate, ...]: ...


class AttachmentResolverPort(Protocol):
    def resolve(self, item_key: str, attachment_key: str | None = None) -> SelectedAttachment: ...


class ConverterPort(Protocol):
    def identity(self, *, force_rehash: bool = False) -> ConverterIdentity: ...
    def convert(self, pdf_path: Path) -> MarkerResult: ...


class EventSink(Protocol):
    def emit(self, event: object) -> None: ...


class BatchRunner(Protocol):
    def run(self, items: Iterable[str], vault: Path, sink: EventSink) -> None: ...
```

Protocol 方法中的省略号是 Python Protocol 的合法空实现，不代表未定义的业务逻辑。

### 4.4 CLI 返回协议

查询命令只输出一个 JSON；长任务每行一个 JSONL。`src/literature_pipeline/protocol/events.py` 使用判别联合：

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


class ItemRunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    total: int
    succeeded: int
    succeeded_with_warnings: int
    skipped: int
    skipped_with_warnings: int
    failed: int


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
        return self


TaskEvent = Annotated[
    Union[ItemSucceeded, ItemSkipped, ItemFailed, RunCompleted],
    Field(discriminator="event"),
]
```

`run_started`、`item_started` 和 `run_failed` 使用同一基类。普通 item 长任务使用 `result_kind="item_summary"`；`clean-temp` 使用 `result_kind="clean_temp_summary"` 和独立 details。Pydantic 拒绝多余字段，每个长任务状态机只允许一个 `run_completed` 或 `run_failed`。

### 4.5 关键服务签名

```python
class ModelFingerprintCache:
    def resolve(self, model_id: str, roots: tuple[Path, ...], force_rehash: bool = False) -> str: ...


class ManifestStore:
    def load(self, generated_dir: Path) -> Manifest: ...
    def validate_outputs(self, generated_dir: Path, manifest: Manifest) -> ValidationResult: ...
    def serialize(self, manifest: Manifest) -> bytes: ...


@dataclass(frozen=True)
class PreparedOutput:
    article_bytes: bytes
    assets: dict[str, bytes]
    manifest: Manifest


class OutputBuilder:
    def prepare(
        self,
        marker_result: MarkerResult,
        metadata: ItemMetadata,
        attachment: SelectedAttachment,
        identity: ConverterIdentity,
        source_sha256: str,
        converted_at: datetime,
    ) -> PreparedOutput: ...


class VaultExporter:
    def write_staging(self, item_dir: Path, run_id: str, prepared: PreparedOutput, lock: LockIdentity) -> Path: ...
    def validate_staging(self, staging_dir: Path, manifest: Manifest) -> ValidationResult: ...


class MetadataSynchronizer:
    def prepare(
        self,
        generated_dir: Path,
        metadata: ItemMetadata,
        source_sha256: str,
        refreshed_at: datetime,
    ) -> PreparedOutput: ...


class SimpleWriteLock:
    def acquire(self, vault: Path, run_id: str, command: str) -> LockIdentity: ...
    def release(self, expected_identity: LockIdentity) -> ReleaseResult: ...


class TransactionManager:
    def recover(self, item_dir: Path, lock: LockIdentity) -> RecoveryResult: ...
    def promote(self, item_dir: Path, staging_dir: Path, lock: LockIdentity) -> PromotionResult: ...


class ConversionOrchestrator:
    def convert_one(self, request: ConvertRequest, lock: LockIdentity) -> ItemOutcome: ...
    def refresh_metadata(self, request: RefreshRequest, lock: LockIdentity) -> ItemOutcome: ...
```

这些签名在 Task 2 中落实为可导入类型；后续任务不得自行改名。

## 5. 开发阶段与质量门

| 阶段 | 交付物 | 进入下一阶段的门槛 |
| --- | --- | --- |
| A | 包骨架、配置、领域模型、协议 | Ruff、mypy、unit tests 通过 |
| B | Zotero 只读查询与附件解析 | SQLite fixture 和路径安全测试通过 |
| C | Manifest、frontmatter、模型指纹、Marker adapter | 不加载真实模型的测试通过；Marker smoke 单独可运行 |
| D | 写锁与事务恢复 | 状态矩阵、崩溃注入和所有权测试通过 |
| E | Orchestrator、CLI、doctor/verify/clean-temp | CLI JSON/JSONL 集成测试通过 |
| F | Obsidian 插件 | Vitest、构建和手工桌面验收通过 |
| G | 端到端 | fixture PDF 转换、重复 skip、metadata refresh、恢复演练通过 |

## 6. 逐任务实施计划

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
    settings = Settings()
    assert settings.zotero_db == Path("C:/Zotero/zotero.sqlite")
    assert settings.allow_external_images is False
    assert settings.log_max_bytes == 1048576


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

`logging_config.py` 使用 `platformdirs.user_log_path("literature-pipeline")` 和 `RotatingFileHandler(maxBytes=settings.log_max_bytes, backupCount=settings.log_backup_count)`；只给文件和 stderr 安装 handler，永不把 logging handler 挂到 stdout。`redaction.py` 用已知配置路径替换用户目录、Vault、Zotero DB/data、PDF、Python executable 和模型缓存根目录，诊断导出前再次脱敏。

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

Expected: 配置、日志轮换和路径脱敏测试通过；Ruff 和 mypy exit code 0。测试必须模拟第三方代码向 `sys.stdout` 输出，并证明 CLI 的第三方调用重定向后 stdout 仍只含协议数据。

- [ ] **Step 5: 提交项目骨架**

```powershell
git add environment.yml pyproject.toml .env.example .gitignore src/literature_pipeline tests/unit/test_config.py tests/unit/test_logging_config.py tests/unit/diagnostics/test_redaction.py
git commit -m "build: scaffold literature pipeline package"
```

### Task 2: 领域模型、错误码和 JSONL Writer

**Files:**
- Create: `src/literature_pipeline/domain/__init__.py`
- Create: `src/literature_pipeline/domain/errors.py`
- Create: `src/literature_pipeline/domain/models.py`
- Create: `src/literature_pipeline/domain/ports.py`
- Create: `src/literature_pipeline/protocol/__init__.py`
- Create: `src/literature_pipeline/protocol/events.py`
- Create: `src/literature_pipeline/protocol/writer.py`
- Create: `tests/unit/protocol/test_writer.py`

- [ ] **Step 1: 写协议失败测试**

```python
import json
from io import StringIO

from literature_pipeline.domain.errors import WarningCode, WarningProblem
from literature_pipeline.protocol.events import CleanTempDetails, CleanTempSummary, ItemRunSummary
from literature_pipeline.protocol.writer import JsonlWriter


def test_writer_emits_monotonic_valid_jsonl() -> None:
    output = StringIO()
    writer = JsonlWriter(output, run_id="run-1")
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
    writer = JsonlWriter(output, run_id="run-2")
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
    writer = JsonlWriter(output, run_id="run-3")
    writer.clean_temp_run_completed(
        CleanTempSummary(deleted_count=2, skipped_active_count=1, skipped_uncertain_count=1, failed_count=0),
        details=CleanTempDetails(deleted=[], skipped_active=[], skipped_uncertain=[], errors=[]),
    )
    payload = json.loads(output.getvalue())
    assert payload["result_kind"] == "clean_temp_summary"
    assert "total" not in payload["summary"]
```

- [ ] **Step 2: 运行协议测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/protocol/test_writer.py -v`

Expected: FAIL，缺少 `literature_pipeline.protocol.writer`。

- [ ] **Step 3: 实现严格事件模型和 Writer**

使用第 4 节模型，并在 `writer.py` 实现单一 stdout 写入口：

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
        if summary.succeeded + summary.succeeded_with_warnings + summary.skipped + summary.skipped_with_warnings + summary.failed != summary.total:
            raise PipelineError(ErrorProblem(code=ErrorCode.INVALID_REQUEST, message="item terminal counts differ from total", suggestion="Fix the command summary accumulator.", retryable=False))
        self._emit(RunCompleted(run_id=self._run_id, sequence=0, timestamp=datetime.now(UTC), result_kind="item_summary", summary=summary))

    def clean_temp_run_completed(self, summary: CleanTempSummary, details: CleanTempDetails) -> None:
        self._emit(RunCompleted(run_id=self._run_id, sequence=0, timestamp=datetime.now(UTC), result_kind="clean_temp_summary", summary=summary, details=details))
```

代码文件补齐示例所需的 `ErrorCode`、`ErrorProblem`、`PipelineError`、`ItemSucceeded`、`ItemSkipped` 和 `RunCompleted` imports，并为 `run_started`、`item_started`、`item_failed`、`run_failed` 增加对称 Writer 方法。测试验证多余字段被拒绝、summary 类型不能错配、每个长任务只能发出一个 run terminal。

- [ ] **Step 4: 验证协议和静态类型**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/protocol -v
conda run -n literature_database ruff check src/literature_pipeline/domain src/literature_pipeline/protocol tests/unit/protocol
conda run -n literature_database mypy src/literature_pipeline/domain src/literature_pipeline/protocol
```

Expected: tests passed；stdout 中每行可独立 `json.loads()`；静态检查 exit code 0。

- [ ] **Step 5: 提交领域契约**

```powershell
git add src/literature_pipeline/domain src/literature_pipeline/protocol tests/unit/protocol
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

`build_fixture.py` 使用 `sqlite3` 建立 `items`、`itemTypes`、`fields`、`itemData`、`itemDataValues`、`creators`、`itemCreators`、`creatorTypes`、`itemAttachments`、`collections`、`collectionItems` 表，并插入：两个相同 `dateModified` 的普通文献、一个 stored PDF、一个 linked PDF 和两级 collection。fixture builder 只在测试临时目录运行，不提交二进制数据库。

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
        ],
    )
    connection.executemany(
        "INSERT INTO itemAttachments VALUES (?, ?, ?, ?, ?)",
        [
            (3, 1, 0, "application/pdf", "storage:paper.pdf"),
            (4, 1, 2, "application/pdf", "C:/linked/paper.pdf"),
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

分页 SQL 固定：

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

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.domain.models import AttachmentCandidate
from literature_pipeline.zotero.attachments import discover_pdf_candidates, validate_selected_candidate


def attachment_row(key: str, filename: str, content_type: str | None) -> AttachmentCandidate:
    return AttachmentCandidate(
        item_key="ABCD1234",
        attachment_key=key,
        content_type=content_type,
        stored_filename=filename,
        accessible=True,
    )


def test_discovers_by_mime_then_warns_about_extension(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    pdf = storage / "PDF00001" / "paper.bin"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.7\nfixture")
    rows = [attachment_row("PDF00001", "paper.bin", "application/pdf")]
    selected = discover_pdf_candidates(rows)[0]
    result = validate_selected_candidate(storage, selected)
    assert result.path == pdf.resolve()
    assert result.warning.code == WarningCode.PDF_METADATA_MISMATCH


def test_does_not_discover_magic_only_file() -> None:
    rows = [attachment_row("PDF00001", "paper.bin", "application/octet-stream")]
    assert discover_pdf_candidates(rows) == ()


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
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from literature_pipeline.domain.errors import ErrorCode, ErrorProblem, PipelineError, WarningCode, WarningProblem


@dataclass(frozen=True)
class ValidatedPdf:
    path: Path
    warning: WarningProblem | None


def discover_pdf_candidates(rows: Iterable[AttachmentCandidate]) -> tuple[AttachmentCandidate, ...]:
    candidates = [row for row in rows if row.content_type == "application/pdf" or Path(row.stored_filename).suffix.lower() == ".pdf"]
    return tuple(sorted(candidates, key=candidate_sort_key))


def _validate_leaf(value: str, code: ErrorCode) -> None:
    windows = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if value in {"", ".", ".."} or "/" in value or "\\" in value or windows.drive or windows.is_absolute() or posix.is_absolute():
        raise PipelineError(ErrorProblem(code=code, message="Stored attachment path contains a path component.", suggestion="Repair the attachment in Zotero storage.", retryable=False))


def validate_selected_candidate(storage_root: Path, selected: AttachmentCandidate) -> ValidatedPdf:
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
    return ValidatedPdf(path=candidate, warning=warning)
```

`candidate_sort_key` 先按 Zotero 主全文标识/标题优先级，再对 `supplementary`、`supporting information`、`appendix`、`附件`、`补充材料` 降权，最后按规范化标题和 attachment key 排序。测试覆盖四行 warning 矩阵、symlink/junction/reparse-point 逃逸、相同标题 tie-breaker 和 `--attachment-key` override；override 只接受当前父文献的直接 stored PDF，linked 返回 `UNSUPPORTED_ATTACHMENT_TYPE`，其他父文献返回 `INVALID_REQUEST`。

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
- Create: `tests/unit/vault/test_frontmatter.py`
- Create: `tests/unit/vault/test_manifest.py`
- Create: `tests/unit/conversion/test_model_fingerprint.py`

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


def test_missing_or_broken_frontmatter_fails() -> None:
    with pytest.raises(PipelineError) as exc_info:
        split_article(b"Body only")
    assert exc_info.value.problem.code == ErrorCode.FRONTMATTER_PARSE_FAILED
```

- [ ] **Step 2: 写模型缓存增量哈希测试**

```python
from pathlib import Path

from literature_pipeline.conversion.model_fingerprint import ModelFingerprintCache


def test_second_resolve_reuses_cached_file_hashes(tmp_path: Path, mocker) -> None:
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    (model / "model.safetensors").write_bytes(b"weights")
    cache = ModelFingerprintCache(tmp_path / "state")
    first = cache.resolve("marker-model", (model,))
    spy = mocker.spy(cache, "_hash_file")
    second = cache.resolve("marker-model", (model,))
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
    cache.resolve("marker-model", (model,))
    config.write_text('{"revision":2}', encoding="utf-8")
    spy = mocker.spy(cache, "_hash_file")
    cache.resolve("marker-model", (model,))
    assert [call.args[0].name for call in spy.call_args_list] == ["config.json"]
```

- [ ] **Step 3: 运行测试并确认失败**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/vault tests/unit/conversion/test_model_fingerprint.py -v
```

Expected: FAIL，缺少 frontmatter、manifest 和 fingerprint 模块。

- [ ] **Step 4: 实现稳定 YAML、Manifest 校验和缓存算法**

Frontmatter 使用 `yaml.safe_load`/`safe_dump(sort_keys=False, allow_unicode=True)`，先定位两个独立的 `---\n` 分隔符，再原样拼接 body bytes。Manifest 使用 Pydantic `extra="forbid"`，原子写入只允许 staging。

YAML、UTF-8 和 Pydantic validation 原生异常在 frontmatter/manifest 公开边界转换为 `PipelineError(FRONTMATTER_PARSE_FAILED | MARKER_OUTPUT_INVALID)`；ManifestStore 不直接写文件，只负责构造、序列化、迁移和验证。

模型缓存核心算法：

```python
def resolve(self, model_id: str, roots: tuple[Path, ...], force_rehash: bool = False) -> str:
    snapshot = self._scan_metadata(model_id, roots)
    cached = None if force_rehash else self._load_valid_cache(snapshot.model_set_key)
    entries = []
    for file in snapshot.files:
        previous = cached.by_path.get(file.relative_path) if cached else None
        if previous is not None and previous.identity_tuple == file.identity_tuple:
            digest = previous.sha256
        else:
            digest = self._stable_hash(file.absolute_path)
        entries.append(file.with_sha256(digest))
    aggregate = self._aggregate(model_id, entries)
    self._atomic_write(snapshot.model_set_key, model_id, entries, aggregate)
    return f"cache-sha256:{aggregate}"
```

`_stable_hash()` 必须执行 hash 前后 stat；变化时重试一次。`_atomic_write()` 使用 `.tmp`、flush、`os.fsync()`、`os.replace()`。缓存解析、schema 或 aggregate 校验失败按 cache miss 重建。

`resolve()` 捕获文件读取、stat、JSON、fsync 和 replace 的原生异常；安全重建仍失败时只抛 `PipelineError(CONVERTER_FINGERPRINT_INVALID)`。缓存损坏不得向 CLI 泄漏 `OSError`/JSON exception，也不得使用旧 aggregate 继续 skip。

- [ ] **Step 5: 增加 Manifest 决策表测试**

参数化覆盖：source hash 变化、attachment identity 变化、converter fingerprint 变化、metadata-only 变化、article/body hash 不一致、资源缺失、全部一致 skip。断言返回枚举只允许 `FULL_CONVERSION`、`METADATA_REFRESH`、`SKIP`、`REPORT_ONLY`。

同一测试阶段完整覆盖 frontmatter/metadata fingerprint：条件字段为 `None` 时省略；authors、collection keys/paths 永远为数组；DOI trim；中文、冒号、引号、换行；稳定字段顺序、UTF-8、LF、frontmatter 后固定一个空行；collection 输入顺序不同得到相同 fingerprint；authors 顺序保留。以单一 `FRONTMATTER_SOURCE_FIELDS` 映射驱动 frontmatter 和 fingerprint，测试断言每个写入字段都在 fingerprint payload 中，新增可选字段但未加入映射时测试失败。

- [ ] **Step 6: 运行单元测试和类型检查**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/vault tests/unit/conversion/test_model_fingerprint.py -v
conda run -n literature_database ruff check src/literature_pipeline/vault src/literature_pipeline/conversion tests/unit/vault tests/unit/conversion
conda run -n literature_database mypy src/literature_pipeline/vault src/literature_pipeline/conversion
```

Expected: 所有测试通过；第二次缓存读取未调用 `_hash_file`。

- [ ] **Step 7: 提交 Manifest 与模型指纹**

```powershell
git add src/literature_pipeline/vault src/literature_pipeline/conversion/model_fingerprint.py tests/unit/vault tests/unit/conversion
git commit -m "feat: add manifests and converter fingerprints"
```

### Task 6: Marker runtime、模型指纹与 MarkerAdapter

**Files:**
- Create: `src/literature_pipeline/conversion/marker_adapter.py`
- Modify: `src/literature_pipeline/conversion/model_fingerprint.py`
- Create: `src/literature_pipeline/conversion/markdown.py`
- Create: `tests/fixtures/marker/build_minimal_pdf.py`
- Create: `tests/fixtures/marker/rendered_output.py`
- Create: `tests/unit/conversion/test_marker_adapter.py`
- Create: `tests/unit/conversion/test_markdown.py`
- Create: `tests/marker/test_real_marker.py`

- [ ] **Step 1: 写 Marker 延迟加载测试**

```python
from pathlib import Path

from literature_pipeline.conversion.marker_adapter import MarkerAdapter


def test_adapter_loads_converter_once_for_batch(mocker, tmp_path: Path) -> None:
    factory = mocker.Mock()
    factory.return_value.return_value = object()
    extractor = mocker.Mock(return_value=("# Paper", {}, {"image.png": b"png"}))
    adapter = MarkerAdapter(
        options={"output_format": "markdown"},
        converter_factory=factory,
        output_extractor=extractor,
    )
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.7\nfixture")
    adapter.convert(pdf)
    adapter.convert(pdf)
    assert factory.call_count == 1
    assert extractor.call_count == 2


def test_identity_uses_loaded_runtime_and_is_cached(adapter, runtime_inspector, fingerprint_cache) -> None:
    first = adapter.identity()
    second = adapter.identity()
    assert first == second
    runtime_inspector.describe.assert_called_once()
    fingerprint_cache.resolve.assert_called_once_with(
        first.model_id,
        runtime_inspector.describe.return_value.model_roots,
        force_rehash=False,
    )
```

在本 Task 的第一个测试步骤中创建 `build_minimal_pdf.py`，使用 ReportLab `canvas.Canvas` 生成含正文、两列表格和一张程序绘制图片的合法一页 PDF；测试运行时生成 `minimal.pdf`。Marker smoke 首次引用 fixture 前先执行 builder，禁止用只有 `%PDF-` 文本头的伪 PDF。

- [ ] **Step 2: 写 Markdown AST 和 asset 安全测试**

```python
import pytest

from literature_pipeline.conversion.markdown import normalize_and_validate


def test_code_fence_image_syntax_is_ignored(tmp_path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    result = normalize_and_validate("```md\n![x](../escape.png)\n```", assets)
    assert result.unsafe_asset_references == ()


def test_html_and_obsidian_images_become_canonical_markdown(tmp_path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "a b.png").write_bytes(b"png")
    result = normalize_and_validate(
        '<img src="assets/a%20b.png">\n![[assets/a b.png]]',
        assets,
    )
    assert result.markdown.count("![") == 2
    assert result.missing_assets == ()


@pytest.mark.parametrize("target", ["../x.png", "C:/x.png", "file:///tmp/x.png", "assets/x.png?q=1"])
def test_unsafe_local_targets_block_promotion(tmp_path, target: str) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    result = normalize_and_validate(f"![x]({target})", assets)
    assert result.unsafe_asset_references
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
        converter_factory: Callable[[], Any] | None = None,
        output_extractor: Callable[[Any], tuple[str, dict[str, object], dict[str, bytes]]] | None = None,
    ) -> None:
        self._options = options
        self._converter_factory = converter_factory
        self._output_extractor = output_extractor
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

    def convert(self, pdf_path: Path) -> MarkerResult:
        self._load_runtime()
        if self._output_extractor is None:
            raise marker_error(ErrorCode.MARKER_OUTPUT_INVALID)
        try:
            with self._third_party_output_guard():
                rendered = self._converter(str(pdf_path))
                markdown, metadata, images = self._output_extractor(rendered)
            return MarkerResult(markdown=markdown, metadata=metadata, images=self._encode_images(images))
        except PipelineError:
            raise
        except Exception as exc:
            raise marker_error(ErrorCode.MARKER_CONVERSION_FAILED, exc) from exc
```

`MarkerRuntimeInspector.describe()` 只检查 `create_model_dict()` 返回的实际已加载 artifact：从 artifact 或其 `.model` 的 config 读取 `_name_or_path` 和 `_commit_hash`。本地 `_name_or_path` 直接解析为模型根；Hugging Face repo ID 使用该已加载 repo ID/commit 在 `huggingface_hub.scan_cache_dir()` 结果中定位对应 snapshot，不发起网络请求、不猜测默认模型目录。按 artifact key 排序构造稳定 `model_id` 和 `model_roots`；任何 artifact 无法定位时抛 `MODEL_IDENTITY_UNAVAILABLE`。`_encode_images()` 将 Marker 返回的 PIL image 通过 `BytesIO` 统一编码为 PNG bytes；测试替身已经返回 bytes 时原样保留。

`model_id` 固定为 `marker-runtime:<sha256>`：digest 输入是按 artifact key 排序的 `{artifact_key, repo_id_or_local_kind, commit_hash_or_null}` 稳定 JSON，不包含绝对本机路径；实际 root 路径只传给 ModelFingerprintCache，其变化通过 model-set-key 和内容 revision 体现。

普通 `convert`/`convert-batch` 首次调用 `identity()` 时允许 Marker 按官方默认行为下载缺失模型；普通 `doctor`、所有 unit/integration 测试和未授权的 `doctor --full` 不得触发下载。`doctor --full --allow-model-download` 可主动完成下载和验证。`_third_party_output_guard()` 同时重定向 Python `sys.stdout` 和可用时的 OS fd 1 到 stderr，覆盖 Marker、PyTorch、Hugging Face 和原生扩展输出；退出时在 finally 恢复。CLI Writer 写入启动时 `os.dup(1)` 得到的独立协议 stream，不受临时 fd 重定向影响。测试在 fake converter 内同时执行 `print("noise")` 和 `os.write(1, b"native-noise\n")`，断言二者只在 stderr/log，stdout 仍逐行是协议 JSONL。

`build_converter_identity()` 对 Settings 已规范化的 options JSON 再做稳定 UTF-8 JSON 编码并计算 `config_hash`，同一 canonical options 对象参与完整 fingerprint。测试必须证明键顺序变化不改变 config hash，任一 option 内容变化会改变 config hash 和 `fingerprint_sha256`。

- [ ] **Step 5: 实现 parser 驱动的 Markdown 规范化**

使用 `MarkdownIt("commonmark")` 解析 Markdown token；HTML token 交给 `BeautifulSoup(html_fragment, "html.parser")`；Obsidian embed 通过 markdown-it 自定义 inline rule 转成 image token。对解析后的 URL 做一次 percent-decode、`\` 转 `/`、移除 fragment，再执行 real-path containment。不得对全文使用图片正则扫描。

- [ ] **Step 6: 运行无模型单元测试**

Run: `conda run -n literature_database python -m pytest tests/unit/conversion -v -m "not marker"`

Expected: 单元测试通过且不创建 Marker 模型缓存目录。

- [ ] **Step 7: 安装 Marker 并运行显式 smoke test**

`tests/marker/test_real_marker.py` 必须带 `@pytest.mark.marker`，先调用 `build_minimal_pdf.py` 生成合法 PDF，再断言 Markdown 非空、图片映射可序列化。模型不存在时由测试明确 skip，只有设置 `LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD=1` 才允许下载。

Run:

```powershell
conda run -n literature_database python -m pip install -e ".[marker]"
$env:LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD='1'
conda run -n literature_database python -m pytest tests/marker/test_real_marker.py -v -m marker
```

Expected: 1 passed；生成的 Markdown 不包含绝对 PDF、staging 或 Python 临时路径。模型指纹测试还必须覆盖文件新增/删除、缓存 JSON 损坏、模型根变化、hash 期间文件变化、并发确定性和 `force_rehash=True`。

- [ ] **Step 8: 提交 Marker 边界**

```powershell
git add src/literature_pipeline/conversion tests/fixtures/marker tests/unit/conversion tests/marker
git commit -m "feat: adapt Marker and normalize markdown"
```

### Task 7: Markdown normalizer、OutputBuilder、VaultExporter 与 MetadataSynchronizer

**Files:**
- Create: `src/literature_pipeline/conversion/output_builder.py`
- Create: `src/literature_pipeline/vault/exporter.py`
- Create: `src/literature_pipeline/vault/metadata_sync.py`
- Create: `tests/unit/conversion/test_output_builder.py`
- Create: `tests/unit/vault/test_exporter.py`
- Create: `tests/unit/vault/test_metadata_sync.py`

- [ ] **Step 1: 写确定性输出失败测试**

构造含同名图片、中文/空格图片名、Markdown image、HTML `<img>`、Obsidian embed、HTTP image 和 orphan asset 的 `MarkerResult`。两次调用 `OutputBuilder.prepare()`，断言 `PreparedOutput.article_bytes`、assets keys/bytes、manifest bytes、article/body hash 和 asset_count 完全相同。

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

- [ ] **Step 2: 固定 canonical 图片规则**

Marker 图片统一编码为 PNG。`OutputBuilder` 对原始名称做 Unicode NFC 和 `/` 规范化，按 `(normalized_name, content_sha256, original_index)` 排序，依次命名 `image-0001.png`、`image-0002.png`。同名输入按引用出现顺序映射到排序后的候选；引用次数超过同名 asset 数量时返回 `MARKER_OUTPUT_INVALID`。标准 Markdown、HTML img 和 Obsidian embed 全部重写为 `![alt](assets/image-NNNN.png)`；HTTP/HTTPS 保留并产生 `EXTERNAL_ASSET_REFERENCE`，本地绝对路径、`file://`、query、`../` 和 Vault 逃逸阻塞输出；未引用本地 asset 产生 `ORPHAN_ASSET_FOUND`。

- [ ] **Step 3: 实现 PreparedOutput 和 OutputBuilder**

```python
@dataclass(frozen=True)
class PreparedOutput:
    article_bytes: bytes
    assets: dict[str, bytes]
    manifest: Manifest


class OutputBuilder:
    def prepare(self, marker_result: MarkerResult, metadata: ItemMetadata, attachment: SelectedAttachment, identity: ConverterIdentity, source_sha256: str, converted_at: datetime) -> PreparedOutput:
        normalized = self.markdown.normalize(marker_result.markdown, marker_result.images)
        frontmatter = self.frontmatter.serialize(metadata, attachment, source_sha256, converted_at)
        article = frontmatter + b"\n" + normalized.body_bytes
        manifest = self.manifests.build(metadata, attachment, identity, source_sha256, article, normalized.assets, converted_at)
        return PreparedOutput(article_bytes=article, assets=normalized.assets, manifest=manifest)
```

OutputBuilder 只在内存中组装，不创建 staging、generated、notes 或 transaction journal。

- [ ] **Step 4: 写并实现 VaultExporter staging 测试**

`write_staging(item_dir, run_id, prepared, lock)` 先验证 lock identity 对应同一 Vault，只允许创建 `<item>/.staging-<run-id>/generated/`，以二进制方式写 `article.md` 和 PNG assets，以稳定 JSON 写 manifest；每个目标 real path 必须位于 staging。`validate_staging()` 重新读取 YAML、article/body hash、asset_count、引用存在性和 containment。缺失/不安全资源返回 `PipelineError`，不执行 promotion。

- [ ] **Step 5: 写并实现 MetadataSynchronizer body-preservation 测试**

```python
def test_metadata_prepare_preserves_body_and_converted_at(synchronizer, generated, changed_metadata) -> None:
    before = split_article((generated / "article.md").read_bytes())
    prepared = synchronizer.prepare(generated, changed_metadata, "source-hash", refreshed_at=REFRESHED)
    after = split_article(prepared.article_bytes)
    assert after.body == before.body
    assert prepared.manifest.converted_at == ORIGINAL_CONVERTED
    assert prepared.manifest.metadata_refreshed_at == REFRESHED
```

MetadataSynchronizer 读取现有 article/assets/manifest，严格解析 frontmatter，只替换元数据，保持 body bytes、assets 和 `converted_at`，更新 article hash、metadata fingerprint 和 `metadata_refreshed_at`，返回 `PreparedOutput`。实际写入仍经 VaultExporter + TransactionManager 完整事务。

- [ ] **Step 6: 运行输出链测试并提交**

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/conversion/test_output_builder.py tests/unit/vault/test_exporter.py tests/unit/vault/test_metadata_sync.py -v
```

Expected: canonical 命名、引用重写、warning、确定性、staging containment 和 body-preservation 全部通过。

```powershell
git add src/literature_pipeline/conversion/output_builder.py src/literature_pipeline/vault/exporter.py src/literature_pipeline/vault/metadata_sync.py tests/unit/conversion/test_output_builder.py tests/unit/vault/test_exporter.py tests/unit/vault/test_metadata_sync.py
git commit -m "feat: prepare and export deterministic outputs"
```

### Task 8: ProcessIdentity 与 SimpleWriteLock

**Files:**
- Create: `src/literature_pipeline/locking/__init__.py`
- Create: `src/literature_pipeline/locking/process_identity.py`
- Create: `src/literature_pipeline/locking/write_lock.py`
- Create: `tests/unit/locking/test_write_lock.py`

- [ ] **Step 1: 写互斥和所有权失败测试**

```python
from dataclasses import replace
from pathlib import Path

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError, WarningCode
from literature_pipeline.locking.write_lock import SimpleWriteLock


def test_second_writer_cannot_acquire_same_vault(tmp_path: Path) -> None:
    state = tmp_path / "state"
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = SimpleWriteLock(state)
    identity = lock.acquire(vault, "run-1", "convert")
    with pytest.raises(PipelineError) as exc_info:
        lock.acquire(vault, "run-2", "convert")
    assert exc_info.value.problem.code == ErrorCode.WRITE_TASK_ALREADY_RUNNING
    assert lock.release(identity).released is True


def test_non_owner_cannot_release_lock(tmp_path: Path) -> None:
    state = tmp_path / "state"
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = SimpleWriteLock(state)
    identity = lock.acquire(vault, "run-1", "convert")
    result = lock.release(replace(identity, run_id="run-2"))
    assert result.error.code == ErrorCode.LOCK_OWNERSHIP_MISMATCH
    assert identity.lock_path.exists()


def test_missing_lock_is_warning(tmp_path: Path) -> None:
    state = tmp_path / "state"
    vault = tmp_path / "vault"
    vault.mkdir()
    lock = SimpleWriteLock(state)
    identity = lock.acquire(vault, "run-1", "convert")
    identity.lock_path.unlink()
    result = lock.release(identity)
    assert result.warning.code == WarningCode.LOCK_ALREADY_MISSING
```

- [ ] **Step 2: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/locking/test_write_lock.py -v`

Expected: FAIL，locking 模块不存在。

- [ ] **Step 3: 实现进程身份与原子锁**

`process_identity.py` 使用 `psutil.Process(pid).create_time()`，UTC 序列化时保留微秒。`write_lock.py` 的 acquire 核心：

```python
flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
try:
    descriptor = os.open(lock_path, flags, 0o600)
except FileExistsError as exc:
    raise PipelineError(ErrorProblem(
        code=ErrorCode.WRITE_TASK_ALREADY_RUNNING,
        message="Another write task already owns this Vault lock.",
        suggestion="Wait for the active task or inspect the lock with doctor.",
        retryable=True,
    )) from exc
with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
    json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
    stream.flush()
    os.fsync(stream.fileno())
```

release 必须按顺序执行 read -> JSON validate -> `run_id/pid/process_started_at` compare -> 可用时 file identity compare -> unlink。禁止直接 unlink。

锁生命周期固定为：CLI 长任务启动后按规范化 Vault real path 获取一次全局锁；在该锁下执行全部 recovery，并在同一 Python 进程中顺序处理 batch 全部 items；所有 item terminal 发出后调用一次 `release(expected_identity)`；释放成功后才能发 `run_completed`。释放返回 `LOCK_OWNERSHIP_MISMATCH` 或 `LOCK_METADATA_INVALID` 时保留已提交 generated 和已发 item terminal，最终只发 `run_failed`，不得再发 `run_completed`。

- [ ] **Step 4: 增加 stale-lock 双读竞态测试**

测试使用 hook 在第一次和第二次读取之间替换锁文件，断言 `LOCK_CHANGED_DURING_CLEANUP` 且新锁仍存在；PID 存活且启动时间匹配返回 `WRITE_TASK_ALREADY_RUNNING`；无法读取启动时间只报告，不删除。另测不同 Vault 可并行获得不同锁、Vault symlink/别名映射同一锁、PID 不存在可清理、PID reuse、损坏 JSON、release identity mismatch 和 missing warning。

- [ ] **Step 5: 运行锁测试**

Run: `conda run -n literature_database python -m pytest tests/unit/locking -v`

Expected: 所有互斥、owner、PID reuse 和双读竞态测试通过。

- [ ] **Step 6: 提交写锁**

```powershell
git add src/literature_pipeline/locking tests/unit/locking
git commit -m "feat: enforce single local Vault writer"
```

### Task 9: TransactionManager 状态机与崩溃恢复

**Files:**
- Create: `src/literature_pipeline/vault/paths.py`
- Create: `src/literature_pipeline/vault/transaction.py`
- Create: `tests/unit/vault/test_paths.py`
- Create: `tests/integration/vault/test_transaction.py`

- [ ] **Step 1: 写 journal 原子性测试**

```python
import json
from pathlib import Path

import pytest

from literature_pipeline.domain.errors import ErrorCode, PipelineError
from literature_pipeline.vault.transaction import Journal, JournalState, TransactionManager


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
```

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
    assert case.manager.recover(case.item_dir, case.lock_identity).action == expected
```

- [ ] **Step 3: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/vault/test_paths.py tests/integration/vault/test_transaction.py -v`

Expected: FAIL，transaction 模块不存在。

- [ ] **Step 4: 实现 Journal v2 和原子写入**

`JournalState` 必须完整包含设计文档 11 个状态。私有 `_write_journal()` 写 `.transaction.json.tmp`、flush、fsync、`os.replace()`；公开 `recover/promote` 先验证 lock 后才调用它。每个文件操作前写 pending，操作成功后写 applied。路径只能是 item 目录下 `.staging-<run-id>`、`.backup-<run-id>` 和固定 journal 文件。

```python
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
```

- [ ] **Step 5: 实现恢复决策映射**

每个状态独立 handler，输入为 journal、generated/staging/backup 的存在性和验证结果；未列出的组合统一抛 `PipelineError(TRANSACTION_STATE_MISMATCH)`，多个 staging/backup 不猜测。`completed + invalid generated` 原子保留为 `.transaction.completed-invalid-<run-id>.json`，新 journal 的 `recovery_evidence` 引用该文件，只有新 generated 验证成功后清理。

- [ ] **Step 6: 完成崩溃注入矩阵**

参数化 fixture builder 生成以下笛卡尔维度，但只保留设计定义的合法组合和必须拒绝的非法组合：`operation={full_conversion,metadata_refresh}`、`had_previous_generated={true,false}`、11 个 journal state、generated/staging/backup 的 `{absent,valid,invalid}`，以及 staging/backup 的 `{one,multiple}`。在每个 pending state 的“journal 写前、journal 写后/文件操作前、文件操作后/applied 写前”注入异常。

显式用例必须包含：completed+invalid+source unavailable、completed+invalid+unique backup、completed+invalid+source accessible/no transaction dirs、promotion_pending 首次转换、promotion_pending 已有旧结果、rollback_completed、rollback_failed、journal run_id 与目录名不一致、多个 staging、多个 backup、截断 tmp、损坏正式 journal、recovery_evidence 删除时机。全部用例断言旧 generated 优先、`rollback_failed` 全现场保留、`notes.md`/`derived/` hash 不变。

Run: `conda run -n literature_database python -m pytest tests/integration/vault/test_transaction.py -v`

Expected: 状态和崩溃矩阵全部通过。

- [ ] **Step 7: 提交事务管理器**

```powershell
git add src/literature_pipeline/vault/paths.py src/literature_pipeline/vault/transaction.py tests/unit/vault/test_paths.py tests/integration/vault/test_transaction.py
git commit -m "feat: add crash-safe output transactions"
```

### Task 10: VaultExporter、MetadataSynchronizer 与 notes 历史规则

**Files:**
- Create: `src/literature_pipeline/vault/notes.py`
- Create: `tests/unit/vault/test_notes.py`
- Create: `tests/integration/vault/test_metadata_transaction.py`

- [ ] **Step 1: 写 notes 所有权测试**

```python
from literature_pipeline.vault.notes import initialize_notes_after_commit


def test_notes_are_created_once_and_never_overwritten(tmp_path, lock_identity) -> None:
    item = tmp_path / "_items" / "ABCD1234"
    assert initialize_notes_after_commit(item, "ABCD1234", lock_identity, full_conversion_committed=True, had_historical_success_manifest=False) is None
    notes = item / "notes.md"
    notes.write_text("用户内容", encoding="utf-8")
    assert initialize_notes_after_commit(item, "ABCD1234", lock_identity, full_conversion_committed=True, had_historical_success_manifest=True) is None
    assert notes.read_text(encoding="utf-8") == "用户内容"


def test_deleted_notes_are_not_recreated_by_automatic_flow(tmp_path, lock_identity) -> None:
    item = tmp_path / "_items" / "ABCD1234"
    item.mkdir(parents=True)
    initialize_notes_after_commit(item, "ABCD1234", lock_identity, full_conversion_committed=True, had_historical_success_manifest=True)
    assert not (item / "notes.md").exists()
```

- [ ] **Step 2: 固定 notes 历史状态规则**

`had_historical_success_manifest` 在新事务前计算：当前有效 success manifest、唯一有效 backup 或当前 recovery evidence 任一存在即为 true。自动 notes 初始化只在 `full_conversion_committed and not had_historical_success_manifest and not notes_path.exists()` 时执行。创建使用排他模式；失败返回 `NOTES_INITIALIZATION_FAILED` warning，不改变已提交 generated。metadata refresh、force 重转和 verify 不调用自动初始化；`init-notes` 是唯一显式重建入口。

- [ ] **Step 3: 补齐八种 notes 测试**

覆盖首次成功创建、创建失败但转换成功、用户编辑后 force 不覆盖、用户删除后普通转换/metadata refresh/force 均不重建、`init-notes` 显式创建、已有 notes 时 `init-notes` 不覆盖。

- [ ] **Step 4: 验证 metadata-only 完整事务**

集成测试通过 MetadataSynchronizer 生成 PreparedOutput，VaultExporter 写 staging，TransactionManager promotion；断言 body bytes 和 assets 不变、`converted_at` 不变、`metadata_refreshed_at` 更新、旧 generated 在失败时恢复、notes/derived hash 不变。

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

- [ ] **Step 1: 写增量决策和 Marker 失败测试**

使用 fake repository、resolver、converter、OutputBuilder、VaultExporter、transaction 和 manifest store：首次转换断言调用 converter；相同 source/converter/output 断言 skip；仅 metadata 变化断言不调用 Marker；Marker 抛 `PipelineError` 时旧 generated hash 不变。

```python
def test_matching_fingerprints_skip_without_marker(orchestrator, converter, lock_identity) -> None:
    outcome = orchestrator.convert_one(request_for("ABCD1234"), lock_identity)
    assert outcome.kind == "skipped"
    assert outcome.reason == "fingerprints_match"
    converter.convert.assert_not_called()
```

- [ ] **Step 2: 实现纯协调流程**

`convert_one()` 固定执行：验证 lock identity 属于目标 Vault -> transaction recovery -> Zotero 元数据 -> attachment resolve -> 每次重新 SHA-256 源 PDF -> converter identity -> manifest/output validation -> decision。full 分支只调用 converter、OutputBuilder、VaultExporter、TransactionManager 和 notes service；metadata 分支只调用 MetadataSynchronizer、VaultExporter、TransactionManager。Orchestrator 不拼 YAML、不重命名图片、不执行底层 rename/unlink、不发现 Marker 模型目录。

```python
def convert_one(self, request: ConvertRequest, lock: LockIdentity) -> ItemOutcome:
    self.locks.assert_owned(lock, request.vault)
    item_dir = self.paths.item_dir(request.vault, request.item_key)
    recovery = self.transactions.recover(item_dir, lock)
    metadata = self.repository.get_item(request.item_key)
    attachment = self.attachments.resolve(request.item_key, request.attachment_key)
    source_sha256 = sha256_file(attachment.source_path)
    identity = self.converter.identity()
    decision = self.manifests.decide(item_dir, metadata, attachment, source_sha256, identity, request.force, recovery)
    if decision.kind == DecisionKind.SKIP:
        return ItemOutcome(kind="skipped", item_key=request.item_key, reason="fingerprints_match", warnings=decision.warnings)
    if decision.kind == DecisionKind.METADATA_REFRESH:
        return self._refresh(request, lock, item_dir, metadata, source_sha256)
    return self._full_conversion(request, lock, item_dir, metadata, attachment, source_sha256, identity)
```

- [ ] **Step 3: 完成核心集成场景**

自动测试完整转换、重复 skip 前重新 hash、相同 size/mtime 不同内容重转、metadata-only、八类 converter 字段变化、article/manifest/frontmatter/hash/asset/symlink 损坏、release 前 item terminal 保留。输出损坏不得 skip。

配置集成用例从环境构造真实 Settings/container：自定义 `output_root` 改变 item 输出位置；Marker options 改变 converter fingerprint；`allow_external_images=false` 使 HTTP image 阻塞而 true 产生 warning；Zotero DB/data 指向 fixture；日志轮换值传入 logging setup。由此证明插件暴露的每个 Phase 1 设置都会作用于 Python 运行时。

- [ ] **Step 4: 运行并提交 Task 11**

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
- Create: `src/literature_pipeline/conversion/temp_workdir.py`
- Create: `tests/unit/diagnostics/test_doctor.py`
- Create: `tests/integration/diagnostics/test_verifier.py`
- Create: `tests/integration/diagnostics/test_cleaner.py`
- Create: `tests/unit/conversion/test_temp_workdir.py`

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
    assert result.error.code == "MARKER_MODEL_DOWNLOAD_REQUIRED"
    marker.download.assert_not_called()


def test_rehash_requires_full(doctor) -> None:
    result = doctor.run(full=False, allow_model_download=False, rehash_models=True)
    assert result.error.code == "INVALID_REQUEST"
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

每个长任务的 Marker 临时目录固定为 `<system-temp>/literature-pipeline/<run-id>/`，创建时原子写 `.owner.json`：`schema_version=1`、run_id、pid、process_started_at、created_at、`kind="marker_workdir"`。Cleaner 只有在目录 real path 位于受控 temp root、目录名与 metadata run_id 匹配、进程 identity 已失效、超过安全最小年龄且删除前二次读取 metadata 未变化时才能删除；未知 owner 计入 `skipped_uncertain_count`。

转换命令调用 `TempWorkdir.create(run_id, lock_identity)`，验证 lock 属于当前命令 Vault 后创建目录；MarkerAdapter 只接收已创建的 workdir，不自行选择系统路径。`doctor --full` 可使用标记为 `diagnostic_workdir` 的系统临时目录，但不得写 Vault 文献。

clean-temp 测试必须解析最终 `RunCompleted(result_kind="clean_temp_summary")`，验证 `CleanTempSummary` 和 details；不得使用五类 item summary。

- [ ] **Step 4: 运行测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/diagnostics tests/integration/diagnostics -v`

Expected: FAIL，diagnostics 模块不存在。

- [ ] **Step 5: 实现三个服务**

- Doctor 基础模式只检查 import spec、路径、SQLite、Vault、磁盘、锁和 journal；full 模式才加载模型。
- Verifier 默认只读；repair 先获取写锁，只执行确定性 recovery、manifest migration、metadata refresh 或 full conversion。
- Cleaner 先获取写锁；删除前再次验证 owner、journal 和 generated；永不删除 generated、derived、notes、rollback_failed 或归属不明目录。
- Diagnostics export 使用 `redaction.py` 替换用户目录、Vault/Zotero/PDF/Python/model cache 绝对路径；日志只位于系统应用日志目录并按 Task 1 设置轮换。

`verify --repair` 决策必须直接编码为枚举分支，不允许“重新计算后写回当前 article/body hash”的代码路径。

- [ ] **Step 6: 运行诊断测试**

Run: `conda run -n literature_database python -m pytest tests/unit/diagnostics tests/integration/diagnostics -v`

Expected: 所有诊断、repair、临时目录 owner、独立 clean-temp summary、日志脱敏和清理安全测试通过。

- [ ] **Step 7: 提交诊断服务**

```powershell
git add src/literature_pipeline/diagnostics src/literature_pipeline/conversion/temp_workdir.py tests/unit/diagnostics tests/unit/conversion/test_temp_workdir.py tests/integration/diagnostics
git commit -m "feat: add safe diagnostics and repair"
```

### Task 13: Typer CLI 命令装配

**Files:**
- Create: `src/literature_pipeline/cli/__init__.py`
- Create: `src/literature_pipeline/cli/app.py`
- Create: `src/literature_pipeline/cli/dependencies.py`
- Create: `src/literature_pipeline/cli/query_commands.py`
- Create: `src/literature_pipeline/cli/task_commands.py`
- Create: `tests/unit/cli/test_query_commands.py`
- Create: `tests/integration/cli/test_task_commands.py`

- [ ] **Step 1: 写查询命令 JSON 测试**

```python
import json

from typer.testing import CliRunner

from literature_pipeline.cli.app import app


runner = CliRunner()


def test_list_items_outputs_one_json_document(monkeypatch, repository_page) -> None:
    monkeypatch.setattr(
        "literature_pipeline.cli.dependencies.build_repository",
        lambda: repository_page.repository,
    )
    result = runner.invoke(app, ["list-items", "--limit", "1"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["protocol_version"] == 1
    assert len(payload["items"]) == 1
    assert result.stdout.count("\n") == 1


def test_invalid_cursor_returns_stable_json_error() -> None:
    result = runner.invoke(app, ["list-items", "--cursor", "not-base64"])
    assert result.exit_code != 0
    assert json.loads(result.stdout)["error"]["code"] == "INVALID_CURSOR"
```

- [ ] **Step 2: 写长任务 JSONL 测试**

```python
def test_convert_emits_single_item_terminal_and_run_terminal(monkeypatch, fake_container, tmp_path) -> None:
    monkeypatch.setattr("literature_pipeline.cli.dependencies.build_container", lambda: fake_container)
    result = runner.invoke(
        app,
        ["convert", "--item-key", "ABCD1234", "--vault", str(tmp_path)],
    )
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
    item_terminals = [row for row in rows if row["event"] in {"item_succeeded", "item_skipped", "item_failed"}]
    assert len(item_terminals) == 1
    assert rows[-1]["event"] == "run_completed"
```

- [ ] **Step 3: 运行 CLI 测试并确认失败**

Run: `conda run -n literature_database python -m pytest tests/unit/cli tests/integration/cli -v`

Expected: FAIL，CLI app 尚不存在。

- [ ] **Step 4: 实现显式 app 和命令模块**

`app.py`：

```python
import typer

from literature_pipeline.cli.query_commands import register_query_commands
from literature_pipeline.cli.task_commands import register_task_commands


app = typer.Typer(no_args_is_help=True, add_completion=False)
register_query_commands(app)
register_task_commands(app)


def main() -> None:
    protocol_stdout = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", newline="\n", closefd=True)
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        app(standalone_mode=False)
    except PipelineError as exc:
        emit_structured_failure(protocol_stdout, command, exc.problem)
        raise SystemExit(2) from exc
    except click.ClickException as exc:
        problem = ErrorProblem(code=ErrorCode.INVALID_REQUEST, message=exc.format_message(), suggestion="Check the command arguments.", retryable=False)
        emit_structured_failure(protocol_stdout, command, problem)
        raise SystemExit(2) from exc
    except Exception as exc:
        log_unexpected_exception(exc)
        problem = ErrorProblem(code=ErrorCode.INVALID_REQUEST, message="Unexpected command failure.", suggestion="Inspect the local diagnostic log.", retryable=False)
        emit_structured_failure(protocol_stdout, command, problem)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
```

代码补齐 `os`、`sys`、`click` 和错误模型 imports。`emit_structured_failure` 按命令分类：查询命令输出单个 JSON；写入/长任务输出唯一 `run_failed` JSONL。Typer/Click usage 和 traceback 不得进入 stdout。`dependencies.py` 是唯一 composition root，负责从 Settings 构造 repository、resolver、fingerprint cache、Marker adapter、manifest store、transaction manager、lock 和 services。测试通过 monkeypatch 替换构造函数，不给全局单例打补丁。

composition root 捕获 `pydantic.ValidationError` 并转换为 `PipelineError(INVALID_REQUEST)`，message 只包含字段级摘要，不回显密钥或完整本机路径。由此 CLI 正常错误路径只处理 PipelineError；unexpected fallback 仅用于编程缺陷和未预见第三方异常。

- [ ] **Step 5: 注册全部命令和参数**

必须实现：

```text
list-items [--query] [--collection-key] [--has-pdf] [--limit] [--cursor]
inspect-item --item-key
doctor --vault [--full] [--allow-model-download] [--rehash-models] [--clear-stale-lock]
convert --item-key --vault [--attachment-key] [--force]
convert-batch --request-file --vault [--force]
refresh-metadata --request-file --vault
init-notes --item-key --vault
verify [--item-key|--all] --vault [--repair]
clean-temp --vault
```

查询命令捕获 `PipelineError` 后输出单个错误 JSON；长任务在命令级失败输出 `run_failed`。stdout 禁止日志，stderr 通过 logging handler 输出脱敏日志。

参数错误集成测试覆盖：缺少 `--vault`、`verify --all` 与 `--item-key` 同时出现、rehash 未配 full、batch JSON 语法/schema 错误、attachment key、cursor、limit 越界和未知参数。每次都断言 stdout 的完整内容可按查询 JSON或逐行 JSONL 解析，不含 usage/traceback。

- [ ] **Step 6: 验证批量计数和锁释放**

集成测试覆盖：每个写命令以及 `verify --repair` 开始时只获取一次 Vault lock，在同一 container/MarkerAdapter 中顺序处理整个 batch，单项失败后继续；全部 item terminal 后 release；release 成功才发 `run_completed`。只读 `verify` 不获取写锁。五类 summary 互斥、非失败终态始终 warnings。release ownership/metadata 失败保留 item terminals，最终只发 `run_failed`；不得同时发两个 run terminal。

Run:

```powershell
conda run -n literature_database python -m pytest tests/unit/cli tests/integration/cli -v
conda run -n literature_database literature-pipeline --help
```

Expected: 测试通过；help 列出九个命令；测试中的每个 stdout 行均可 JSON parse。

- [ ] **Step 7: 提交 CLI**

```powershell
git add src/literature_pipeline/cli tests/unit/cli tests/integration/cli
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
- Create: `obsidian-plugin/tests/protocol.test.ts`
- Create: `obsidian-plugin/tests/cli-client.test.ts`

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
```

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
    const promise = client.run("C:/Conda Envs/literature_database/python.exe", ["-m", "literature_pipeline", "convert"], testSettings);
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
    const promise = client.run("python.exe", ["convert"], testSettings);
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

- [ ] **Step 5: 实现 Zod 联合和流式客户端**

`protocol.ts` 对七种 event 建立严格 schema；`run_completed` 再按 `result_kind` 验证 item summary 或 clean-temp summary，禁止多余字段。`cli-client.ts` 使用 `child_process.spawn(executable, args, {shell: false, windowsHide: true, env})`；stdout 按换行缓冲，逐行 parse + Zod validate；stderr 只进入日志回调。进程关闭时若存在半行、sequence 不连续或没有 run terminal，返回结构化客户端错误并结束 UI running 状态。

```typescript
export class CliClient {
  constructor(private readonly spawnProcess = spawn) {}

  run(executable: string, args: readonly string[], settings: PluginSettings, onEvent?: (event: TaskEvent) => void): Promise<RunResult> {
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
  };
}
```

CliClient 状态机测试覆盖：正常 completed、正常 run_failed、terminal missing、双 terminal、run_failed 后又 completed、损坏 JSON、stdout 普通文本、stderr 隔离、非零退出且已有/没有 terminal。`dispose()` 终止所有活动 child；插件 `onunload()` 必须调用它并使 UI `running=false`。

- [ ] **Step 6: 运行插件测试和构建**

Run:

```powershell
npm test
npm run typecheck
npm run build
```

Expected: Vitest 通过；TypeScript 0 errors；生成 `obsidian-plugin/main.js`。

- [ ] **Step 7: 提交插件协议层**

```powershell
Set-Location ..
git add obsidian-plugin/manifest.json obsidian-plugin/package.json obsidian-plugin/package-lock.json obsidian-plugin/tsconfig.json obsidian-plugin/esbuild.config.mjs obsidian-plugin/src/protocol.ts obsidian-plugin/src/cli-client.ts obsidian-plugin/tests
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

设置字段：Zotero DB、Zotero data directory、Python executable、CLI executable、可选 Conda executable、环境名、Vault output root、Marker options JSON、external-image policy、日志级别/轮换大小/保留数量。启动优先级固定：直接 CLI -> 指定 Python `-m literature_pipeline.cli.app` -> `conda run -n literature_database`。所有路径作为独立 args，不拼接 shell 字符串。设置保存/恢复、稳定 options JSON 和中文/空格 executable 路径均有 Vitest。

- [ ] **Step 5: 实现 ItemPickerModal**

Modal 打开时调用 `list-items --limit 50`；支持搜索、collection filter、has-pdf filter、下一页 cursor；选择 item 后调用 `inspect-item`，多 PDF 显示附件列表和默认选择原因。提交单项或批量 request 时只传 item/attachment key。

- [ ] **Step 6: 实现 ProgressView 和主插件**

`main.ts` 注册：

```typescript
this.addCommand({ id: "open-literature-picker", name: "选择 Zotero 文献", callback: () => this.openPicker() });
this.addCommand({ id: "run-literature-doctor", name: "检查文献流水线环境", callback: () => this.runDoctor() });
this.addRibbonIcon("library", "文献转换", () => this.openPicker());
```

进度 UI 显示总数、当前 item、五类终态计数和可展开 warnings；clean-temp 按独立 summary 显示清理计数；不在 UI 中重复实现增量决策。`run_failed`、terminal missing、双 terminal、异常退出和 JSON 解析错误都必须清除 running 状态。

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

同一 Task 在 Files 中增加 `tests/support/fakes.py`，其中 fake converter 返回固定 Markdown/PNG bytes，并在 `convert()` 被调用时写测试状态文件；E2E 断言没有 `marker` module import 和模型缓存目录。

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

`docs/development.md` 包含：环境更新命令、安装命令、CLI 示例、插件构建/加载、测试分层、模型下载授权、日志位置、fixture 更新流程和故障诊断入口。不得记录个人 Zotero/Vault 绝对路径。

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

- [ ] **Step 7: 运行真实 Marker 发布门**

Run:

```powershell
$env:LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD='1'
if (-not $env:LITERATURE_PIPELINE_TEST_VAULT) { throw 'Set LITERATURE_PIPELINE_TEST_VAULT to an existing test Vault path.' }
conda run -n literature_database python -m pytest tests/marker tests/e2e -m marker -v
conda run -n literature_database literature-pipeline doctor --vault $env:LITERATURE_PIPELINE_TEST_VAULT --full --rehash-models
```

Expected: fixture 转换通过；doctor 返回成功 JSON；第二次普通 CLI 启动复用模型指纹缓存，不重新读取全部权重。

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
| E2E | 可选真实 Marker | Phase 1 发布前 | `python -m pytest tests/e2e -v` |

禁止让普通 unit/integration 测试隐式下载模型。所有真实模型测试必须有 `marker` 标记和显式环境变量授权。

## 8. Fixture 设计

- Zotero fixture：由 Python builder 动态生成，包含普通 item、相同修改时间、stored/linked attachment、多 PDF、collection 层级和特殊字符元数据。
- PDF fixture：Task 6 的 ReportLab builder 在测试临时目录生成项目自有合法 PDF，包含文本、表格和图片；不提交伪造 PDF 二进制。
- Marker fixture：保存经过人工检查的抽象 `MarkerResult`，不提交第三方模型或大文件。
- Vault fixture：按每个事务状态动态生成，测试后断言 `notes.md` 与 `derived/` 内容 hash。
- Lock fixture：使用当前测试进程和伪造 process-start time，避免依赖 sleep 或真实陈旧时间。

## 9. 评审修订完成检查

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
- 所有非失败 item 终态含 warnings，五类 summary 计数互斥且总和正确。
- Zotero SQLite 在集成和真实检查中保持只读。
- source PDF 在 skip 前始终重新 SHA-256。
- converter fingerprint 覆盖 Marker package、模型内容、配置和全部规范化版本；正常启动复用持久化模型缓存。
- metadata refresh 前后 Markdown body bytes 完全一致。
- generated 的所有写入经过 staging/journal/promotion；失败时不覆盖旧输出。
- lock acquire/release/stale cleanup 都通过 owner 和 process identity 测试。
- `verify --repair` 不通过改写 manifest hash 采纳未知正文。
- `clean-temp` 不删除 generated、derived、notes、活动事务或不确定现场。
- Obsidian 插件 `isDesktopOnly=true`，无 shell 启动 CLI，异常退出后 UI 停止 running。
- 插件所有 Phase 1 设置通过受控环境变量传入 Python，Marker options 规范化后参与 config hash 和完整 fingerprint。
- Marker identity 来自实际加载 runtime，MarkerResult 经 OutputBuilder/VaultExporter/TransactionManager 到 generated 的调用链完整。
- item task 与 clean-temp 使用各自严格 summary；Typer 参数错误和 unexpected exception 不污染 stdout。
- Python 自动测试、静态检查、插件测试与构建全部通过，真实 Marker smoke 有发布记录。

## 11. 推荐实施顺序

严格按 Task 1 -> 15 执行。Task 1-5 完成基础与数据契约；Task 6 验证 Marker runtime；Task 7-11 完成输出、锁、事务和协调；Task 12-13 完成诊断与 CLI；Task 14 实现插件；Task 15 统一验收。不得为了先看到 UI 而在插件中复制 Python 的业务决策。
