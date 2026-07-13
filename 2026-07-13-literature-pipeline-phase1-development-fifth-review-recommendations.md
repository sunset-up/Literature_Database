# Phase 1 开发文档第五轮修改指令

**目标文档：** `2026-07-10-literature-pipeline-phase1-development(4).md`  
**用途：** 供 Agent 快速修订当前 Phase 1 Implementation Plan  
**当前状态建议：** 有条件批准  
**进入实现前必须完成：** 本文全部 P0 修改 + Task 0 协议冻结与重新批准

---

# 1. 修改原则

Agent 修改文档时必须遵守：

1. 不改变 Phase 1 功能范围。
2. 不新增 Group Library、linked attachment 转换、catalog、多设备并发或 AI 功能。
3. 只修正文档内部接口冲突、测试不可执行点和状态所有权问题。
4. 每项修改必须同步更新：
   - 核心接口章节
   - 对应 Task
   - 示例代码
   - 测试要求
   - 验收标准
5. 修改完成后执行全文搜索，清除旧接口、旧调用方式和冲突测试。
6. Task 0 未批准前，不得把状态改为“已批准进入 Phase 1 实现”。

---

# 2. P0 修改项

## P0-1：统一 Markdown 危险本地引用的失败语义

### 当前冲突

当前文档同时存在两种行为：

```text
返回 result.unsafe_asset_references
```

以及：

```text
直接抛 PipelineError(MARKER_OUTPUT_INVALID)
```

对以下引用必须只有一种语义：

```text
../x.png
C:/x.png
C:\x.png
file:///tmp/x.png
assets/x.png?q=1
```

### 固定规则

在转换阶段，危险本地引用必须立即失败：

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

### 修改 MarkerMarkdownNormalizer

接口保持：

```python
class MarkerMarkdownNormalizer:
    def normalize(
        self,
        markdown: str,
        assets: tuple[MarkerAsset, ...],
    ) -> NormalizedMarkdown:
        ...
```

但 `NormalizedMarkdown` 不再用：

```text
unsafe_asset_references
```

表达“可继续转换”的结果。

### `unsafe_asset_references` 仅允许出现的位置

只允许出现在：

```text
GeneratedOutputValidator
verify/report-only 结果
```

用于只读诊断已有文件，不用于转换阶段放行。

### 替换测试

删除或改写所有：

```python
assert result.unsafe_asset_references
```

统一为：

```python
@pytest.mark.parametrize(
    "target",
    [
        "../x.png",
        "C:/x.png",
        "C:\\x.png",
        "file:///tmp/x.png",
        "assets/x.png?q=1",
    ],
)
def test_unsafe_local_targets_are_rejected(target: str) -> None:
    normalizer = MarkerMarkdownNormalizer(
        external_image_policy=ExternalImagePolicy.ALLOW_WITH_WARNING,
    )

    with pytest.raises(PipelineError) as exc_info:
        normalizer.normalize(f"![x]({target})", ())

    assert exc_info.value.problem.code == ErrorCode.MARKER_OUTPUT_INVALID
```

### 验收标准

- 转换阶段所有危险本地引用均立即失败。
- 文档中不存在“危险引用仍返回正常 NormalizedMarkdown”的描述。
- `unsafe_asset_references` 只属于 verify/validator 报告。

---

## P0-2：让 RecoverySourceContext 真正支持 `accessible=False`

### 当前问题

当前 orchestrator 只有成功路径：

```python
RecoverySourceContext(
    accessible=True,
    source=source,
)
```

附件解析或 source snapshot 失败时，会在 `apply_recovery()` 前直接抛错。

因此恢复矩阵无法处理：

```text
completed-invalid + source unavailable
```

### 新增辅助方法

在 `ConversionOrchestrator` 中增加：

```python
def _resolve_recovery_source(
    self,
    request: ConvertRequest | RefreshRequest,
) -> tuple[
    ResolvedAttachment | None,
    RecoverySourceContext,
]:
    try:
        resolved = self._attachments.resolve(
            request.item_key,
            request.attachment_key,
        )
        source = snapshot_source_pdf(
            resolved.attachment.source_path,
        )
        return (
            resolved,
            RecoverySourceContext(
                accessible=True,
                source=source,
            ),
        )
    except PipelineError as exc:
        if exc.problem.code in {
            ErrorCode.MISSING_PDF_ATTACHMENT,
            ErrorCode.PDF_ATTACHMENT_NOT_ACCESSIBLE,
            ErrorCode.PDF_SIGNATURE_INVALID,
        }:
            return (
                None,
                RecoverySourceContext(
                    accessible=False,
                    source=None,
                ),
            )
        raise
```

