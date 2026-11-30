# Word 模板样式配置合同

## Scenario：Admin 版本治理与多文种字体配置

### 1. Scope / Trigger

- 触发：修改 `template-config/v1`、页面样式字段、样式编辑 API、Template Version 默认指针、DOCX/YAML 绑定、验证任务权限或 Word 字体槽位。
- 唯一结构 owner：`app/domains/templates/layout_config_schema.py`；renderer、管理 API 和前端表单不得各自维护字段集合或兼容规则。
- 唯一 OOXML 字体写入 owner：`app/conversion/docx_rules/run_fonts.py`；正式 DocumentIR 和 legacy conversion 必须共同调用。
- 模板配置进入正式 DOCX 后与源页面、分栏、分页、页眉页脚发生冲突时，以 [Word 生成规则](./word-generation-rules.md) 为输出行为权威；本文继续只拥有 API、schema、版本和字体字段合同。

### 2. Signatures

- `TemplateReadService.bootstrap_manifest_versions() -> None`：启动登记缺失 seed，并核对已有内置 seed 的 DOCX 身份。
- `TemplateReadService.list_template_versions(template_id: str) -> list[TemplateVersionResponse]`：MySQL 列出已登记版本。file/SQLite 保留旧目录/manifest 视图。
- `GET /api/v1/templates/{template_id}/versions`：沿用 admin-only 和现有响应字段。
- `POST /api/v1/templates`：multipart 的 `layout_config_path` 必填。模板摘要和版本响应投影 `legacy_internal_only`。
- `GET /api/v1/templates/{template_id}/layout-config?version={int}`：admin-only 读取默认或指定版本。
- `POST /api/v1/templates/{template_id}/layout-config/versions`：admin-only 创建不可变 draft。
- `POST /api/v1/templates/{template_id}/versions/{version}/set-default`：admin-only 把指定 published 版本设为默认，请求体必须提供非空 `set_default_reason`。
- 保存请求：

```json
{
  "base_template_version_id": "default@1",
  "expected_config_sha256": "sha256:...",
  "expected_active_template_version_id": "default@1",
  "changes": {"normal": {"western_font_name": "Arial"}},
  "change_note": "调整正文西文字体"
}
```

- 字体字段：
  - 段落类：`font_name`、`western_font_name`、`complex_script_font_name`。
  - 页眉：`title_font_name`、`title_western_font_name`、`title_complex_script_font_name`。
  - 页脚：`font_name`、`western_font_name`、`complex_script_font_name`。
- `ResourceVersionRepositoryProtocol.create_resource_version(record)`：只插入，不覆盖。
- `ResourceVersionRepositoryProtocol.allocate_next_version(type, id, minimum_next)`：MySQL 事务内分配不复用整数。
- `get_default_resource_pointer(type, id)` 读取原始指针的版本和更新时间。`switch_default_resource_version(record, expected_pointer=..., audit_event=...)` 返回事务确认后的记录，条件冲突返回 `None`。目录仓储的 `set_default_template_version(record, expected_pointer=..., audit_event=...)` 在持有目录锁的事务内复用同一切换逻辑。
- 内部 `TemplateConfigPackage.load_content(content: bytes)`：与 `load(path)` 共享既有 YAML object、schema、归一化和字段值校验；renderer 单次读取字节后同时计算 hash 和解析，不增加 API/schema 字段。
- 内部 `resolve_bundled_template_seed(root_dir)` 返回 manifest 唯一启用的内置默认版本及 DOCX/YAML 路径。
- 内部 `validate_template_package(template_path=..., layout_config_path=...)` 返回已预检字节的 SHA-256；失败提供固定 `code` 和逻辑 `path`。
- bundled seed 清单：`default@2` 指向 `resources/template_configs/datasheet_template_v2.yaml`；已发布 `default@1` payload 继续指向 `resources/template_configs/datasheet_template.yaml`。

### 3. Contracts

#### 3.1 版本与权限

