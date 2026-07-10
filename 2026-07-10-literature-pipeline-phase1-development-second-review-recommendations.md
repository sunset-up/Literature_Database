# Phase 1 开发文档第二轮修改建议

**目标文档：** `2026-07-10-literature-pipeline-phase1-development(1).md`  
**依据文档：** `2026-07-10-literature-pipeline-design(8).md`  
**用途：** 供 Agent 对修改后的 Phase 1 Implementation Plan 进行第二轮定点修订  
**建议状态：** 有条件批准；完成全部 P0 项后再标记为“已批准进入 Phase 1 实现”

---

## 1. 总体结论

当前开发文档已经基本完成上一轮主要修订，核心架构、错误模型、插件配置、输出链、事务、锁、notes 所有权和测试分层均有明显改善。

本轮不建议再次调整总体架构，只需要完成少量关键接口闭环。当前剩余问题主要集中在：

- AttachmentCandidate 信息不足
- MarkerAdapter 依赖注入不完整
- staging 目录结构矛盾
- transaction recovery 缺少 source context
- 插件缺少查询命令 client
- Python module 入口不统一
- batch request file 生命周期缺失
- 显式 metadata refresh 未完整落地
- stale lock cleanup 未接入 doctor
- Task 2 引用了尚未定义的类型

完成全部 P0 项后，文档可正式进入实现。

---

# 2. P0：进入实现前必须完成

## P0-1：扩展 AttachmentCandidate 和 inspect-item schema

### 当前问题

当前模型：

```python
class AttachmentCandidate(StrictModel):
    item_key: str
    attachment_key: str
    content_type: str | None
    stored_filename: str
    accessible: bool
    selection_reason: str | None = None
```

无法支持：

- 根据附件标题识别主全文或 supplementary
- 区分 stored 与 linked attachment
- 校验附件是否属于当前父文献
- inspect-item 展示附件标题
- inspect-item 返回默认选择原因
- linked attachment 返回 `UNSUPPORTED_ATTACHMENT_TYPE`

### 修改要求

将模型调整为：

```python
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
```

如果 repository 内部需要保留 Zotero `linkMode`，可以增加内部 adapter model，但公开领域模型至少必须能区分 stored 和 linked。

新增查询返回模型：

```python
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
```

### candidate_sort_key 规则

排序必须使用模型中真实存在的字段：

1. `is_primary_full_text=True` 优先
2. 标题明确包含 publisher version/full text 等主全文提示时优先
3. 以下标题降权：
   - supplementary
   - supporting information
   - appendix
   - 附件
   - 补充材料
4. 最后按规范化标题和 attachment key 排序

### 测试要求

- 主全文优先
- supplementary 降权
- 相同标题按 attachment key 稳定排序
- linked PDF 可被 inspect-item 展示，但默认不可转换
- override linked PDF 返回 `UNSUPPORTED_ATTACHMENT_TYPE`
- override 其他父文献附件返回 `INVALID_REQUEST`
- inspect-item Python schema 与插件 Zod schema 一致

### 验收标准

`candidate_sort_key`、AttachmentResolver 和 inspect-item 不再依赖模型中不存在的字段。

---

## P0-2：补齐 MarkerAdapter 构造参数与 fake runtime identity

### 当前问题

当前 `MarkerAdapter.__init__()` 没有接收：

- `runtime_inspector`
- `fingerprint_cache`

但实现中直接使用：

```python
self._runtime_inspector
self._fingerprints
```

此外，当测试注入 fake converter 时，不会进入真实 Marker 加载分支，因此 `_runtime_descriptor` 不会生成，`identity()` 会失败。

### 修改要求

构造函数改为：

```python
class MarkerAdapter:
    def __init__(
        self,
        options: dict[str, object],
        runtime_inspector: MarkerRuntimeInspector,
        fingerprint_cache: ModelFingerprintCache,
        converter_factory: Callable[[], Any] | None = None,
        output_extractor: Callable[...] | None = None,
        runtime_descriptor_factory: Callable[[], MarkerRuntimeDescriptor] | None = None,
    ) -> None:
        self._options = options
        self._runtime_inspector = runtime_inspector
        self._fingerprints = fingerprint_cache
        self._converter_factory = converter_factory
        self._output_extractor = output_extractor
        self._runtime_descriptor_factory = runtime_descriptor_factory
```