### 固定调用顺序

```text
inspect_recovery
-> 如果 requires_source_check
   -> _resolve_recovery_source
   -> apply_recovery(context)
-> recovery 完成
-> 若后续新转换仍需要 source 且 resolved is None
   -> 再抛出实际 source 错误
```

不得在 recovery 前直接终止。

### 给 RecoverySourceContext 增加 validator

```python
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
```

### 必须测试

- source accessible
- source missing
- source unreadable
- PDF signature invalid
- unrelated错误不转换为 inaccessible
- completed-invalid + inaccessible 返回人工恢复
- recovery 完成后，新的转换仍正确返回原始 source 错误

### 验收标准

`RecoverySourceContext(accessible=False, source=None)` 在真实流程中可到达，而不是只存在于模型中。

---

## P0-3：统一 CLI 错误输出与任务状态所有权

### 当前问题

当前存在两个错误输出所有者：

```text
命令函数
main()
```

可能导致：

- 同一错误输出两次
- sequence 重新从 1 开始
- 已输出 run_started 后，main 新建 writer 输出 run_failed
- 出现两个 terminal

### 新增 TaskProtocolSession

新增文件：

```text
src/literature_pipeline/protocol/session.py
tests/unit/protocol/test_session.py
```

接口：

```python
class TaskProtocolSession:
    def __init__(
        self,
        writer: JsonlWriter,
        run_context: RunContext,
    ) -> None:
        ...

    @property
    def started(self) -> bool:
        ...

    @property
    def terminal_emitted(self) -> bool:
        ...

    def start(self) -> None:
        ...

    def start_item(self, item_key: str) -> None:
        ...

    def succeed_item(
        self,
        item_key: str,
        warnings: tuple[WarningProblem, ...],
    ) -> None:
        ...

    def skip_item(
        self,
        item_key: str,
        reason: str,
        warnings: tuple[WarningProblem, ...],
    ) -> None:
        ...

    def fail_item(
        self,
        item_key: str,
        problem: ErrorProblem,
    ) -> None:
        ...

    def complete(
        self,
        summary: ItemRunSummary | CleanTempSummary,
        details: CleanTempDetails | None = None,
    ) -> None:
        ...

    def fail_run(
        self,
        problem: ErrorProblem,
    ) -> None:
        ...
```

### 固定所有权规则

#### 查询命令

查询命令不捕获 `PipelineError`：

```text
query command
-> 抛 PipelineError
-> 顶层 run_cli/main
-> ProtocolOutput.write_json(QueryErrorResponse)
```

#### 长任务命令

长任务创建唯一 session：

```text
ProtocolOutput
-> JsonlWriter
-> TaskProtocolSession
```

长任务开始后的所有终态只能由 session 输出。

#### main/run_cli

只处理：

- 参数解析阶段错误
- 查询命令错误
- task session 尚未 start 时的错误
- task session 已 start 时调用同一 session.fail_run()

不得新建第二个 JsonlWriter。

### Session 状态机规则

- `start()` 只能调用一次
- item terminal 前必须有 item_started
- 一个 item 只能有一个 terminal
- run terminal 只能有一个
- run terminal 后禁止任何事件
- sequence 由同一个 writer 连续递增
- run_id 全程不变

### 必须测试

```text
run_started sequence=1
item_started sequence=2
unexpected error
run_failed sequence=3
```

并覆盖：

- double start
- double item terminal
- double run terminal
- terminal 后继续发事件
- fail_run 在尚未 start 时的行为
- query error 不创建 task event
- INTERNAL_ERROR 只输出一次

### 验收标准

CLI 中只有一个组件拥有长任务状态机和 terminal 输出权。

---

## P0-4：修正 CliRunner 与真实入口的测试路径

### 当前问题

当前：

```python
runner.invoke(app, ...)
```

可能绕过：

```python
main()
```

中的参数错误包装。