- `changes` 只能出现编辑 schema 中 `readonly=false` 的叶子字段，服务从 exact base 合并后做完整严格模型校验。
- `schema_version`、`template_name`、`output_filename`、`sample_content`、隐藏 renderer 字段和页面宽高不允许修改。
- 保存只创建 draft；只有真实验证任务成功后才能 publish，只有 published 才能 set-default。带模板快照的验证任务须绑定同一草稿的 SHA-256。发布以预检时的 DRAFT 状态和快照哈希为条件，一次写入发布状态与验证字段。旧替换入口与版本创建共用版本分配，目录和记录仅创建。
- MySQL 的模板目录持有名称、描述、启用与删除状态、上传缺省配置。全局默认模板 ID 与每模板的默认版本均由 MySQL 持有，后者仍保存在 `resource_default_versions`。版本默认和全局默认使用独立 API。生产清单只作为只读 seed，`template_state.json` 仅用于迁移与本地兼容。
- 显式 `set-default` 先验证 published 登记记录、DOCX 和已绑定 YAML 的实际字节及哈希。MySQL 按请求观察到的旧指针及预检快照比较写入，在同一事务读回确认并保存成功审计。两个请求从同一指针切到新版本时，冲突请求返回 HTTP 409 `template_default_conflict`。目录模式先锁模板目录行，再锁目标版本和指针，版本禁用与切换共享该锁顺序。
- `set-default` 只更新指定模板的版本指针。全局默认模板 ID 使用独立 `PATCH /api/v1/templates/{template_id}/default`。COMMIT 已发送但结果无法确认时，客户端先读版本列表核对当前状态。
- Job 创建时固化 Template Version；普通用户只能选 published，admin 可显式创建 draft 验证任务，Worker 只消费已固化版本。
- 版本 YAML 缺失、损坏、schema 不支持或 hash 不匹配时失败关闭，不回退其他 YAML 或 renderer 默认值。
- RND-503 图片历史重验消费原文件冻结的必要规范化格式输入，不重读当前 YAML/默认指针。配置 owner 继续只定义唯一结构；图片私有输入/报告版本与恢复合同由 Word 生成规则拥有，不把任意 YAML 或可变路径存入事件。

生产目录写入通过 `TemplateCatalogRepositoryProtocol`。目录键 `template_catalog.template_id` 与资源版本按 MySQL 唯一性规则匹配；`template_catalog_defaults` 持有单行全局默认。目录与首版 draft 同事务提交。写入先固化受管文件，事务回滚只清理本次上传拥有的候选。事务提交应答丢失时，独立连接读回路径和哈希；不能确认时返回 `503 template_catalog_commit_unknown` 并保留文件供对账。目录停用、删除和全局默认切换按全局指针再按模板行加锁。版本生命周期写入使用同一模板行锁。

旧部署用 `scripts/ops/migrate_template_catalog.py --legacy-manifest <旧清单>` 只读预检。通过 `--apply --expected-evidence <预检指纹>` 明确执行，再用 `--verify` 复核。清单、旧默认状态、数据库及资产需在停写期间冻结。未获证据的孤立草稿和文件仅列出；已明确删除的 seed 保留删除状态。无冲突的重复应用保持历史快照身份。

#### 3.2 多文种字体

- `font_name` 写入 `w:rFonts/@w:eastAsia`。
- `western_font_name` 写入 `run.font.name`、`w:rFonts/@w:ascii` 和 `@w:hAnsi`。
- `complex_script_font_name` 写入 `w:rFonts/@w:cs`。
- 旧段落配置缺少新增字段时，西文和复杂文种补为同组 `font_name`；页眉对应补为 `title_font_name`。
- 旧页脚没有字体字段时补为三个空字符串，继续继承模板既有页脚字体。
- 兼容补齐只检查字段是否存在；显式空字符串必须保留，不能使用 `value or font_name`。
- 内置 seed 西文字体为 `Arial`，复杂文种字体为 `Times New Roman`；字体是否安装由目标系统负责。
- `schema_version` 保持 `template-config/v1`，无需批量改写历史版本；读取和创建新 draft 时由唯一 schema owner 归一化缺失字体字段。