加载逻辑：

```python
def _load_runtime(self) -> None:
    if self._converter is not None:
        return

    if self._converter_factory is not None:
        self._converter = self._converter_factory()
        if self._runtime_descriptor_factory is not None:
            self._runtime_descriptor = self._runtime_descriptor_factory()
        return

    # 真实 Marker 加载路径
```

### fake adapter 测试

必须能够：

```python
adapter = MarkerAdapter(
    options={...},
    runtime_inspector=fake_inspector,
    fingerprint_cache=fake_cache,
    converter_factory=lambda: fake_converter,
    output_extractor=fake_extractor,
    runtime_descriptor_factory=lambda: fake_descriptor,
)
```

并验证：

- `convert()` 复用 fake converter
- `identity()` 正常返回
- `identity()` 第二次不重复 inspect/hash
- `force_rehash=True` 触发 fingerprint cache
- subprocess E2E fake CLI 不需要安装或加载 Marker

### 验收标准

以下三种运行路径均能获得稳定 identity：

1. 真实 Marker
2. unit test fake converter
3. subprocess E2E fake converter

---

## P0-3：修正 staging 目录结构

### 当前问题

当前计划部分章节把 staging 定义为：

```text
<item>/.staging-<run-id>/generated/
```

而事务 promotion 又要求：

```text
.staging-<run-id> -> generated
```

按此实现会得到：

```text
generated/generated/article.md
```

### 修改要求

统一为：

```text
<item>/.staging-<run-id>/
  article.md
  assets/
  manifest.json
```

promotion：

```text
<item>/.staging-<run-id>/
    -> <item>/generated/
```

backup：

```text
<item>/generated/
    -> <item>/.backup-<run-id>/
```

`VaultExporter.write_staging()` 返回：

```python
item_dir / f".staging-{run_id}"
```

不得在 staging 内再创建 `generated/` 子目录。

### 修改范围

同步修改：

- 目录结构章节
- `PreparedOutput`
- `VaultExporter`
- `TransactionManager.promote`
- journal 字段说明
- recovery 状态矩阵
- E2E 预期路径
- clean-temp 识别规则

### 测试要求

```python
assert (item_dir / "generated" / "article.md").is_file()
assert (item_dir / "generated" / "manifest.json").is_file()
assert not (item_dir / "generated" / "generated").exists()
```

### 验收标准

所有章节对 staging、backup 和 generated 的层级描述完全一致。

---

## P0-4：为 transaction recovery 增加 source context

### 当前问题

设计中 `completed + invalid generated` 的恢复行为依赖：

- source PDF 是否可访问
- 是否存在唯一 backup
- 是否可安全重转

但当前接口：

```python
recover(item_dir: Path, lock: LockIdentity)
```

无法获得 source 信息。

### 推荐方案：两阶段恢复

新增：

```python
class RecoveryInspection(StrictModel):
    item_dir: Path
    journal_state: str
    requires_source_check: bool
    source_required_reason: str | None
    has_unique_backup: bool
    safe_action: str | None


class RecoverySourceContext(StrictModel):
    accessible: bool
    source_sha256: str | None = None
```

接口：

```python
class TransactionManager:
    def inspect_recovery(
        self,
        item_dir: Path,
        lock: LockIdentity,
    ) -> RecoveryInspection: ...

    def apply_recovery(
        self,
        inspection: RecoveryInspection,
        source: RecoverySourceContext | None,
        lock: LockIdentity,
    ) -> RecoveryResult: ...
```

orchestrator 顺序：

```text
inspect recovery
-> 如果 recovery 需要 source 信息，读取 Zotero/附件并确认可访问
-> apply recovery
-> 再进行新的转换决策
```

### 必须明确的行为