缺少参数、未知参数等错误发生在 callback 前，不能保证得到结构化 JSON。

### 推荐方案：抽出 run_cli

新增：

```python
def run_cli(
    args: list[str],
    protocol_output: ProtocolOutput,
    run_context: RunContext,
) -> int:
    ...
```

### 生产入口

```python
def main() -> None:
    protocol_output = ProtocolOutput.from_stdout_fd()
    run_context = RunContext.create()
    exit_code = run_cli(
        sys.argv[1:],
        protocol_output,
        run_context,
    )
    raise SystemExit(exit_code)
```

### 测试入口

单元测试直接调用：

```python
exit_code = run_cli(
    args,
    ProtocolOutput(output),
    run_context,
)
```

### CliRunner 使用范围

CliRunner 只保留用于：

- command callback 参数绑定
- 成功路径
- Typer command 注册检查
- `--help`
- `--version`

参数解析错误协议优先测试 `run_cli()` 和 subprocess。

### 必须测试

以下两种入口 payload 一致：

```text
run_cli(...)
python -m literature_pipeline ...
```

覆盖：

- 缺少 `--vault`
- 未知参数
- 非法整数
- 损坏 request file
- query PipelineError
- task PipelineError
- unexpected exception

### 验收标准

文档不再要求裸 `runner.invoke(app, ...)` 自动经过 main wrapper。

---

## P0-5：让 VaultExporter 接收 TransactionHandle

### 当前问题

当前接口：

```python
write_staging(
    staging_dir: Path,
    prepared: PreparedOutput,
    lock: LockIdentity,
)
```

但 Task 要求验证：

- journal
- handle
- operation
- item_dir
- run_id
- containment

仅传 `staging_dir` 无法完整验证 handle 身份。

### 修改接口

统一改为：

```python
class VaultExporter:
    def write_staging(
        self,
        handle: TransactionHandle,
        prepared: PreparedOutput,
        lock: LockIdentity,
    ) -> None:
        ...
```

### 固定校验

Exporter 写入前验证：

```text
handle.run_id == lock.run_id
handle.staging_dir 是 handle.item_dir 的直接子目录
staging_dir 名称 == .staging-<run-id>
journal.run_id == handle.run_id
journal.operation == handle.operation
journal.state == staging_created
journal.staging_dir == handle.staging_dir
staging_dir real path 未逃逸
```

### 调用统一替换

删除：

```python
self._exporter.write_staging(
    handle.staging_dir,
    prepared,
    lock,
)
```

替换为：

```python
self._exporter.write_staging(
    handle,
    prepared,
    lock,
)
```

### 必须测试

- 正常 handle
- 错误 run_id
- 错误 operation
- 非当前 journal
- staging 路径被替换
- handle 来自其他 item
- lock ownership mismatch

### 验收标准

VaultExporter 使用完整 TransactionHandle，不再根据裸路径推断事务身份。

---

## P0-6：定义首次导入时 item root 的安全创建流程

### 当前问题

第一次导入时：

```text
<output-root>/_items/<item-key>/
```

可能不存在。

但 TransactionManager.begin() 需要先写：

```text
item_dir/.transaction.json
```

当前没有定义谁创建 item_dir。

### 固定职责

由 TransactionManager.begin() 负责创建 item root。

### 固定顺序

```text
验证 lock
-> 验证 vault/output root
-> 验证 item_key 为安全 leaf
-> 计算 item_dir
-> 验证 _items 和父目录无 symlink/junction/reparse escape
-> mkdir item_dir
-> 父目录 fsync（平台支持时）
-> 原子写 transaction journal
-> 创建 staging_dir
-> 返回 TransactionHandle
```

### 路径规则

`item_key` 必须：

- 非空
- 不是 `.` 或 `..`
- 不含 `/`
- 不含 `\`
- 不含 drive
- 不是绝对路径
- 满足 Zotero item key 格式

### 首次创建失败

- item root 创建失败：
  - `OUTPUT_ROOT_NOT_WRITABLE` 或 `PATH_OUTSIDE_VAULT`
- journal 写入失败：
  - 保留安全的空 item root
  - 返回 `TRANSACTION_JOURNAL_WRITE_FAILED`
- staging 创建失败：
  - journal 保留为可恢复证据

### 必须测试

```python
def test_begin_creates_item_root_for_first_import(...):
    assert not item_dir.exists()

    handle = manager.begin(...)

    assert item_dir.is_dir()
    assert (item_dir / ".transaction.json").is_file()
    assert handle.staging_dir.is_dir()