#### 3.3 Bundled seed 不可变性

- 已发布 seed 的版本号、资源路径和文件字节共同构成不可变合同；`default@1` YAML 的 SHA-256 固定为 `1a9ce13488a491367fbfde8d143d22b6cf7c0ce064c99c224ae09ef93f5b3818`。
- 新默认配置必须新建版本文件并提升 manifest `version`；不得原地修改历史路径、覆盖数据库 payload、放松 hash 校验或增加双路径 fallback。
- `bootstrap_manifest_versions()` 只登记 manifest 中缺失的 published 版本；数据库已有默认指针时保持不变，空库才把 manifest 版本设为初始默认。
- 当前内置默认资源由仓库 manifest 的唯一启用 seed 解析；`Settings` 和本地转换缺省使用该入口。正式快照与发布预检的显式版本资源由持久化 payload 定位；MySQL 默认版本继续由数据库指针决定。历史 YAML 的身份说明写在 manifest 和维护文档中，保留发布路径与原始字节。
- 同号冲突核对只适用于 `is_default_seed=true`、真实路径位于 `root_dir/resources/templates` 且不属于当前 `template_id/v{version}` 受管目录的内置 DOCX。自定义上传或替换默认模板的已有 draft 不纳入该核对，即使存储根位于 `resources/templates` 内。
- 已有内置 seed 的 `payload.template_id/version`、`docx_sha256` 必须与该 seed 一致；`docx_path` 按 `root_dir` 解析相对路径并规范化真实路径后，允许等于 seed 路径或位于 `settings.templates_storage_dir/<template_id>/v<version>/` 内。该规则允许同内容的受管上传记录与 bundled seed 共存，仅用于启动身份判定，不改登记路径、不探测备用文件。其他模板/版本目录或任意其他路径仍为冲突。
- `snapshot_hash` 必须匹配持久化 payload 自身；同号 draft 或身份/完整性冲突抛出含 `template_id@version` 的 `ValueError`，不覆写该记录或移动其默认指针。
- 不将新 manifest 的完整 payload hash 与旧记录直接比较；合法名称、描述等元数据变化不得覆写旧快照。身份有效的 disabled/superseded seed 保持关闭，不因初始化复活。
- 生产环境将内置默认版本从 `default@1` 切到 `default@2` 时，先分别读取并验证两版，再显式调用 set-default。若后续发布门禁失败，在新后端在线时把默认指针恢复到 v1，读回成功后回滚旧代码。模板目录迁移保留现有的合法版本默认指针。

#### 3.4 历史版本列表与 payload 归属

- MySQL 版本列表只显示登记记录，并使用对应 payload 定位资源。file/SQLite 列表保留受管 `vN` 目录与 manifest 视图。可解析整数版本去重并降序，保留 draft/published/disabled/superseded、默认标识与验证/发布字段。
- 目录、manifest 和补回阶段共用按可解析整数建立的 record 索引；`"01"` 等历史 key 不能因后续整数去重而丢失 payload。并存时优先规范 key `str(version)`，没有规范 key 时沿仓储返回顺序保留首条等价整数记录，不改写持久化 key。
- 对已有 record 的目录、manifest 与补回条目，均复用 `_template_version_path(template, version, record.payload)`；不得以目录首个残留 DOCX 或新 seed 遮蔽登记路径。file/SQLite 兼容视图保留无 record 的旧目录候选。
- payload 指向的原文件丢失时，现有 asset builder 返回 `exists=false`；不借用其他版本充数。列表展示不替代生成时的授权和 YAML 严格校验，生产 `resolve_template_version()` 不用作列表过滤器。
- 版本列表为只读投影。file/SQLite 沿用原默认 template id 懒初始化。持久化 hash 的 `sha256:` 前缀与列表 asset 的裸 hex 格式保持不变。