| 状态 | 行为 |
|---|---|
| completed-invalid + source accessible + no backup | 重命名 completed-invalid evidence，允许新转换 |
| completed-invalid + source unavailable | `TRANSACTION_RECOVERY_REQUIRED` |
| completed-invalid + unique backup | 不自动覆盖，返回人工恢复 |
| completed-invalid + multiple backups | `TRANSACTION_STATE_MISMATCH` |
| rollback_failed | 保留全部现场，禁止新事务 |
| journal invalid | 保留全部现场，禁止猜测 |

### 测试要求

参数化覆盖：

- source accessible/unavailable
- backup none/one/multiple
- source hash 可读/读取失败
- recovery evidence 创建后新转换失败
- recovery evidence 在新转换成功后删除

### 验收标准

`recover()` 不再在缺少 source 信息的情况下猜测。

---

## P0-5：为插件增加 Query Client

### 当前问题

插件当前只定义适合 JSONL 长任务的 client，但以下命令是单 JSON 查询：

- `list-items`
- `inspect-item`
- `doctor`

ItemPicker 无法使用 task event parser 处理这些命令。

### 修改要求

拆分为：

```typescript
class CliClient {
  async runQuery<T>(
    executable: string,
    args: readonly string[],
    settings: PluginSettings,
    schema: z.ZodType<T>,
  ): Promise<T> {
    ...
  }

  async runTask(
    executable: string,
    args: readonly string[],
    settings: PluginSettings,
    onEvent?: (event: TaskEvent) => void,
  ): Promise<RunResult> {
    ...
  }
}
```

### runQuery 规则

- 收集完整 stdout
- stdout 必须只有一个 JSON document
- 前后空白允许
- 额外非空文本禁止
- 两个 JSON document 禁止
- 使用命令对应的 Zod schema
- 非零退出码时解析查询错误 JSON
- stderr 仅用于诊断，不参与结果解析

### 必须新增的 Zod schema

```text
ListItemsResponse
InspectItemResponse
DoctorResponse
QueryErrorResponse
```

### 插件测试

- list-items 正常分页
- list-items cursor 传递
- inspect-item 多附件
- doctor 正常结果
- doctor 查询错误
- stdout 两个 JSON 失败
- stdout 普通文本污染失败
- 非零退出码但有结构化错误
- JSON schema 不匹配失败

### 验收标准

ItemPicker、Doctor UI 和长任务进度 UI 分别使用正确的 client 方法。

---

## P0-6：统一 Python module 入口

### 当前问题

文档中同时出现：

```text
python -m literature_pipeline
python -m literature_pipeline.cli.app
```

但目录中没有明确的 `__main__.py`。

### 修改要求

新增：

```python
# src/literature_pipeline/__main__.py
from literature_pipeline.cli.app import main

if __name__ == "__main__":
    main()
```

统一入口：

```text
python -m literature_pipeline
```

console script 保持：

```toml
[project.scripts]
literature-pipeline = "literature_pipeline.cli.app:main"
```

### 同步修改位置

- 插件启动优先级
- CliClient 测试
- subprocess E2E
- 手工测试
- README/开发文档命令
- Doctor executable 检测
- 错误提示

### 验收标准

以下两种方式等价：

```text
literature-pipeline ...
python -m literature_pipeline ...
```

不再使用 `python -m literature_pipeline.cli.app`。

---

## P0-7：定义插件 batch request file 生命周期

### 当前问题

CLI 使用：

```text
convert-batch --request-file <batch.json>
refresh-metadata --request-file <batch.json>
```

但插件没有定义 request file 的创建、写入、原子性和清理流程。

### 修改要求

新增：

```typescript
class RequestFileManager {
  async createBatchRequest(items: readonly BatchRequestItem[]): Promise<string>;
  async remove(path: string): Promise<void>;
}
```

### 文件位置

使用：

- OS temp directory
- 或插件专用系统 cache directory

不得写入 Vault。

### 文件内容

只允许：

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

不得包含：

- PDF 绝对路径
- Zotero DB 路径
- Vault 路径
- Python 环境路径

### 写入规则

1. 创建随机临时文件
2. UTF-8 写入
3. flush 并关闭
4. 原子 rename 为正式 request file
5. 启动 CLI
6. 在 `finally` 中删除
7. 删除失败只记录插件日志