```

并覆盖：

- item key `../x`
- item key 含反斜杠
- `_items` 是 symlink
- output root 不可写
- item root mkdir 失败
- journal write 失败
- staging mkdir 失败
- 空 item root 残留可被后续 begin 安全复用

### 验收标准

首次导入和已有 item 的事务启动使用同一安全流程。

---

# 3. P1 修改项

## P1-1：修正 Orchestrator 测试漏传 workdir

### 当前签名

```python
convert_one(
    request: ConvertRequest,
    lock: LockIdentity,
    workdir: Path,
) -> ItemOutcome
```

### 修改测试

所有调用都必须传入：

```python
tmp_path / "run-workdir" / item_key
```

例如：

```python
outcome = orchestrator.convert_one(
    request_for("ABCD1234"),
    lock_identity,
    tmp_path / "run-workdir" / "ABCD1234",
)
```

不建议把 workdir 改成 optional。

### 验收标准

全文不存在只传 request 和 lock 的 `convert_one()` 调用。

---

## P1-2：把事务开始时机移动到 Vault 写入前

### 当前顺序

```text
begin transaction
-> Marker convert
-> OutputBuilder
-> write staging
```

Marker 失败会留下无意义 journal。

### 推荐顺序

```text
resolve attachment
-> SourceSnapshot
-> converter identity
-> Marker convert
-> OutputBuilder.prepare
-> TransactionManager.begin
-> VaultExporter.write_staging
-> GeneratedOutputValidator.validate
-> mark_staging_validated
-> promote
```

### 理由

Marker 和 OutputBuilder 只使用系统 workdir 和内存，不修改 Vault。

只有准备写 Vault 时才开始事务。

### 异常行为

- Marker 失败：
  - 无 journal
  - 无 staging
- OutputBuilder 失败：
  - 无 journal
  - 无 staging
- begin 后失败：
  - 按事务恢复

### 验收标准

事务现场只覆盖真正的 Vault 写入阶段。

---

## P1-3：ProtocolOutput 固定 LF

修改：

```python
protocol_stream = os.fdopen(
    protocol_fd,
    "w",
    encoding="utf-8",
    newline="\n",
    buffering=1,
)
```

### 必须测试

- Windows 环境输出仍使用 LF
- JSONL 每个事件恰好一个 LF
- Query JSON 末尾恰好一个 LF
- 不出现 `\r\n`

---

## P1-4：给结果模型增加状态一致性 validator

### ReleaseResult

建议规则：

```text
released=True:
  error 必须为 None

released=False:
  error 必须存在
```

warning 可与 released=True 同时存在，例如：

```text
LOCK_ALREADY_MISSING
```

### PromotionResult

建议删除：

```python
promoted: bool
```

改为成功即返回：

```python
class PromotionResult(StrictModel):
    warnings: tuple[WarningProblem, ...] = ()
```

失败统一抛 `PipelineError`。

### StaleLockClearResult

模型约束：

```text
status=stale_lock_cleared
-> code=STALE_WRITE_LOCK_CLEARED

status=active_lock
-> code=WRITE_TASK_ALREADY_RUNNING

status=uncertain
-> code 为 LOCK_METADATA_INVALID / PROCESS_IDENTITY_UNAVAILABLE / LOCK_CHANGED_DURING_CLEANUP