#### 3.5 联合预检与任务实物

- 模板创建、替换、版式草稿、发布和 seed bootstrap 共用联合预检，使用实际的 DOCX 和 YAML 字节校验 OPC 内部关系、可达装饰媒体、Word 样式、页面几何和语言配置变体。新版本必须绑定 YAML。既有模板的上传与替换可继承有效配置，登记最终使用的路径及哈希。版式草稿的严格编辑规则继续由 `apply_layout_changes` 拥有。
- 新发布草稿的基础配置和语言覆盖均须清除非空 `header.logo_path`。已有发布版本在所有语言都不读取外部 Logo 时可继续使用，包括保持原 YAML 和哈希的 `default@1`、`default@2`。从旧配置派生合规样式草稿时仅清理新候选的无效力路径。
- 缺 YAML 或任一语言会读取外部 Logo 的历史版本仅供原任务恢复和内部下载。模板 API 投影 `legacy_internal_only`。全局和版本默认切换都拒绝该类版本。当前指针由管理员显式切换。
- `part_number` 和 `category` 保留历史配置与预览值，编辑器两组均只读。消费测试登记每个可编辑叶子及适用的 OOXML 分支。
- 正式任务的 `request_snapshot.resources` 固化同一已解析模板版本和格式规则。快照记录及 canonical payload 自洽后，按内容 SHA-256 核验 DOCX、YAML 和部门规则，从任务目录使用同次已认证字节。任务路径按绑定身份定位，文件以同目录临时文件、flush、fsync、原子 replace 写入，已有副本先对账。
- file/SQLite 环境没有登记资源快照时，新任务将准入所读 YAML 的 `template_layout_config_sha256` 保存到请求快照。renderer 对本次实际读取的字节做比较。无此字段的历史任务沿用原恢复路径。
- 普通重试和显式术语重绑都保留模板绑定。模板级停用或删除只阻止新建和克隆任务，包含继承源快照的克隆。已绑定任务的 Worker 仅认证数据库版本状态及快照，显式禁用版本仍阻止渲染。正式渲染与发布证明共用实际资源身份；无快照的历史任务继续通过既有模板与规则入口。

### 4. Validation & Error Matrix