### 测试要求

- 中文 temp 路径
- 空格路径
- 写入完成后才启动 CLI
- CLI 启动失败仍清理
- CLI 中途失败仍清理
- 插件卸载时清理
- 清理失败不改变 run terminal

### 验收标准

插件批量命令不依赖手工创建 request file。

---

## P0-8：完整实现显式 refresh-metadata

### 当前问题

核心接口定义了：

```python
refresh_metadata(...)
```

但实施任务主要详细描述了 `convert_one()`，显式 refresh 行为尚未闭环。

### 修改要求

Task 11 增加完整方法：

```python
def refresh_metadata(
    self,
    request: RefreshRequest,
    lock: LockIdentity,
) -> ItemOutcome:
    ...
```

### 固定行为

显式 `refresh-metadata`：

- 不调用 Marker
- 不自动回退到 full conversion
- generated 缺失：
  - `GENERATED_OUTPUT_NOT_FOUND`
- manifest 无效：
  - 返回对应结构化错误
- frontmatter 无法解析：
  - `FRONTMATTER_PARSE_FAILED`
- body hash 不符：
  - `BODY_HASH_MISMATCH`
- source PDF 不可访问：
  - 明确失败，不修改 generated
- attachment identity 已变化：
  - 不做 metadata refresh，提示执行 full conversion
- 正常 refresh：
  - body bytes 不变
  - `converted_at` 不变
  - `metadata_refreshed_at` 更新
  - manifest metadata fingerprint 更新
  - 使用完整事务 promotion

### batch 行为

- 单项失败后继续下一项
- 每项有独立 terminal
- 最终 summary 统计 failed
- 整个 batch 只持有一次全局锁

### 测试要求

- 正常 refresh
- generated 缺失
- manifest 损坏
- frontmatter 损坏
- body hash 变化
- source 不可访问
- attachment identity 改变
- Marker mock 断言未调用
- batch 中间一项失败后继续

### 验收标准

自动转换中的 metadata-only 决策和显式 refresh-metadata 行为被清楚区分。

---

## P0-9：接通 doctor stale-lock cleanup

### 当前问题

文档中存在：

```text
doctor --clear-stale-lock
```

但没有完整服务接口、返回模型和调用链。

### 修改要求

在锁服务中增加：

```python
class LockInspection(StrictModel):
    exists: bool
    valid_metadata: bool
    process_state: Literal["running", "stale", "uncertain", "missing"]
    run_id: str | None
    pid: int | None


class StaleLockClearResult(StrictModel):
    status: Literal[
        "no_lock",
        "active_lock",
        "stale_lock_cleared",
        "uncertain",
    ]
    code: str | None
```

接口：

```python
class SimpleWriteLock:
    def inspect(self, vault: Path) -> LockInspection: ...
    def clear_stale(self, vault: Path) -> StaleLockClearResult: ...
```

Doctor：

```python
if request.clear_stale_lock:
    return self.write_lock.clear_stale(request.vault)
```

### 固定行为

- 不获取被清理的锁
- 不修改 Vault 文献内容
- active lock：
  - `WRITE_TASK_ALREADY_RUNNING`
- metadata invalid：
  - `LOCK_METADATA_INVALID`
- process identity unavailable：
  - `PROCESS_IDENTITY_UNAVAILABLE`
- 二次读取变化：
  - `LOCK_CHANGED_DURING_CLEANUP`
- 删除成功：
  - 成功结果 `STALE_WRITE_LOCK_CLEARED`

`STALE_WRITE_LOCK_CLEARED` 是成功结果码，不需要放入 ErrorCode。

### 测试要求

- 无锁
- 活动锁
- stale 锁
- PID 重用
- metadata 损坏
- process identity 不可用
- 二次读取发生变化
- 删除权限失败

### 验收标准

doctor 命令真实调用 stale-lock cleanup，而不是只接受参数。

---

## P0-10：修正 Task 2 中未定义类型

### 当前问题

核心接口章节引用：

- Manifest
- ValidationResult
- LockIdentity
- ReleaseResult
- RecoveryResult
- PromotionResult
- ConvertRequest
- RefreshRequest