status=no_lock
-> code=None
```

### 验收标准

不允许构造自相矛盾的结果模型。

---

## P1-5：插件状态机验证完整 JSONL 流

### 当前不足

Zod 只验证单行字段，不验证跨事件关系。

### 新增状态验证

插件必须维护：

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

### 拒绝情况

- run_id 改变
- sequence 重复
- sequence 跳号
- 第一条不是 run_started
- item terminal 前没有 item_started
- 同一 item 重复 terminal
- run terminal 后继续收到事件
- 两个 run terminal
- run_completed 前仍有 active item

### 必须测试

- 正常单项
- 正常 batch
- run_id 改变
- sequence 2 后直接 4
- item terminal 无 item_started
- double item terminal
- terminal 后事件
- active item 未结束却 run_completed

### 验收标准

插件不仅验证每行 JSON，还验证完整 protocol v1 状态机。

---

# 4. 推荐修改顺序

Agent 按以下顺序修改：

```text
1. 统一 Markdown 危险引用语义
2. 增加 RecoverySourceContext validator
3. 实现 _resolve_recovery_source
4. 增加 TaskProtocolSession
5. 抽出 run_cli
6. 修改 VaultExporter 接收 TransactionHandle
7. 定义首次 item root 创建
8. 修正 convert_one 测试 workdir
9. 后移 TransactionManager.begin
10. 固定 ProtocolOutput newline
11. 增加结果模型 validators
12. 增加插件流状态机
13. 全文搜索并清理旧接口
```

---

# 5. 全文搜索清单

## 修改后必须不存在

```text
assert result.unsafe_asset_references
write_staging(handle.staging_dir
write_staging(staging_dir
runner.invoke(app
ManifestStore.validate_outputs
orchestrator.convert_one(request, lock)
begin transaction -> Marker convert
```

说明：

- `runner.invoke(app` 可保留在 help/version 或 callback 注册测试中。
- 不得用于证明参数解析错误经过 main wrapper。

## 修改后必须存在

```text
TaskProtocolSession
run_cli(
RecoverySourceContext(accessible=False
_resolve_recovery_source
write_staging(handle
TransactionHandle
test_begin_creates_item_root_for_first_import
newline="\n"
expectedSequence
```

---

# 6. Agent 验收检查表

## Markdown

- [ ] 危险本地引用转换阶段立即失败
- [ ] normalizer 不再返回可继续的 unsafe reference
- [ ] verify/validator 可报告 unsafe reference

## Recovery

- [ ] accessible/source 状态有 validator
- [ ] inaccessible context 在真实流程可到达
- [ ] recovery 先于新转换 source 错误
- [ ] unrelated error 不被吞掉

## CLI ownership

- [ ] TaskProtocolSession 是唯一 task 状态机
- [ ] 一个长任务只有一个 writer
- [ ] 一个长任务只有一个 terminal
- [ ] main 不重复输出 task error
- [ ] sequence 连续

## CLI testing

- [ ] run_cli 可直接测试
- [ ] subprocess 和 run_cli payload 一致
- [ ] 裸 CliRunner 不用于 main wrapper 断言

## Exporter

- [ ] write_staging 接收 TransactionHandle
- [ ] handle/journal/lock 一致性校验完整
- [ ] 不使用裸 staging 路径推断事务

## First import

- [ ] TransactionManager 创建 item root
- [ ] item key 路径安全
- [ ] `_items` symlink escape 被拒绝
- [ ] journal/staging 创建失败可恢复

## Orchestrator

- [ ] 所有 convert_one 测试传 workdir
- [ ] Marker 和 OutputBuilder 在 begin 前完成
- [ ] 只有 Vault 写入阶段存在事务

## Protocol output

- [ ] UTF-8
- [ ] LF
- [ ] 单 JSON/JSONL
- [ ] Python/native stdout 噪声不污染协议

## Plugin

- [ ] 验证 run_id
- [ ] 验证 sequence
- [ ] 验证 item 生命周期
- [ ] 验证 run terminal
- [ ] terminal 后拒绝事件

---

# 7. 最终批准条件

完成以下事项后，文档可改为：

```text
状态：已批准进入 Phase 1 实现
```

条件：

1. Markdown 危险引用只保留一种失败语义。
2. RecoverySourceContext 的 inaccessible 路径可真实执行。
3. TaskProtocolSession 成为唯一长任务状态机。
4. run_cli 统一生产入口和测试入口。
5. VaultExporter 接收完整 TransactionHandle。
6. 首次导入 item root 创建流程完整。
7. 所有 convert_one 调用传入 workdir。
8. 事务只在准备写 Vault 时开始。
9. ProtocolOutput 固定 UTF-8 + LF。
10. 插件验证完整 JSONL 事件流。
11. Task 0 已冻结并重新批准 protocol v1。
12. 文档内不存在旧接口和冲突测试。

完成前保留：

```text
状态：有条件批准；完成 Task 0 和剩余实施级接口修订后进入 Phase 1 实现
```