| 条件 | 状态/行为 |
|---|---|
| 非 admin 读取、列版本或保存 | `403`，前后端同时隐藏/拒绝 |
| 模板或版本不存在 | `404`，不 fallback 到其他 YAML |
| 新资源缺 YAML，或草稿声明外部 Logo 后申请发布 | 按入口返回模板字段错误，写入前拒绝 |
| 无 YAML 的旧版本或会读取外部 Logo 的旧发布版本用于新任务、克隆或设默认 | `legacy_internal_only`，拒绝绑定，保留原指针及任务记录 |
| active version 或 base hash 变化 | `409`，返回当前 active version 与 config hash |
| 未知、只读、类型、范围、边距或 Word 表格样式错误 | `422`，返回 `field_errors[].path/code/message` |
| MySQL 版本服务或原子文件写入不可用 | `503`，不声明保存成功 |
| 旧段落只有 `font_name` | GET 补齐两种新增字体；新 draft 显式保存补齐值 |
| 新增字体字段显式为 `""` | GET、patch、保存和渲染均保留空值 |
| 页眉只有 `title_font_name` | GET 和新 draft 补齐两种新增字体 |
| 旧页脚没有字体字段 | API 返回三个空字符串，不改变模板继承 |
| 目标系统未安装配置字体 | DOCX 仍写入配置值，不伪造安装状态 |
| `default@1` payload/hash 与仓库 v1 文件一致 | 严格读取历史版本，不改默认指针 |
| 已有 `default@1` 默认后启动 v2 manifest | 创建 published `default@2`，默认仍为 `default@1` |
| 空 MySQL 资源库启动 v2 manifest | 创建并默认到 `default@2` |
| 历史 payload 的资源 hash 不匹配 | 明确失败，不探测 v2 或其他路径 |
| set-default 指向非 published 版本或理由为空 | 明确拒绝，不移动默认指针 |
| set-default 的 DOCX 或已绑定 YAML 缺失、包无效或哈希变化 | HTTP 400，沿用模板包原因码，原指针和审计保持原值 |
| 预检后目标或原默认指针变化 | HTTP 409 `template_default_conflict`，保留其他事务的写入 |
| set-default 在提交前读回不符或审计写入失败 | 回滚本次版本切换 |
| set-default 提交结果未知 | HTTP 503 `template_default_commit_unknown`，客户端读取实际默认指针 |
| 同号内置 seed 的 DOCX 身份或 payload 自洽性冲突 | 启动明确抛出 ValueError，不覆盖冲突记录/默认指针 |
| 同号非 draft 记录使用同版本受管 DOCX 路径，内容 hash 相同且 payload 自洽 | 启动通过，保留登记记录及原默认指针语义 |
| 默认模板已替换成受管目录的已有 draft | 初始化保留 draft，不误判内置冲突或自动发布 |
| 历史 record 不在受管目录或当前 manifest | 按原 payload 补入版本列表 |
| 登记文件丢失但目录/manifest 有其他 DOCX | 该版本显示 exists=false，不换件 |
| DOCX、关系、媒体或 YAML 联合预检失败 | 写入前返回逻辑字段和稳定原因码。默认指针、草稿目录和资源记录不写入 |
| 预检后的草稿状态或快照身份发生变化 | HTTP 409 `template_draft_conflict`，不切换默认指针 |
| 初次物化时源或任务副本内容与绑定不符 | 失败码 `template_docx_hash_mismatch`、`template_layout_config_hash_mismatch` 或 `term_rule_hash_mismatch`，事件不含文件系统路径 |
| 停用或删除模板后新建或克隆，或 Worker 执行已绑定任务 | 新绑定拒绝；已有快照继续按原版本认证渲染 |
| 显式禁用非默认版本后执行已绑定任务 | 渲染返回 `resource_snapshot_invalid_status` |
| 事务提交结果未知且无法核实本次候选 | `503 template_catalog_commit_unknown`，保留候选以供对账 |
| 默认模板切换或共享文件在首次物化后被改写 | 已绑定任务核验并复用其副本，新任务使用新默认绑定 |

### 5. Good / Base / Bad Cases

- Good：从当前 `default@2` 只提交 `normal.western_font_name`，生成 `default@3` draft，seed YAML 与默认指针不变；真实 DOCX 的 `eastAsia/ascii/hAnsi/cs` 分别匹配三类字体。
- Good：manifest 发布 bundled `default@2` 后，已有生产 `default@1` 仍按固定路径/hash 读取，运维验证通过后再显式 set-default。
- Base：旧 YAML 只有 `font_name: 宋体`，无需迁移即可读取和生成，四个字体槽位继续使用宋体。
- Base：符合 YAML 与 Logo 准入的历史 published 版本通过 set-default 回滚，使用原登记文件及哈希，指针和成功审计一起提交。
- Good：manifest 进入 seed v2 后，旧 v1 仍按数据库默认指针和原 payload 列出；目录残留 DOCX 不遮蔽登记文件。
- Bad：为消除同号冲突更新 published payload/hash，或用完整新 manifest hash 拒绝合法元数据变化。
- Bad：提交完整 YAML、只读字段、未知字段或不存在的 Word table style。
- Bad：普通用户通过 create/clone/retry 注入 draft version。
- Bad：在 renderer 中再次直接写 `rFonts`，或用 truthy fallback 吞掉显式空字符串。
- Bad：在相同 manifest 版本下原地修改 bundled YAML，或在 hash 失败时猜测另一个资源路径。
- Bad：先更新默认指针，再校验文件或另开连接追加审计。正确顺序是先做资源预检，再在同一事务内切换、读回及写审计。

### 6. Tests Required