并声明这些签名在 Task 2 中落实，但 Task 2 没有创建对应类型。

### 推荐修改

新增：

```text
src/literature_pipeline/domain/contracts.py
```

Task 2 创建跨模块公共契约：

```python
class ConvertRequest(StrictModel): ...
class RefreshRequest(StrictModel): ...
class ValidationResult(StrictModel): ...
class LockIdentity(StrictModel): ...
class ReleaseResult(StrictModel): ...
class RecoveryResult(StrictModel): ...
class PromotionResult(StrictModel): ...
```

Manifest 可以：

- 在 Task 5 定义
- Task 2 的 Protocol 使用 forward reference
- 或将 Manifest schema 放入 domain/contracts.py

建议不要把复杂文件系统内部状态全部塞入 domain，只放真正跨模块共享的类型。

### 替代方案

删除：

> 这些签名在 Task 2 中落实为可导入类型

改为：

> 每个类型在其所属 Task 首次引入，并在引入后立即通过 mypy。

### 验收标准

Agent 完成 Task 2 后运行 mypy，不会因引用尚不存在的类型失败。

---

# 3. P1：建议同步修订

## P1-1：修正重复图片引用规则

### 当前问题

当前规则：

> 引用次数超过同名 asset 数量时返回 MARKER_OUTPUT_INVALID

同一图片被引用多次是合法 Markdown，不应因为重复引用而失败。

### 修改规则

- 相同原始路径的重复引用映射到同一个 canonical asset
- 相同原始名称且内容 hash 相同的 asset 可去重
- 相同原始名称但内容不同：
  - 如果 Marker 提供唯一 source identity，则按 identity 映射
  - 无法唯一映射时返回明确的 ambiguous asset error
- 不按引用次数“消费”asset

### 测试

- 同一图片引用两次
- 同名同内容两个 asset
- 同名不同内容但可区分
- 同名不同内容且无法区分

---

## P1-2：补齐 TaskEvent 联合模型

### 当前问题

示例联合模型未包含：

- RunStarted
- ItemStarted
- RunFailed

### 修改要求

完整联合：

```python
TaskEvent = Annotated[
    RunStarted
    | ItemStarted
    | ItemSucceeded
    | ItemSkipped
    | ItemFailed
    | RunCompleted
    | RunFailed,
    Field(discriminator="event"),
]
```

### 模型层约束

- `ItemRunSummary` 自己校验五类计数之和等于 total
- clean-temp summary 必须有 details
- item summary 禁止 details
- terminal event 只能出现一次
- sequence 严格递增

### 协议兼容

如果保留新字段：

```text
result_kind
```

应同步更新设计文档的协议章节，避免开发文档单方面修改公开协议。

---

## P1-3：补回日志保留天数

### 当前问题

当前设置只有：

- log_max_bytes
- log_backup_count

设计要求“保留天数”，backup count 不能替代 retention days。

### 修改要求

增加：

```text
LITERATURE_PIPELINE_LOG_RETENTION_DAYS=14
```

Settings：

```python
log_retention_days: int = Field(default=14, ge=1, le=365)
```

日志初始化或 doctor 时清理：

```text
mtime 超过 retention days 的轮换日志
```

清理失败只产生 `LOG_WRITE_WARNING`，不阻塞转换。

---

## P1-4：增加插件模型下载确认 UI

### 修改要求

流程：

```text
doctor 检测模型缺失
-> 返回 MARKER_MODEL_DOWNLOAD_REQUIRED
-> 插件展示确认对话框
-> 显示网络、磁盘和耗时风险
-> 用户确认
-> 调用 doctor --full --allow-model-download
```

用户取消：

- 不启动下载进程
- UI 恢复 idle
- 不生成 run_failed

### 测试

- 用户确认
- 用户取消
- 下载失败
- 下载完成后重新 doctor
- 不带确认不得传 `--allow-model-download`

---

## P1-5：调整 Task 1 中无法执行的 stdout 测试

### 当前问题

Task 1 尚无 CLI 和 MarkerAdapter，却要求验证第三方 stdout 重定向。