- `tests.test_template_layout_config_schema`：真实 seed、严格 schema、只读/未知/非有限数值/颜色/边距/Logo 路径、旧字体字段归一化和显式空字符串。
- `tests.test_fastapi_jobs_backend`：admin 权限、指定 draft 读取、dirty patch、409 CAS、结构化 422、seed 不变、旧 YAML GET 补齐和新 draft 显式持久化。
- `tests.test_document_ir_word_renderer_layout`：正式三字体的正文/页眉/页脚 OOXML 四槽位，以及部分旧单字体继承；显式空字符串目前只定位到 helper 断言。三字体、旧单字体和显式空值的完整四槽位行为仍为要求，不能以 helper 覆盖冒充全部 DOCX 回归。
- `tests.test_template_layout_config_schema`：legacy YAML 加载、旧字段补齐及显式空值保持。语言 override 不改写显式新字体仍为要求；本次未定位到直接专项回归，不能由术语加载测试或 schema 测试推断已覆盖。
- `tests.test_document_ir_word_renderer_layout`：正文、页眉、页脚、装饰块和模板既有页码域的 OOXML 字体槽位。
- 持久化测试：create-only 冲突、整数序列单调、DB 失败清理 staging/目标目录。
- bundled seed 测试：锁定 v1 固定 SHA-256 和旧字段兼容读取；严格校验 v2 显式三类字体；用 fake-MySQL adapter 覆盖“已有 v1 默认不迁移”和“空库默认 v2”。
- set-default 测试：目标资源缺失、哈希变化或事务失败保留原指针。真实 MySQL 并发测试覆盖已有指针和首次插入，只提交胜出指针和审计。发布回滚演练先恢复默认指针，再切换旧代码。
- 配置 API/schema 变化后运行前端 unit/build；smoke mock 至少验证三种字体标签可见。
- `tests.test_template_seed_history`：真实读取/版本服务、临时自有资源和最小内存仓储端口，覆盖登记幂等与默认保留、内置冲突、元数据/关闭状态、上传 draft 排除、历史补全、登记路径优先/丢失和去重/legacy。该证据只保护服务层与文件快照合同，不推断真实 MySQL 并发或 Word 外观结论；具体运行范围遵守当前用户授权。

- `tests.test_template_package_validator`、`tests.test_template_seed_history`：校验实际模板包、YAML 缺失和 Logo 语言覆盖的前置拒绝、草稿发布 CAS 和 seed 历史。
- `tests.test_job_render_resources`：校验文件、payload、并发物化、部门规则、旧任务和同次发布证明。
- `tests.test_template_config_consumption`：检查完整 editor 字段集合，逐叶变异 OOXML。
- `python scripts/ops/check_release.py`：检查内置默认绑定、联合预检、消费覆盖和装饰合同。

### 7. Wrong vs Correct

绑定新任务前检查目标版本登记的 YAML 和有效页眉配置。模板目录元数据和渲染器默认版式无法替代版本绑定。历史内部专用版本在准入时返回 `legacy_internal_only`，避免延迟到正式发布时才返回来源不可用。

#### Wrong

```python
font = western_font_name or font_name
run_fonts.set(qn("w:ascii"), font)
```

显式空字符串会错误回退，且 renderer 重新拥有了字段映射。

#### Correct

```python
apply_run_fonts(
    run,
    font_name=font_name,
    western_font_name=western_font_name,
    complex_script_font_name=complex_script_font_name,
)
```

缺失与显式空值语义分开，结构、归一化和槽位写入各有唯一 owner。

#### 历史列表的错误与正确路径选择

已有 record 时，直接取目录首个 DOCX 会让同版残留文件遮蔽已登记文件。

```python
# 错误：已有 record 仍只按目录排序取文件。
template_path = next(iter(sorted(version_dir.glob("*.docx"))))

# 正确：已有 record 的路径选择复用 payload owner，文件不存在也不换件。
template_path = self._template_version_path(template, version, record.payload)
```