### 修改要求

- Task 1：
  - 只验证 logging handler 不绑定 stdout
- Task 6：
  - 验证 Python `print()` 和 `os.write(1, ...)` 被隔离
- CLI Task：
  - 验证 stdout 逐行都是协议 JSON/JSONL

---

## P1-6：增加真实 CLI + Marker 发布门

### 当前状态

默认 E2E 使用 fake converter，真实 Marker 测试主要停留在 adapter smoke。

### 建议新增可选发布测试

```text
真实 CLI
-> 真实 Marker
-> OutputBuilder
-> staging
-> transaction promotion
-> generated
-> 第二次执行 skip
```

标记为：

```python
@pytest.mark.marker
@pytest.mark.release
```

普通 CI 可跳过，发布前必须运行。

---

# 4. 推荐的最终修订顺序

```text
1. AttachmentCandidate 与 inspect-item schema
2. MarkerAdapter 构造参数与 fake identity
3. staging 目录统一
4. transaction recovery source context
5. plugin runQuery
6. Python module 入口统一
7. RequestFileManager
8. 显式 refresh-metadata
9. doctor stale-lock cleanup
10. Task 2 类型落地
11. 图片重复引用规则
12. 协议联合模型补全
13. 日志 retention days
14. 模型下载确认 UI
```

---

# 5. Agent 完成检查表

## Attachment

- [ ] AttachmentCandidate 包含 title
- [ ] 可区分 stored/linked
- [ ] 包含 parent item identity
- [ ] inspect-item 有严格 Python schema
- [ ] inspect-item 有对应 Zod schema
- [ ] candidate_sort_key 使用真实字段

## Marker

- [ ] runtime_inspector 通过构造函数注入
- [ ] fingerprint_cache 通过构造函数注入
- [ ] fake converter 可注入 runtime descriptor
- [ ] unit/E2E fake 路径可正常 identity
- [ ] 真实 Marker 路径可正常 identity

## Staging

- [ ] staging 内不再嵌套 generated
- [ ] promotion 后路径为 generated/article.md
- [ ] recovery 和 clean-temp 使用同一目录规则

## Recovery

- [ ] recovery 可以获得 source accessible 状态
- [ ] completed-invalid 行为有完整矩阵
- [ ] recovery evidence 生命周期有测试
- [ ] source unavailable 时不猜测

## Plugin

- [ ] 有 runQuery
- [ ] 有 runTask
- [ ] list-items/inspect-item/doctor 使用 runQuery
- [ ] batch request file 自动创建
- [ ] request file finally 清理
- [ ] Python module 入口统一

## Metadata refresh

- [ ] 显式 refresh 不调用 Marker
- [ ] 显式 refresh 不自动 full conversion
- [ ] generated/frontmatter/body/source 异常均有稳定错误
- [ ] batch 单项失败后继续

## Doctor/Lock

- [ ] doctor 调用 clear_stale
- [ ] stale clear 有成功结果模型
- [ ] active/uncertain/changed/invalid 均有测试

## Contracts

- [ ] Task 2 不引用尚不存在的类型
- [ ] mypy 可在每个 Task 门独立通过

---

# 6. 重新批准条件

只有满足以下条件，文档顶部才能保留：

```text
状态：已批准进入 Phase 1 实现
```

批准条件：

1. 全部 P0 项已落实到具体模型、接口、Task 和测试。
2. MarkerAdapter 在真实、unit fake 和 subprocess fake 三种路径下都能生成 identity。
3. staging promotion 不会产生 `generated/generated/`。
4. completed-invalid recovery 能基于 source accessibility 做确定性处理。
5. 插件查询命令和长任务使用不同 client 路径。
6. batch request file 的创建、原子写入和清理已定义。
7. 显式 metadata refresh 行为已完整实现。
8. doctor stale-lock cleanup 有实际调用链。
9. Task 2 后运行 mypy 不会遇到未定义类型。
10. 文档中的代码示例、测试和文字说明不再相互矛盾。

建议修订完成前使用：

```text
状态：有条件批准；核心架构已稳定，剩余接口闭环完成后进入实施
```
