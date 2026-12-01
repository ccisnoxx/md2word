# Word 生成规则

## 1. 适用范围与权威边界

本文是当前正式 MinerU → DocumentIR → Word 输出行为的唯一权威规范。正式本地适配入口是
`scripts/dev/formal_mineru_conversion.py::run_conversion`，实际执行函数是同文件的
`::convert_formal_mineru_package`；线上入口由
`app/domains/document_jobs/execution.py::DocumentJobExecutionService` 调用
`app/services/document_ir/mineru_converter.py::MinerUToDocumentIRService`，再由其持有的
`app/domains/document_jobs/render_execution.py::WordRenderExecution` 调用
`app/services/renderer/word_renderer.py::DocumentIRWordRenderer` 生成 DOCX。

`full.md` 不属于正式输入；正式链路只从 MinerU content list JSON 构造 DocumentIR。旧
`app/conversion/runtime/*` 的编排、页面 renderer 和 Word writer 不是并列真相源，也不能用其
characterization tests 证明正式链路已实现某条规则。正式 renderer 当前复用的共享纯规则以及
`app/conversion/runtime/table_html_parser.py` 仍是实际代码依赖；其行为只有经过正式
`MinerUToDocumentIRService → DocumentIRWordRenderer` 测试后，才能成为本文的自动化证据。

模板 API、schema、版本和发布合同由 [模板布局配置合同](./template-layout-configuration.md) 管理；
本文只规定模板配置与源版式进入 Word 输出时的优先级和结果。通用测试纪律由
[质量指南](./quality-guidelines.md) 管理，本文补充 Word 专项回归门禁。

### 规则状态

| 状态 | 含义 |
|---|---|
| `enforced-tested` | 当前正式代码存在，且有正式链路自动测试直接证明该输出合同。 |
| `enforced-sample` | 当前正式代码存在，且有当前真样本或人工验收证据；不代表已自动化。 |
| `implemented-gap` | 当前正式代码已实现部分或全部行为，但缺直接测试、长期样本或存在已确认边界缺口。 |
| `planned` | 是明确的目标合同，但当前正式代码尚未满足，或产品意图仍需在后续任务裁决。 |
| `historical` | 仅记录旧 runtime 或历史版本行为，不约束当前正式输出。 |
| `superseded` | 已被本文另一条正式规则明确取代。 |

状态按当前可证明的最低层级填写；“测试文件存在”不等于真样本已回归，“历史验收通过”不等于
当前 commit 仍通过。规则 ID 按行为域固定，不按 PDF 型号新增特例。

## 2. 正式链路与输入

### PIPE-001 正式转换链路唯一性

- 状态：`enforced-tested`
- 输入信号：本地 MinerU 目录/ZIP，或线上任务已下载的 MinerU 结果 ZIP。
- 正式 owner：`scripts/dev/formal_mineru_conversion.py::run_conversion`、`::convert_formal_mineru_package`；`app/domains/document_jobs/execution.py::DocumentJobExecutionService._convert_and_save_document_ir`；`app/domains/document_jobs/render_execution.py::WordRenderExecution.render_and_save_word`（由 `DocumentJobExecutionService.rendering` 持有）。
- 预期输出：先由 `MinerUToDocumentIRService.convert_zip()` 生成并持久化 DocumentIR，再由 `DocumentIRWordRenderer.render_to_result()` 一次生成 DOCX 和完整 `WordRenderResult`；线上 Worker 与本地 adapter 均须将该结果通过 `render_result=` 传给 `build_renderer_evidence`，保留内容合同版本、公式来源覆盖和执行 trace，不得仅抽取公式/图片报告误入历史聚合路径（旧 `render_to_bytes()` 保持 bytes 兼容）；所有正式修复都落在该链路的唯一 owner。
- 冲突/例外：调试脚本可以包装正式 adapter，但不得切换到旧 runtime；`document-ir/v1` 的 renderer 顺序回退仍属于正式 renderer 内部兼容路径。
- 资产消费：本地 adapter 与 Worker 均须消费 converter 返回的普通图片、表格参考图和派生占位图三类资产；不能仅接 `image_assets` 而让已认证的表格来源在 writer 阶段丢失。统计字段 `image_assets` 仍保持普通图片计数语义。
- 禁止：直接用 `full.md` 生成正式 Word；在 CLI、任务 worker 或样本 runner 中复制转换/渲染规则；以旧 runtime 的输出替代正式结果。
- 自动验证：`tests.test_conversion_sandbox_dev_tools.LocalMinerUConversionCliTests.test_main_calls_formal_conversion_adapter`、`.test_formal_adapter_converts_minimal_mineru_package_to_openable_docx`；`tests.test_fastapi_jobs_backend.FastAPIJobsBackendTests.test_document_job_worker_saves_mineru_raw_ir_and_image_assets`。
- 样本证据：已提交 `ti-opamp-opa228-p1-smoke` 最小 MinerU 包可离线运行；只证明正式链路可运行和 DOCX 可打开，不证明复杂版式。
- 来源/取代：commit `32edca58` 的正式链路 parity 收敛；取代把 `app/conversion/runtime/*` 编排视为正式生成入口的历史描述。

### PIPE-002 DocumentIR v2 布局与 v1 顺序兼容

- 状态：`enforced-tested`
- 输入信号：`document-ir/v2` 且存在 pages/layout，或旧 `document-ir/v1`/缺少布局字段。
- 正式 owner：`app/services/renderer/layout_plan.py::build_layout_plan`、`::_build_legacy_plan`；`app/services/renderer/word_renderer.py::DocumentIRWordRenderer.render_to_bytes`。
- 预期输出：v2 使用分页、角色和分栏布局计划；v1 或无任何 layout 的 IR 以一个顺序页面渲染，内容不因缺少新字段而丢失。
- 冲突/例外：v2 只要存在 pages 且至少一个 block 有 layout 就不会整体回退；此时单个无法归属页面的 block 受 IR-003 缺口约束。
- 禁止：把 v1 兼容回退误称为旧 runtime；为某个样本静默切换两套 Word writer。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_keeps_v1_sequential_fallback`；`tests.test_document_ir_layout_contract.DocumentIRLayoutContractTests.test_v1_payload_defaults_layout_fields_to_empty`、`.test_v2_payload_round_trips_page_and_block_layout`。
- 样本证据：无直接真样本；当前证据为合成 IR。
- 来源/取代：commit `32edca58` 正式 renderer 合同；旧 runtime 的兼容行为不作为证据。

### INPUT-001 content_list_v2 优先且仅无 v2 时回退

- 状态：`enforced-tested`
- 输入信号：MinerU 包内一个或多个目录中的 `content_list_v2.json` / `*_content_list_v2.json` 及对应 legacy 候选；文件命名识别方式保持原合同。
- 正式 owner：`app/services/document_ir/mineru_package.py::find_content_list`、`::load_content_blocks`。
- 预期输出：所有候选的父目录必须唯一；在该结果根内优先 v2，仅无 v2 时选择 legacy；被选版本必须恰有一份。唯一 v2 允许忽略同根重复 legacy。支持顶层 list、`content_list` 字段和嵌套 page list。
- 失败合同：`find_content_list(package_root: Path) -> Path` 抛出 `MinerUPackageError`；缺失保留 `mineru_content_list_missing / missing_content_list`，多根为 `mineru_content_list_ambiguous / multiple_result_roots`，被选版本多份为同 code、`multiple_content_lists`。正式 converter 沿现有有界报告传播，不把绝对路径放入 code/reason。
- 冲突/例外：此规则不读取 `full.md`；legacy JSON 只是输入兼容，不等于切换旧 runtime。
- 禁止：多根或被选版本多份时按路径深度/名称静默择首；因 v2 JSON 或字段非法而偷偷改用 legacy；按绝对文件名或 PDF 型号硬编码选择。
- 自动验证：`tests.test_mineru_result_root_uniqueness` 直接覆盖单根版本选择、多根/所选版本重复、缺失与正式 converter 的坏 v2 不回退及脱敏报告；既有输入形态入口为 `tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_prefers_v2_content_and_keeps_legacy_only_fallback`、`.test_convert_zip_accepts_nested_v2_pages_and_rich_content_fields`。
- 样本证据：已提交 `ti-opamp-opa228-p1-smoke` 使用 `component_content_list_v2.json`；没有已提交的 v2/legacy 双份真包。
- 来源/取代：归档任务 `08-18-fix-mineru-first-page-layout`；取代 legacy-first 选择导致 CM4112 读取错误产物的历史行为；任务 `10-31-mineru-root-heading-minimal` 仅适配 `c9b1e6a9` 的唯一性策略，取代多根择首行为。

### INPUT-002 MinerU 包边界与显式失败

- 状态：`enforced-tested`（已接受依赖输入合同的本地集成验证，不代表线上/Word验收）。
- 输入信号：ZIP 条目、目录路径、选中 content list 原始 JSON、页面/bbox、资产及 HTML。
- 正式 owner：`app/services/document_ir/mineru_package.py` 拥有包路径/限额/精确资产寻址；`artifact_validator.py` 拥有原始结构/资产/HTML和 `mineru-artifact-validation/v1` 报告；converter 只消费已验证视图；本地 adapter 进入同一服务。
- 预期输出：全包展开前拒绝绝对/穿越/Windows路径、symlink/特殊条目、覆盖/祖先冲突及超限，按实际字节有界展开；选中JSON非法不得回退其它结果。必需图片真实解码且可被Word消费；安全解码通过而 python-docx 拒绝原字节的图片（含表格参考图）按 IMAGE-001 例外无损转 PNG 后再次校验，转换失败或超限仍按原 `invalid_image_asset` 失败；显式非法/非有限bbox在映射前失败。资产不按basename猜测，合法HTML保持原生表格。源包只读，失败带有界结构报告，不返回伪成功。整页降级（第三批 C1+C2，2026-11-02 用户批准 D2'）：带页码的 `invalid_table_html` 与 P0-4 回退失败的正文图片问题由 `complete_validation` 推迟为非中止 blocker；converter 以逻辑表格组试算求依赖闭包（组跨降级页则全组页降级，组含合并回执或页码未知则放弃），在降级页数满足 `PageDegradationPolicy`（默认不超过总页数一半，单页文档默认不降级，由 `PAGE_DEGRADATION_MAX_RATIO`、`PAGE_DEGRADATION_ALLOW_SINGLE_PAGE` 配置，验证与渲染阶段共用）、源 PDF 与 `PopplerPdfPageRasterizer` 可用且全部栅格成功时，把降级页全部块替换为提示段落 `第 N 页因{中文原因}无法转换，已按原 PDF 页面图像保留，本页不可编辑。`（中文原因由 `page_degradation.DEGRADED_REASON_LABELS` 映射，原因码只留在 `metadata.degraded_pages`） 与 144 DPI 整页图像块（`metadata.synthetic="degraded_page"`，资产 `origin=pdf_page_raster`），并写 `metadata.degraded_pages`；任务成功但质量 `blocked`、交付 `internal_draft`。任一前提不满足或已有其他中止错误时，所有推迟问题恢复中止并按原错误整体失败。渲染阶段（C3，2026-11-02 用户批准）：非翻译任务渲染失败且 P0-6 `failure_context.source_page_index` 非空、非基础设施/完整性/超时类错误时，Worker 用同一 `page_degradation.replace_degraded_pages` 降级该页及其表格依赖页（另移除被删表格的逻辑组、参考图与占位绑定并重新校验 IR），登记整页图像与新 IR 文件，以条件更新切换 `document_ir_file_id` 后重渲染；再次失败时基于最新 IR 继续降级另一页，最多 `RENDER_DEGRADATION_MAX_ATTEMPTS`（默认 5，0 表示关闭渲染阶段降级）轮（2026-11-02 用户批准）；记录 `trigger="render"`，来源对账输出 `render_degraded_page_count` 并计入 `base_quality` blocker。已降级页再失败、超阈值、超过重试上限或栅格失败均按当次错误整体失败。独占页面（2026-11-02 用户批准）：`replace_degraded_pages` 给提示和图像块写 `metadata.exclusive_page`、给图像块写 `metadata.notice_reserve_emu`（3 cm，随 IR 持久化）；`RenderPlan` 在这类页及其下一页开 `new_page` 分节并跳过语义分页，提示 `keep_with_next`，`image_evidence.image_available_height` 是写入与校验共用的可用高度；不新增操作类型，未知页占位不以独占页为锚点。历史 IR 没有这些字段，保持流式排版与原尺寸。已知限制：模板页眉页脚仍显示，页面用模板纸张，图像按正文区等比缩放。页面统计（2026-11-02 用户批准）：`integrity.build_page_counts` 是唯一计算点，按源 PDF 页统计，不是 Word 页；`source_page_count` = `document.pages` + 过滤页，等于 `converted_page_count` + `degraded_page_count` + `filtered_page_count`，`page_count_basis=content_blocks` 表示空白页可能未计入，只能当下限；经 `BaseQualityContribution.page_counts` 公开，旧结果不序列化。失败任务不提供成功页数，总页数经 `failure_diagnostic.source_page_count` 公开。展示与翻译（C4）：来源对账输出 `degraded_pages` 摘要（页码、`trigger`、原因码），`base_quality` 以受控模型写入 `BaseQualityContribution.degraded_pages`（仅非空时序列化），详情经 `quality_summary` 公开；异常中心收录有降级页的成功任务，类型 `page_degraded`、不可重试；翻译与复核单元提取跳过 `metadata.synthetic` 块（提示保持中文），译文 IR `translation.skipped_degraded_page_numbers` 记录跳过页。已知限制：翻译任务不做渲染阶段降级（源/译文复核单元须一致，翻译批次绑定源 IR），渲染失败仍整体失败。
- 表格占位失败定位：`prepare_placeholders` 保留真实失败来源片段的页索引，全局预算与源身份错误按文档范围；通过的 MinerU 验证报告不得遮蔽后续占位失败。事件白名单、来源枚举与 UI 规则由 [错误处理规范](./error-handling.md#表格占位失败诊断合同) 唯一拥有，本条不改变裁切、失败关闭或降级策略。
- 冲突/例外：目录输入由正式 adapter 物化成 ZIP 后进入同一服务；旧 runtime 的路径穿越 characterization test 不能证明这里已覆盖。
- 禁止：猜测邻近文件、静默返回空文档、以宽泛异常吞掉输入错误。
- 自动验证：`tests.test_mineru_artifact_validator` 的ZIP预检/碰撞/CRC/限额、路径歧义/穿越、Unicode/坏JSON、非有限bbox、坏图/不支持格式、Word拒绝格式的规范化（WebP/CMYK JPEG/无APP0 JPEG、确定性、透明度、DPI、缓存次数、失败回退）、`tests.test_image_pdf_fallback` 的源 PDF 回退（可回退分类、安全/超限不调用裁切、未确认坐标空间与无源 PDF 失败关闭、部分失败统一结算、eager 端到端）、raw/effective inventory与报告边界；`tests.test_image_normalization_pipeline` 覆盖正文图与表格占位参考图的端到端成功；`tests.test_degraded_page_display` 覆盖详情降级摘要、异常中心收录/筛选与翻译跳过合成块；`tests.test_render_page_degradation` 覆盖渲染失败降级、指针切换、多页降级、重试上限、超时不降级、表格计划失败降级与前提不满足；`tests.test_page_degradation` 覆盖表格/图片整页降级、依赖闭包、阈值与前提不满足的整体失败及 eager 端到端 blocked/internal_draft；converter/IR contract和正式adapter入口负例保持。
- 样本证据：RND-503依赖集成174项通过；component/direct/真实客户端以本轮validation分层记录，不借历史结果声称新样本通过。
- 来源/取代：已接受IR-201/IR-204最终17cde1f的有边界集成，见RND-503 dependency-integration记录；不由本条推导未接入的其它Worker事件/仓储能力。

普通直转的表格结构恢复覆盖坏表 HTML、非法合并格和空表占位失败。按可认证的原生表、片段参考图或源 PDF 裁图、原 PDF 整页依次保留内容。原始表片段和内容摘要照常保存。只有选定的结果通过来源和 Word 实物校验时，才将相应问题投影为警告。

- 同代基础质量贡献保存复核定位。现有 `GET /api/v1/document-jobs/{job_id}/quality` 的 `document_base` 生产者按需返回 `table_structure_reviews`，包含 `source_pointer`、一基 `page_number`（未知时为 null）、`reason`、`preserved_as`、`severity="warning"`、`manual_review_required=true`。旧结果无该字段。
- 整页回退允许此类表格的单页文档和超过常规降级比例的页面，继续核验跨页依赖、来源身份和资源硬上限。图像回退在 Word 标注不可编辑。没有可靠回退时使用带定位的失败，资产错绑、摘要不符及 Word 实物断言继续失败。
- 坏 HTML 的可确定闭合可继续保留可编辑单元格。不能可靠写成原生表时可以保存同一片段的已核验图像。禁止拿空白占位充当表格保留，或把质检实物不一致转成普通警告。
- 定向验收见 `tests/test_reviewable_table_structure_fallback.py`。覆盖三类警告的内部签发、实际下载和 Word 内容，以及无可靠回退、摘要不符和 Word 漏表负例。

### INPUT-003 最终宣传页保守过滤

- 状态：`enforced-tested`
- 输入信号：仅源文档最后一个物理页面，同时出现下载/关注等 CTA、图片/figure 资产，且没有长正文、表格、公式、列表、编号标题或题注等实质结构。
- 正式 owner：`app/conversion/docx_rules/mineru_content.py::find_final_promotional_page`；`app/services/document_ir/mineru_converter.py::MinerUToDocumentIRService._convert_blocks`。
- 预期输出：同时删除该页 blocks、DocumentIR page 和关联图片资产，并记录 `final_promotional_page_filtered:<page>`；条件不完整时保留页面。
- 冲突/例外：内容保真优先于清理；非末页或含实质结构的末页不得过滤。
- 禁止：按页数、短文本、图片存在或品牌固定语句单条件删除；删除非末页。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_shared_final_promotional_page_rule_is_conservative`、`.test_convert_zip_removes_final_promotional_page_blocks_pages_and_assets`、`.test_convert_zip_uses_physical_final_page_from_layout_metadata`、`.test_convert_zip_filters_final_promotional_page_without_layout_metadata`。
- 样本证据：SC2167 为 external historical evidence，不能作为当前可运行 fixture。
- 来源/取代：归档任务 `08-18-fix-layout-formula-image-caption/research/final-promotional-page-filter.md`；取代按模型/品牌写死尾页删除。

### INPUT-004 v2 富文本、列表换行与脚注归一化

- 状态：`enforced-tested`
- 输入信号：v2 `content` 节点、inline equation、显式 `list_items`、以列表标记起始的多行文本、目录点线和碎片化脚注。
- 正式 owner：`app/conversion/docx_rules/mineru_content.py` 的共享正文/列表选择器、消费者及 `join_text_fragments`、`split_multiline_list_items`、`split_toc_like_lines`、`merge_footnote_fragments`；`app/services/document_ir/mineru_converter.py` 负责接线。
- 预期输出：保留 inline equation 数学边界；多行列表拆成独立 item，未标记续行仍保留在同一 item；目录样式文本仅在足够高比例点线项时拆分；脚注按明确连续信号合并。`paragraph` 且 `role=body` 的正文按权威 text/runs 保留显式换行和连续空行，仍保持 paragraph 类型；数学源串内部的空白与 CRLF 原样保留，普通文本行尾 CRLF 归一为 LF。
- 页级脚注：MinerU v2 `page_footnote.content.page_footnote_content` 使用正文 runs 的校验与解析，按原页位置作为 body paragraph 一次写入。源类型、源指针、页号及 bbox 保留。空 runs、错误容器、非法 typed run 及无法消费的语义旁支仍失败关闭。页级脚注与页脚或表注分别消费。回归见 `tests.test_mineru_artifact_validator` 的页级脚注用例。
- 正文行结构 owner：`mineru_converter._text_for_block` 只对上述正文调用 `_raw_text(..., preserve_line_breaks=True)`；共享 `mineru_content.clean_text`、`clean_markdown_document`、`mineru_raw_text_preserving_lines` 的保留参数默认关闭，标题、页眉页脚、题注与表注不因此改变清洗语义。Word writer 的 `_apply_document_settings` 在正文存在显式换行时，为新件设置 `w:compat/w:doNotExpandShiftReturn=true`，使两端对齐段落的手动换行行不被拉满词距；保留其他兼容节点和原模板字节，不修改 normal alignment。该行为依据 [OOXML 官方定义](https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.wordprocessing.donotexpandshiftreturn?view=openxml-3.0.1)，仍需以真客户端验证显示。
- 列表项和注释账本由 MinerU 正式转换写入，生成和重读共用来源账本校验。字段、错误和兼容边界见[来源项账本合同](#来源项账本合同)。
- 冲突/例外：普通多行正文不拆列表；单行负温度或减号文本不得当作列表。
- 禁止：对所有换行统一空格化；只保留列表第一行；在普通正文全局执行无差别或破坏性的 TeX 清理。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_structures_v2_multiline_lists_and_preserves_math_sources`、`.test_convert_zip_accepts_nested_v2_pages_and_rich_content_fields`；`tests.test_parameter_paragraph_line_breaks` 覆盖字符串/runs 的 17 个实际 DOCX 换行、组间空行、4 个原生公式、普通正文与负温度不误分列表、权威空 runs 缺正文仍失败、兼容节点唯一性/顺序及模板字节保持。历史件恢复继续使用冻结计划与实际字节，不重算新 settings 策略。
- 样本证据：OPA228 最小 fixture 有列表，但 runner 尚未断言 manifest 的列表验收焦点。
- 来源/取代：归档任务 `08-18-fix-mineru-first-page-layout`；取代把列表换行全部压平的行为。

富文本 caption 的逻辑分组不由本规则的通用文本拍平函数推断，单独受 TEXT-004 约束。

### INPUT-005 空表续页占位符只按语义叶字段归一化

- 状态：`enforced-tested`
- 输入信号：MinerU table block 的 HTML、题注、脚注、明确正文叶字段，以及 `image_source.path="images/"`、`table_type`、`table_nest_level` 等结构元数据。
- 正式 owner：`app/services/document_ir/layout_signals.py::_is_mineru_empty_table_placeholder`、`::merge_table_placeholder_continuations`；保守判定复用 `app/conversion/docx_rules/mineru_content.py::is_empty_table_placeholder`。
- 预期输出：只有 HTML、题注、脚注和明确正文均为空，且资产标记满足既有空表证据的 table 才能在 source inventory 建立前并入上一真实表；通用 JSON 容器、schema 枚举、类型标签和资产路径不是正文证据。真实 HTML、题注、脚注或 `text`、`description` 等明确正文必须阻止合并。
- 冲突/例外：没有前置真实表的孤立空 table 不得静默删除；未被确定归一化的 table 继续由 IR-004/QUALITY-004 以 `source_ir_integrity:payload_missing:table` 失败关闭。
- 禁止：递归扫描整个 `content` 容器判断是否有正文；按 `simple_table`、任务 ID、页码或 PDF 型号写特例；放宽完整性门禁掩盖分类错误。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_merges_real_mineru_empty_table_continuations`、`.test_convert_zip_keeps_contentful_or_orphan_empty_tables_fail_closed`；nested 正例必须保留真实 MinerU v2 层级和结构元数据，负例必须证明明确正文及孤立空表不会被静默删除。
- 样本证据：线上任务 `docjob_cfcdfa737312` 的失败包为 external evidence，不提交用户原始 ZIP；2026-08-20 使用当前修复对该 ZIP 做只读临时回归，归一化后 420 个 source blocks、19 个 table、38 个图片资产且 blocker 为空，临时文件已删除；自动测试只保留脱敏最小结构。
- 来源/取代：任务 `08-20-fix-mineru-table-placeholder-regression`；补足只覆盖顶层简化字段、未覆盖 nested v2 结构元数据的历史测试缺口。

### INPUT-006 有完整合并证据的空正文保留为警告

- 状态：`enforced-tested`（本地验证，不代表线上任务已重试或部署验收）。
- 输入信号：MinerU 跨栏或跨页合并后，content list 的正文为空；同文档布局的原节点有 `lines_deleted=true`、`lines=[]`，`preproc_blocks` 仍保有原文。
- 正式 owner：`layout_signals.py::read_same_document_layout(content_list_path, *, policy)` 负责读取选中 content list 同目录、同文档且唯一的 layout/middle，`find_merged_paragraphs(payload)` 负责纯证明计算；`artifact_validator.py::MinerUArtifactValidator.validate(..., merged_paragraphs=...)` 核对实际消费正文；converter 只负责接线。
- 预期输出：按物理页、`index`、bbox 绑定合并前后节点，按 MinerU v3 的逐坐标截断规则把 PDF point 映射到 0..1000；原始 spans 的类型、文字、bbox 必须完整出现在同页或上一页的相邻接收正文中。接收段落经共享正文选择器投影后，除空白外必须与选中 content list 的完整接收正文一致，顺序及重复次数不可减少。源、目标身份在布局和 content list 中均须唯一。
- 报告合同：保留空源节点、原始 locator 和 raw/effective/IR 清单计数，不重新插入已合并正文；仅记录 `mineru_merged_paragraph_empty` warning、固定 `reason=merged_paragraph_residue`，validator 为 `mineru-artifact-validator/v4`。原文只在内存对账，不进入事件或安全报告。
- 基础质量消费：`document_jobs/base_quality.py::derive_base_quality` 明确接受 v3 与 v4 报告，两版沿用相同库存、完整性和风险分级合同；页级降级的 blocker 与合并正文的 warning 均须计入，不将已知 v4 当作证据缺失，也不自动接受未来未知版本。
- 错误矩阵：无布局、跨文档或多份布局无法唯一绑定、仅自带合并标记、原文/公式未完整保留、身份重复、坐标投影非有限，均不给豁免，继续以 `mineru_block_payload_invalid` / `missing_readable_payload` 失败；坏 runs、隐藏正文及其它输入错误仍由原校验阻断。页眉/页脚/页码既有空边缘规则不变。
- 正反例：`paragraph_content=[]` 且原文已完整转移、身份唯一时允许带警告转换；同样空节点只有 `lines_deleted=true`，或接收正文少了一次重复片段时必须失败。禁止仅按空字符串或删除标记放行，也禁止在 v2 失败后改读 legacy。
- 自动验证：`tests.test_mineru_artifact_validator` 的 `test_cross_column_merge_residue_preserves_text_once_and_source_inventory`、`test_cross_page_merge_residue_preserves_text_once_and_source_inventory` 验证可见文字只出现一次、行内公式与清单保留、DOCX 完整性及安全事件；`test_merge_residue_requires_bound_original_and_retained_selected_text`、`test_content_list_merge_flags_alone_cannot_exempt_missing_body`、`test_merge_residue_rejects_lost_repeated_text_and_reused_source_identity`、`test_merge_proof_is_bound_to_selected_document_and_unique_layout` 保护失败边界。
- 样本证据：2026-10-30 线上失败包的脱敏最小结构覆盖同页跨栏与跨页两种合并；原包的只读本地重放得到 142 个原始块、142 个有效块、2 个合并警告及 0 个 blocker，正式 renderer 生成 DOCX 且完整性阻断标记为空；不代表线上重试或 Word 人工验收，用户原始 ZIP 不进入仓库。上游依据为 [MinerU 3.4.4 段落合并实现](https://github.com/opendatalab/MinerU/blob/mineru-3.4.4-released/mineru/backend/pipeline/para_split.py) 与 [v2 坐标及正文投影](https://github.com/opendatalab/MinerU/blob/mineru-3.4.4-released/mineru/backend/vlm/vlm_middle_json_mkcontent.py)，仅参考行为，未复制上游代码。

## 3. DocumentIR、页面与正文流

### IR-001 DocumentIR 是内容与版式事实的正式边界

- 状态：`enforced-tested`
- 输入信号：MinerU block type、page index、bbox、角色、物理页尺寸、caption/footnote、图片资产和源顺序。
- 正式 owner：`app/services/document_ir/models.py::DocumentIR`、`::DocumentIRPage`、`::DocumentIRBlock`、`::DocumentIRBlockLayout`；`app/services/document_ir/mineru_converter.py::MinerUToDocumentIRService._convert_blocks`。
- 预期输出：v2 IR 分离 block 语义和 layout 信号，记录原始 `source_index`、缺失 layout/bbox 的 quality flag，并把不支持的正文类型显式降级为 paragraph。
- 冲突/例外：IR 记录源事实，不决定模板字体、Word 绝对纸张尺寸或实际分页结果。
- 禁止：把渲染决策写回 MinerU 原始 JSON；在 renderer 重新猜另一套 block type；丢弃未知正文而不留标记。
- 自动验证：`tests.test_document_ir_layout_contract.DocumentIRLayoutContractTests.test_v2_payload_round_trips_page_and_block_layout`；`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_outputs_v2_pages_layout_roles_and_annotations`、`.test_convert_zip_records_missing_layout_source_and_bbox`。
- 样本证据：线上合成任务测试持久化 raw IR 和图片资产；没有当前复杂真样本 IR 基线。
- 来源/取代：commit `32edca58` 的正式 IR 收敛。

### IR-002 页面尺寸与 bbox 使用同一 MinerU 坐标系

- 状态：`enforced-tested`
- 输入信号：layout/middle JSON 的物理页宽高与 `_version_name`，以及该页 block bbox 范围。
- 正式 owner：`app/services/document_ir/layout_signals.py::build_pages`（坐标空间识别与页几何）、`::pdf_point_bbox`（唯一 PDF 点换算）。
- 预期输出：MinerU content list bbox 为按页宽、页高分别归一到 0–1000 的坐标（3.1.8/3.4.0/3.4.4 已用源 PDF 核实，见归档任务 `11-02-bbox-coordinate-audit`）。物理尺寸有效、版本 ≥ 3.1 且该页 bbox 全在 [0, 1000] 时，页面 `width/height` 为 1000×1000（bbox 所在空间），metadata 记 `bbox_coordinate_space=mineru_normalized_1000`，方向由物理页尺寸确定；IR 中 bbox 保持原值。其余情况沿用旧推导：以单一比例放大物理尺寸覆盖 bbox，无物理尺寸时用 bbox extent，方向由该宽高确定。版式计划的横竖版读取页方向事实（`LayoutPage.landscape`），不由宽 > 高推断。
- 冲突/例外：页几何用于相对布局与方向，不覆盖模板配置的 Word 绝对纸张尺寸。需要 PDF 点的消费方（源 PDF 裁切、复核位置投影）只经 `pdf_point_bbox`；无法确认坐标空间时返回 None 并失败关闭。无标记的已持久化旧 IR，其占位绑定解码沿用原始值校验以保持可读。
- 禁止：用 bbox 极值推断归一化页面的尺寸或方向；把原始 bbox 直接当 PDF 点使用或与 PDF point 直接比较；改写 IR/来源账本中的原始 bbox；由某个宽表单独强制横向。
- 自动验证：`tests.test_bbox_coordinate_space`（归一化识别与回退、换算、横版 section、缺 HTML 表格按 PDF 点裁切、复核投影）；`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_scales_physical_page_size_uniformly_to_cover_bbox`、`.test_convert_zip_uses_physical_final_page_from_layout_metadata`（旧推导路径）。
- 样本证据：本地 6 份 MinerU 样本均识别为 1000×1000 并保持方向；OPA228_P1 chart/table 经换算裁切与源对象一致（2026-11-02 目视）。CM4112 为 external negative evidence：旧实现曾把 A4 portrait 误判为 landscape，现由物理页尺寸定方向。
- 来源/取代：归档任务 `08-18-fix-mineru-first-page-layout`；2026-11-02 任务 `11-02-bbox-normalized-coords` 以源 PDF 证据取代“bbox 与物理页同比例、只允许单一比例缩放”的前提。

### IR-003 v2 block 不得因缺少页索引而静默丢失

- 状态：`enforced-tested`
- 输入信号：v2 IR 已有 pages/部分 layout，但某个可见 block 的 `layout.page_index` 与 `block.page_index` 均为 `None`。
- 正式 owner：布局归属由 `app/services/renderer/layout_plan.py::build_layout_plan` 负责；期望/实际对账和阻断由 `app/services/renderer/render_evidence.py::build_renderer_evidence`、`app/services/renderer/render_evidence_validation.py::ensure_renderer_integrity` 负责。
- 预期输出：可见 block 无法进入 layout 时记录 expected/actual/差值和稳定 `ir_layout_integrity:missing_blocks`，正式本地与线上边界在发布 DOCX 前失败关闭，不能让可见内容无声消失。
- 冲突/例外：整个文档无 layout 时按 PIPE-002 顺序回退；不能把单个 block 的缺页索引等同于全局无 layout。
- 禁止：继续用 `sorted(index for index in page_indices if index is not None)` 后忽略未归页 block；猜测任意页面而不留证据。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_renderer_evidence_blocks_missing_layout_drawing_and_table`；本地/线上阻断见 QUALITY-004。
- 样本证据：当前证据为合成 IR；尚无 committed 真样本专门构造缺页索引。
- 来源/取代：当前正式代码审计发现；不是 legacy 待迁移项。

### IR-004 v2 声明结构必须携带源清单并完成映射对账

- 状态：`enforced-tested`
- 输入信号：完成末页过滤、题注重关联和续表归一化后的 MinerU v2 blocks，及 converter 生成的主 DocumentIR blocks/assets。
- 正式 owner：`app/services/document_ir/mineru_converter.py::MinerUToDocumentIRService._convert_blocks`；完整性证据与阻断由 `app/services/document_ir/integrity.py` 唯一负责。
- 预期输出：DocumentIR metadata 记录归一化后的 source block 总数和按 source type 计数；每个主 block 通过既有 `metadata.source_type` 对账。`chart/image/figure` 必须生成带有效 `asset_ref` 的 `image`，table/formula/heading/list 必须生成对应显式类型和必要 payload；确定性缺失以稳定 flag 失败关闭。
- 图表分类例外：`MinerUArtifactValidator` 仅在 v2 表格同块题注明确标识唯一编号图、原 HTML 可解析、页与 bbox 可核对、唯一显式 `image_source.path` 已通过资产及 Word 兼容校验时采用图片映射。表题、HTML 表头或其他题注冲突继续走原表格合同。原始 `source_type=table` 仍进入源清单，有效图片退出逻辑表归组。主块的 `mineru_table_figure` 绑定来源定位、v2 指纹、原图题与图片摘要，`validate_table_figure_bindings` 重读核对原始表检查、题注及资产。
- 冲突/例外：旧 IR 没有 source inventory 时跳过无法证明的 source→IR 对账，但仍执行 IR→layout/DOCX 对账；table context 等合成辅助 block 不计为主 block；整页降级的合成块（`metadata.synthetic`）不计为主 block，`metadata.degraded_pages` 记录的移除源块数量与类型计数加回对账，输出 `degraded_source_block_count`；不新增第二套 MinerU JSON parser。
- 禁止：把 `chart` 降级为 paragraph；只记录 `unsupported_block_type` 后继续成功；用媒体文件数替代一个 image block 对应一个 drawing 的合同。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_maps_nested_v2_chart_to_image_and_records_source_inventory`、`.test_convert_zip_fails_closed_when_declared_formula_payload_is_missing`；`tests.test_document_ir_layout_contract.DocumentIRLayoutContractTests.test_v1_payload_defaults_layout_fields_to_empty`。
- 样本证据：CM4112 当前 external 样本对账为 196 个归一化 source blocks，其中 38 chart + 15 image → 53 image blocks/assets；最终 DOCX 为 53 drawings，阻断标记为空。完整记录见本任务 `research/cm4112-validation.md`。
- 来源/取代：任务 `08-18-fix-formal-word-structural-regressions`；补足 IR-001 与 IMAGE-001 未覆盖的跨边界完整性合同。

### 来源项账本合同

1. **触发范围。** 正式 MinerU 转换记录主列表项及 `captions`、`footnotes`。表格单元格由现有表格证据负责，正文及标题继续按原规则。整页降级只从账本范围移除已认证替换的块，保留页继续对账。
2. **入口。** `app/services/document_ir/source_item_ledger.py` 的 `build_list_item_ledger`、`build_annotation_ledger` 使用源结构投影写摘要。`validate_source_item_ledgers(document)` 在 IR 读写和回填边界校验。持久化重读结合原 IR 与 DOCX 字节绑定复算质量证据。
3. **持久化字段。** 新件的 `metadata.source_item_ledger_scope` 声明 `source-item-ledger-scope/v1` 和有注释的块 ID。主列表块的 `list-item-ledger/v2` 记录 `source_index`、`source_sha256`、`empty`、`output_index`、`normalized_sha256` 和有序 `sequence_sha256`。legacy 展开用左闭右开区间和有序摘要数组。注释块的 `annotation-ledger/v1` 记录来源块、字段、源下标和摘要、目标下标和摘要。账本不存正文副本。旧 v1 只对数，无账本旧件保持原序列化及渲染证据。
4. **错误矩阵。** 列表项数变化报 `source_ir_integrity:list_item_count_mismatch`。列表位置、顺序或摘要不符报 `source_ir_integrity:list_item_ledger_mismatch`。注释位置、顺序、摘要或必须存在的账本不符报 `source_ir_integrity:annotation_ledger_mismatch`。可信冻结值恢复后重新通过对账时登记 `source_ir_integrity:ledger_recovered` warning。参数列 `row_ambiguous` 沿表格 warning 路径处理。
5. **位置示例。** 两条同文脚注各有源下标及目标下标，新 direct 件逐项渲染并取证。同一脚注的富文本 runs 仍按明确的连续关系拼接，显式分列的字符串槽分别保留。正文块的附注也按位置写入 Word。正文完全派生自该题注时按别名只写一次，显式独立正文即使同文也保留。表前条件等已核验的角色转换沿原规则登记。删除第二条同文脚注、换位不同项，或连同数组删除新件必需的账本均失败。
6. **回归。** `tests.test_document_ir_layout_contract` 检查新旧对账和历史 JSON 形状。`tests.test_mineru_artifact_validator` 检查空项、legacy 展开与可信恢复。`tests.test_document_ir_mineru_converter_layout` 和 `tests.test_formal_mineru_render_evidence` 覆盖题注绑定、同文注释的 Word 输出及持久化重读。
7. **摘要来源。** 从权威源项或已核验的译文预先冻结摘要，随后用实际 IR 字段核对。不能从待检查的结果回写预期值来消除不一致。[翻译侧合同](./translation-integrity-validator.md#题注脚注的翻译与审核)

### PAGE-001 模板绝对页面设置与源方向分工

- 状态：`implemented-gap`
- 输入信号：模板 page setup（纸张宽高、边距、装订线）和 DocumentIR page 宽高方向。
- 正式 owner：`app/services/renderer/page_layout_renderer.py::_apply_page_setup`、`::_apply_page_setup_to_section`、`::_configure_layout_page_section`；源页方向判定为 `app/services/renderer/layout_plan.py::_page_is_landscape`。
- 预期输出：显式 layout config 决定 Word 的绝对纸张尺寸和边距；源页只决定 portrait/landscape。宽表本身不改变方向；优先消费源页 `metadata.orientation`，未声明时才比较宽高。归一化 `1000×1000` 页的方向仍由物理页事实提供，见 IR-002。
- 冲突/例外：v2 没有显式 page size 时当前使用 A4，可能覆盖 DOCX 模板自身的非 A4 尺寸；这是未裁决缺口。方向变化按 PAGE-002 分节。
- 禁止：用 MinerU/PDF 物理数值直接重写 Word 纸张；见到宽表就横向；忽略显式源页方向。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_uses_configured_page_size_and_header_bold_flag`、`.test_render_to_bytes_preserves_portrait_section_for_wide_table_page`、`.test_render_to_bytes_keeps_source_landscape_page_landscape`。
- 样本证据：OPA228 P7 manifest 声明宽表焦点，但当前没有正式当前版本的实际转换证明。
- 来源/取代：commit `32edca58` parity 审计和归档任务 `08-18-fix-mineru-first-page-layout`。

### PAGE-002 仅方向变化创建新页分节

- 状态：`enforced-tested`
- 输入信号：相邻 LayoutPage 的 portrait/landscape 状态不同。
- 正式 owner：`app/services/renderer/word_renderer.py::DocumentIRWordRenderer.render_to_bytes`；`app/services/renderer/page_layout_renderer.py::_configure_layout_page_section`。
- 预期输出：方向变化时创建 `WD_SECTION_START.NEW_PAGE` 并应用目标方向；相同方向不因源物理页边界自动新建页面节。
- 冲突/例外：双栏区域内部使用 continuous section，由 COL-002 约束；语义分页由 FLOW-002 单独触发。
- 禁止：每个 MinerU page 都新增 `NEW_PAGE`；用 break-only 段落模拟方向节。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_starts_new_section_when_page_orientation_changes`、`.test_render_to_bytes_does_not_force_break_between_same_orientation_source_pages`。
- 样本证据：CM4112 为 external evidence；没有 committed 纵横向混合真样本。
- 来源/取代：commit `5d4a02d7` 删除逐源页硬分页；commit `674ce937` 保留方向分节。

### FLOW-001 同方向源页自然流动

- 状态：`enforced-tested`
- 输入信号：相邻源页方向相同，且下一页首内容不满足 FLOW-002 的语义起页信号。
- 正式 owner：`app/services/renderer/word_renderer.py::DocumentIRWordRenderer.render_to_bytes`、`::_dispatch_operation`。
- 预期输出：不插入 `document.add_page_break()`、`w:br type="page"` 或只含分页符的空段落，让 Word 按内容自然分页。
- 冲突/例外：FLOW-002 精确的页顶内容组可在真实内容段落设置 `pageBreakBefore`；方向变化按 PAGE-002。
- 禁止：恢复“每个 PDF 页一个 Word 硬分页”；以空段落承载分页；为修某个标题破坏长表自然跨页。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_does_not_force_break_between_same_orientation_source_pages`、`.test_render_to_bytes_anchors_semantic_page_breaks_to_real_content`。
- 样本证据：SC2167 为 external historical evidence，曾验证无 blank body pages；当前版本没有 committed 视觉基线。
- 来源/取代：commit `5d4a02d7`；取代旧逐物理页分页行为。

### FLOW-002 页顶标题与独立表格组语义起页

- 状态：`implemented-gap`
- 输入信号：非首 LayoutPage 的第一个可见 body block 是 heading、带 caption 的 table，或 `table_context` paragraph。
- 正式 owner：`app/services/renderer/render_plan.py::semantic_page_break_block_id` 冻结起页目标；`app/services/renderer/word_renderer.py::_render_block` 与 `app/services/renderer/table_renderer.py::_render_table_captions` 执行真实内容段落上的分页。
- 预期输出：把 `pageBreakBefore` 放在标题段落、表格组首个 caption 或 context 真实内容段落上；普通段落和无 caption table 不强制起页。
- 冲突/例外：优先于 FLOW-001，但只对精确页顶内容组生效；不得创建独立 break-only paragraph。COL-002 的完整文字流合并后，按实际调度首块重新判定起页，不能沿用几何首个右栏标题而把分页插进左右栏之间。其他页面保留原分区规则，未由本次纯文本页修复宣称覆盖所有混合区域组合。**仅适用于 `legacy_source_layout/v1`**；新任务默认的单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）不因源 PDF 页顶位置触发语义分页，见 `LAYOUT-SINGLE-001`。
- 禁止：按标题文字（如“工作原理”）或型号硬编码；所有 heading 无条件分页；在表格本体前额外插入空页。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_anchors_semantic_page_breaks_to_real_content`；`tests.test_two_column_reading_order` 的非首页左栏首块为标题/正文、几何首块为右栏标题的实际 XML 分页目标反例。
- 样本证据：CM4112“工作原理”和表格组是 external negative/acceptance evidence；未提交当前回归 fixture，且最新整本文档仍有页数增长风险。
- 来源/取代：归档任务 `08-18-fix-mineru-first-page-layout`；补充 FLOW-001 而非恢复逐页硬分页。

### FLOW-003 内容组保持与表格跨页

- 状态：`implemented-gap`
- 输入信号：heading、表题/表格/表注、长表行和连续表格 placeholder。
- 正式 owner：`app/services/renderer/word_renderer.py::_render_block`；`app/services/renderer/table_renderer.py::_render_table_captions`、`::_configure_data_table_rows`；`app/services/document_ir/layout_signals.py::merge_table_placeholder_continuations`。
- 预期输出：heading/table caption 使用 `keep_with_next`；表头可重复，表格行使用 `cantSplit`；空 table placeholder 只并入前一真实表格，不另渲染重复空表。
- 数字复合表号的续表归组：`logical_table_group.is_compound_table_continuation(primary, following)` 供源归组和 `logical_table_plan` 共用。两段须各有唯一明确的 `数字-数字` 表号，完整编号相同，后段末尾有括号内的 `continued`、`续` 或 `续表`，后段题注正文须为空或与首段一致。源归组继续核验相邻页、正文边界、几何、列数和表头签名；布局兼容时渲染为一张原生表。编号不同、正文冲突、缺续表标记或多重编号时保守分表。该判定不参与 FIELD-002 的 `SEQ` 或 `REF` 生成。
- 跨页表头去重仍须原生表头签名和续段提示通过核对。缺少可信 `<th>` 时保留源行。空片段归组收据只证明位置关系，未证明上游主片包含次页数据时继续执行 TABLE-004 的占位和阻断。
- 上游预合并须核对同包 v2 与唯一同文档版面的前后处理节点、次片表体的 `lines_deleted=true`、明确续表题注及唯一的有序行覆盖。上游省略共享前缀时须核实其表头身份，采用显式连续 `<th>` 或已绑定源 PDF 的 `TableHeaderReview`。源片段的 `upstream_coverage` 记录主片内半开区间 `[row_start, row_end)`，绑定包、内容列表、版面及片段身份。Grid 保留原始空片和该绑定，Word 的 `upstream_covered_rows` 指向主表实物中的对应行，空片新增输出行数为零。在 `single_column_flow/v1` 启用灵活证明（`mineru-premerged-table-coverage/v2`）时，允许同文档多页连续链、省略续表题注、源表含 `rowspan > 1`、`<td>` 重复表头、内联 `$...$` 公式包装差异及跨页边界行单元格无损拼接（记录 `boundary_merged=true`），仍严格要求同包 `lines_deleted=true` 与唯一有序行覆盖；历史 `v1` 契约保持不变。归属证据不足仍触发 `table_fragment_missing`。历史序列的可选字段缺省时沿用原证据。
- 冲突/例外：`DocumentIRBlockLayout.continuation_heights` 当前只写入、没有 renderer 消费者，不能声称续页高度已参与 Word 排版；Word 最终分页仍由客户端决定。
- 禁止：把整张长表放进不可跨页容器；因 placeholder 创建第二张空表；把“有 continuation 元数据”写成“已验证不挤压”。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_merges_table_placeholder_continuation_and_landscape_orientation`、`.test_convert_zip_merges_real_mineru_empty_table_continuations`、`.test_compound_table_continuation_reconciles_source_grid_plan_and_word`；`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_preserves_html_table_spans_and_annotations`。
- 样本证据：SC2167、CM4112 第 3/4 页表格均为 external evidence；没有自动排版后的表格挤压/分页断言。
- 来源/取代：两个 08-18 归档任务；明确降级“续表已解决”的历史结论。

### IR-005 严格题注关系与原始证据

- 状态：`enforced-tested`；正式ZIP/OOXML和定向证据仅证明结构与内容，未代表Word视觉。

- caption 统一由 document_ir/caption_reconciler.py 负责逻辑分组、可靠换行拆分、严格编号和关系回执；converter 只消费最终结果，禁止再递归读回旧 nested 字段。
- 自动修复限同页、原源索引连续、同对象族、标签一致、编号唯一连续、数量相等及原分布失衡；image/chart/figure 与 table 分族，已有一对象一题注保持。
- flat rich nodes 仍是一个逻辑题注，仅完整标签/编号起始的可靠显式换行或既有逻辑组可以拆分；无边界连写图5/6不猜拆。原始值/runs/locator 保留在专用 metadata，不使用可见 caption 别名。
- 独立 paragraph 不搬移或复制可见文本，仅在唯一相容对象、同页直接邻接和有效 bbox 下建立 evidence-only；歧义记录 caption_binding_uncertain，普通无候选对象不全局误报。
- 表题/条件保持 TABLE-002 的唯一 classifier，明确边界分别处理，混合边界不明保留原 annotation 并标不确定；合法 HTML 继续原生表格。
- 原始证据只由主源块保存，table_context 派生块不复制；renderer 摘要不包含原文。拟自动修复必须守恒且唯一消费，损坏按 QUALITY-004 失败关闭，普通 uncertainty 不升级 fatal。最终可见caption列表也纳入守恒门禁；重复条件保留出现次数，重复编号表题保持原annotation并uncertain，防止下游既有去重静默丢次。范围/共享标签续号不按首号绑定。
- 自动验证：`tests.test_caption_reconciler`、converter 的 nested/sequence/accepted redacted/table/paragraph/damage/legacy 联合测试、IR contract roundtrip 与 translation metadata 保真。真实Word/WPS和字段更新结果仍未验证；FIELD-002 的跳号限制不由本任务修复。

### 只读复核位置提示（现有题注事实）

- 范围：任务详情只读展示 main 已有题注歧义与已整理事实；不引入新的题注裁决、表图重叠检测或 annotation 翻译。
- owner：`app/domains/document_jobs/review_content.py::_block` 复用已选 IR 的主源块 `caption_reconciliation`；`uncertain` 投影为 `caption_binding_uncertain/warning`，`rebound` 为 `caption_reassociated/info`。派生 `source_block_id` 不重复报告，普通及未知状态不制造新提示；既有 table/块 flags 保留。
- 公开通道：复用 `GET /api/v1/document-jobs/{job_id}/review/blocks` 的既有 `source/content_snapshot/items/flags/source_spans/total/next_cursor`，不新增路由或 schema 字段。提示只含受控码/级别，中文建议由前端固定映射，不复制 originals、原始 metadata、自由 reasons、source_locator 或 HTML。
- 前端 owner：`documentJobsApi.listReviewBlocks`、`utils/format.ts` 的纯展示函数及 `JobDetailPage.vue`。源 PDF 页码使用 `source_page_index + 1`，未知明确未知，多 span 去重；不能将预览页或重新排版的 Word 页当作源页。
- 列表与数量：使用有界分页并显式加载下一页；`total` 为所有提示块数量，不能当作歧义数量。未读全时明确已加载/总位置数；仅信息提示不升级歧义警告，缺证据或读取错误不能显示为已无风险。
- 来源与生命周期：沿用原授权及 v2 来源选择，坏 v2 不回退；新响应须绑定当前 job/代数/IR/结果，分页保留同一 snapshot/source。任务切换、换代、结果变化、卸载或较新请求已开始时，旧响应及其 finally 不得覆写；来源冲突显示刷新入口，不拼接不同快照。
- 状态与动作：展示提示不写 `quality_flags/blocking_quality_flags`，不修改质量/正式审核/交付/发布状态。下载和发布继续消费服务器 `available_actions`；提示不阻断允许的下载，文案也不能承诺被服务器禁止的下载可用。不得从没有提示推导质量通过或发布资格。
- 历史兼容：不改 renderer metadata、evidence 比较键、`render_result`、receipt、冻结产物或历史请求幂等；不读取旧 `review_issues` 补造列表。
- 直接回归：`tests.test_document_job_review_hints` 和 `frontend/src/pages/documentJobReviewHints.test.ts`；执行状态以本任务 `implement.md` 和外置日志为准。此行为验证不代表浏览器视觉、真实数据库、部署或 Word 外观验收。

## 4. 分栏、文本、表格与图片

### COL-001 局部双栏检测

- 状态：`enforced-tested`
- 输入信号：同一页 body block 的 bbox、page width、显式 `column_hint`、实际纵向重叠和 wide block。
- 正式 owner：`app/services/renderer/layout_plan.py::_build_regions`、`::_detect_two_col_bands`、`::_detect_stable_two_col_bands`、`::_classify_body_block`。
- 预期输出：优先使用真实左右栏纵向重叠 band；只有没有真实 band 时才使用稳定非重叠提示；宽度至少页宽 60% 或显式 wide 的 block 保持单栏，局部单栏间隙不被吞入双栏。真实双栏流结束后、同侧且证据完整的正文尾部可并入前一双栏区域，直到 wide block、真实单栏间隙或新的左右正文流；严格图片对仍保持独立区域。
- 冲突/例外：严格成对图片行由 COL-003 例外渲染；缺页面宽度时不猜双栏。
- 禁止：整页只因出现左右 block 就全页双栏；把 wide 表格放入一栏；按固定 x 像素适配某型号。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_build_layout_plan_separates_decorations_and_two_column_regions`、`.test_build_layout_plan_prefers_column_hint_for_stable_non_overlapping_regions`、`.test_build_layout_plan_keeps_explicit_wide_blocks_out_of_stable_two_column_regions`、`.test_build_layout_plan_keeps_single_column_gap_between_real_two_column_bands`、`.test_layout_merges_single_side_tail_before_paired_images_into_one_column_flow`。
- 样本证据：OPA228 P1/P2 manifest 声明双栏焦点但当前 Golden 未实际运行；CM4112 当前 external 样本首页单侧栏尾已并入前一双栏区域，LibreOffice/WPS 均观察到概述与引脚图可见；客户端栏平衡仍归 QUALITY-003 人工判断。
- 来源/取代：归档任务 `08-18-fix-mineru-first-page-layout`；取代全页宽松双栏判定。**策略范围**：仅在 `legacy_source_layout/v1` 生效；新任务默认的单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）见 `LAYOUT-SINGLE-001`。

### LAYOUT-SINGLE-001 单栏策略族输出合同（`strict_single_column/v1` 与 `single_column_flow/v1`）

- 状态：`enforced-tested`（结构、内容、证据、OOXML 严格单栏不变量与端到端草稿/阻断门禁已自动验证；Word/WPS 真实样本视觉验收另行记录）。
- 输入信号：任务快照冻结的 `layout_strategy`（新任务默认由 `Settings.default_render_layout_strategy` 写入 `strict_single_column/v1`；兼容已冻结或显式指定的 `single_column_flow/v1` 与历史缺省 `legacy_source_layout/v1`；可通过环境变量 `DEFAULT_RENDER_LAYOUT_STRATEGY` 显式覆盖新建任务默认策略）。
- 正式 owner：策略定义与规划 `app/services/renderer/layout_plan.py`（`STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY`、`SINGLE_COLUMN_FAMILY_STRATEGIES`、`is_single_column_strategy`、`allows_compact_feature_two_col`）；计划冻结、封面识别、标题层级推断与单遍对象预检 `render_plan.py`、`render_preparation.py`；样式表同步 `text_renderer.py`、`word_renderer.py`；内容驱动列宽、合并几何容错与逐行跨页 `table_renderer.py`、`logical_table_plan.py`、`native_table_renderer.py`、`table_content_evidence.py`；单栏图片缩放 `image_evidence.py`、`image_renderer.py`；持久化重读、严格单栏 OOXML 校验与质量对账 `content_contract.py`、`render_evidence.py`、`render_evidence_validation.py`、`base_quality.py`。
- 预期输出：
  - **严格单栏默认与旧单栏策略分层**：单栏策略族（`is_single_column_strategy`）固定 `orientation="portrait"` 与显式 `columns=1`（写入 `<w:cols w:num="1"/>`，不继承双栏模板），跳过非必要的源页顶 `semantic_page_break` 与跨页合并残留的纯空段落（不输出多余空行），并由 `base_quality` 对账策略接管的 `layout_two_column_candidate:*` 提示：
    - `strict_single_column/v1`（新任务默认，`allows_compact_feature_two_col == False`）：**全文档严格单栏**，所有正文块与 `Features`/`Applications`/特性/应用 列表均按 `block.order` 顺序输出为普通单栏段落/列表，**绝不**规划 `two_col` 区域、连续双栏节或 `column_break`；`render_evidence.py` 与 `render_evidence_validation.py` 在渲染完成与持久化重读双边界执行 OOXML 硬校验，若 `word/document.xml` 任意 `w:sectPr/w:cols` 出现 `w:num > 1` 或出现 `w:br w:type="column"`，或 `RenderPlan` 包含双栏/断栏操作，立即以 `ir_docx_integrity:strict_single_column_violated` 失败关闭。
    - `single_column_flow/v1`（历史兼容/显式可选，`allows_compact_feature_two_col == True`）：保留既有“特征 / 应用 / Features / Applications / 主要性能 / 应用领域”等纯文本/列表双栏区局部原生双栏节行为（不等长栏尾延伸至下一 wide/表/图屏障，下方紧邻通栏图/表的新章节标题截断回单栏），保障历史产物重验与指纹兼容。
  - **表格可读性预算、单表横向单栏节、`TableLayoutPolicy` 冻结与列宽/字号驱动行高分页（P2-01/P2-02/P2-03）**：
    - 仅在 `strict_single_column/v1` 且任务快照冻结 `wide_table_landscape_enabled=True`（由 `RENDER_WIDE_TABLE_LANDSCAPE_ENABLED` 控制，默认开启）时，对 `columns >= 8` 的密集多列表调用 `table_renderer.estimate_table_min_readable_width_emu` 评估最小可读宽度：不超纵向单栏可用宽则保持纵向；超过纵向宽但仍在横向单栏可用宽内，或超过横向可用宽，则由 `render_plan.py` 仅为该表（表题、表体、占位/续表提示与表后附注共处一节）切入横向单栏节（`<w:cols w:num="1"/>` + `<w:pgSz w:orient="landscape"/>`），首块宽表原地设首节横向、末块宽表不追加尾节（零空白页），新节显式保持 `header/footer.is_linked_to_previous=True`，后续正文自动恢复纵向单栏；超过横向可用宽时采用最小字号与 `40 dxa` 窄边距，并记入非阻断警告 `table_wide_exceeds_landscape`（`single_column_flow/v1` 与 `legacy_source_layout/v1` 保持纯纵向/原规则不变）。
    - 单栏策略族由 `compute_table_layout_policy_dict` 统一计算并冻结 `TableLayoutPolicy` 至 `RenderPlanV2.table_units[].layout_policy`（`exclude_if=None`，历史缺字段产物零漂移），同步改写 `RenderDecisionV2.table_policy`，由 `native_table_renderer` 直接消费，并由 `table_content_evidence` / `content_contract` 对 `RenderPlanV2`、writer 与实际 DOCX `w:tblGrid/w:gridCol`、`w:tblHeader`、`w:cantSplit` 及表所属 `w:sectPr` 方向执行三方独立重算验真（不改动 `docx_quality["table_observations"]` 旧字典结构）。
    - 逐行 `row_cant_split` 由 `plan_row_cant_split_by_layout` 结合最终 `column_widths_emu`、`cell_margin_dxa`、`font_size_pt`、`line_spacing`、实际页面可用高度与当前待渲染文本（含译文）通过 `estimate_wrapped_line_count` 确定性估算：表头行恒为 `True`；普通行估算折行 `>= 6` 行或行高 `>= 35%` 页高（或 `>= 75%` 强制）放开 `False`；常规短 `rowspan > 1` 保持 `True`，极端逼近页高（`>= 65%` / `>= 75%`）放开 `False` 避免分页锁死。
    - 对可读 HTML 但仅含 `rowspan`/`colspan` 越界或冲突的表格，继续优先执行无损几何修复（`repair_table_grid_geometry`）并保留为可编辑原生 Word 表格，附加 `table_merge_geometry_repaired` 警告。
  - **单栏图片缩放 `v2`、组图长图注分页解耦与图片双层资源预算（P2-04/P2-05）**：
    - 单栏策略族新产物将 `image_layout_report["render_inputs"]["sizing_policy"]` 升级为 `"single_column_readable/v2"` 并冻结 `render_inputs["image_budget"] = {"max_group_bytes", "max_decoded_bytes"}`（`verify_image_report` 100% 兼容历史 `"single_column_readable/v1"` 与无 `sizing_policy` 产物）；单图宽度继续受控按 `min(available, natural_width, round(available * bbox_ratio * 1.15))` 缩放，图注预留高度改由 `estimate_caption_layout` 按冻结 `caption_style` 与真实栏宽估算（上限 `35%` 页高）。
    - 组图在写入前由 `group_caption_height_unfit` 检查每成员长图注折行（`>= 5` 行）、图注占比（`> 30%`）、整槽高度（`> 85%`）及图片压缩底线（`2.5 cm` 或 `45%` 宽比例高），超限确定性退回 `single_sequence`（原因码 `"caption_height_unfit"`）；单图多段长图注（`>= 6` 行或 `> 25%` 页高）保留图片段 `keep_with_next=True` 带住首条图注并释放后续图注间 `keep_with_next=False`，均由 `verify_image_report` 在 `v2` 下独立验真。
    - 统一不可变预算 `ImageResourceBudget`（`mineru_package.py`）覆盖双层防线：入库第一层（`artifact_validator.py`）在 `load()` 前先头检像素与硬解压炸弹红线（`> 89_478_485` 直接拒收），对合法超预算大图在 `DocumentIRAsset` 登记与计算 `checksum_sha256` 前确定性等比缩放并记录 `downscaled_from`（含源 `sha256`）及非阻断 warning `image_asset_downscaled`（坚守 `IMAGE-001`）；渲染第二层（`render_preparation.py` + `image_renderer.py` + `table_renderer.py` + `page_layout_renderer.py`）对超组字节/组解码预算的组图确定性降级 `single_sequence`（`"image_group_budget_exceeded"`）并流式逐图加载释放，对未缩放超预算单图抛受控 `ImageRenderError("image_budget_exceeded")`，整份 DOCX 累计嵌入媒体字节（含正文图、占位图、页眉 Logo）超 `docx_max_media_bytes` 时以 `DocumentIntegrityError`（`ir_docx_integrity:docx_media_budget_exceeded`）失败关闭。
  - **模板样式同步、封面语义、多级标题层级与三语词表外置**：单栏策略族在文档准备阶段将模板配置（如 `datasheet_template_v2.yaml`）同步写入 DOCX `styles.xml`（`Normal`、`Heading 1~3`、`TOC Heading` 字体/字号/段距/行距），“目录”/“Table of Contents”/“Содержание”/“Оглавление”标题使用 `TOC Heading` 样式避免更新目录自收录，寄存器枚举值误标标题降级为普通正文，占位与缺失提示 run 统一套用 `table_note` 字体样式；自动识别首页 `part_number` 与紧随短品类/副标题 `category`（排除长正文导语），在 `render_evidence` 同步扣减非大纲标题计数；当整篇 IR 标题全部塌缩为单一层级时，结合中文/点分编号规则、主章节白名单与百分位截断一维最小方差聚类确定性推断 `Heading 1~3` 层级并保持连续兄弟一致。上述特征/应用双栏标题、主章节标题、封面文档关键词、目录标题、图注/表题标签与正文引用排除词统一声明式外置于 `resources/layout_rules/datasheet_semantics.yaml`（`datasheet-semantics/v1`，含 `zh`/`en`/`ru` 三语），由 `app/services/renderer/datasheet_semantics.py` 严格校验、`re.escape` 安全编译并缓存，配置非法时显式抛 `ValueError` 失败关闭，且仅在单栏策略族与 `allow_inline_caption_split=True` 路径启用扩展词表。
  - **两阶段对象预检、动态有界写期兜底与失败表可编辑逐格转录（B2-06）**：直转与翻译模式在单栏策略族下统一启用对象级局部兜底，表格严格遵循阶梯：`native`（含单栏无损合并修复） → `reference_image` / `pdf_crop`（有可用源图维持原 `TABLE-004` 合同） → **`editable_transcript`**（无可用源图或渲染期可恢复降级，且 `extract_editable_table_transcript` 可提取出非空可读文本行，上限 200 行 / 16,000 字符，清洗非法 XML 字符与不安全标签，存于 `block.text` 并写入固定阻断提示段 + `|` 分隔逐行普通正文段落，支持 Word 一键“文本转换成表格”，保留原题注/附注） → `missing_notice`（空表/无可读文本）；缺图保持 `original → png → pdf_region_crop → missing_notice`。渲染期在 `render_degradation_max_attempts > 0` 且非 `legacy_value_column_replay` 时先执行阶段一单遍只读对象预检，逃逸对象进入阶段二动态有界兜底（`render_object_degradation_max_rounds` 默认 `32`、`render_degradation_time_budget_seconds` 默认 `120.0` 秒）。`editable_transcript` 与 `missing_notice` 均登记 `DocumentIRMetadata.missing_asset_notices` 与 `TableStructureReview`，在 `base_quality` 强制计入 `blocker_count`（`table_editable_transcript_fallback` / `table_missing_source_notice` / `image_missing_source_notice`），锁定 `quality_status="blocked"` 与 `delivery_status="internal_draft"`，允许下载草稿补修但禁止正式发布；`render_evidence_validation.py` 逐段核验提示与转录文本防篡改，未登记的内容丢失仍失败关闭。
- 历史兼容：`legacy_source_layout/v1` 省略 `layout_strategy`、`sizing_policy`、`image_budget`、`layout_policy`、`wide_table_landscape_enabled` 与空 `missing_asset_notices`；历史无 `layout_policy` 或使用 `"single_column_readable/v1"` 的持久化产物仍走各自原版本验真路径，保证历史 `plan_sha256`、`render_inputs_sha256` 与 `docx_quality["table_observations"]` 逐键兼容。
- 禁止：在 `strict_single_column/v1` 下生成任何 `w:cols w:num > 1` 或 `w:br w:type="column"`；在 `single_column_flow/v1` 或关闭 `RENDER_WIDE_TABLE_LANDSCAPE_ENABLED` 时对普通宽表切横向页；在渲染期篡改已登记图片字节绕过 `IMAGE-001` 校验和；不经计划/元数据登记静默省略图片或表格；允许带 `missing_notice` 或 `editable_transcript` 的草稿绕过 `blocked` 门禁正式发布；将转录正文写入 `metadata`/`quality_summary`/普通事件；在 `datasheet_semantics.yaml` 写入未经转义的任意可执行正则。
- 自动验证：`tests.test_single_column_flow_layout`、`tests.test_table_layout_policy_and_landscape`（P2-01/P2-02/P2-03 正反例、篡改拒收与历史兼容）、`tests.test_image_caption_and_budget`（P2-04/P2-05 长图注解耦、v1 兼容、入库缩放、硬炸弹前检、组级降级、流式加载与媒体总量上限）、`tests.test_table_editable_transcript_fallback`（B2-06 转换期/渲染期/翻译追溯/优先级阶梯/防篡改）、`tests.test_object_level_local_fallback`、`tests.test_multifragment_table_local_fallback`、`tests.test_render_preflight_and_allowlist` 与 `tests.test_datasheet_semantics_and_corpus_audit`。

### COL-002 Word 原生栏与阅读顺序

- 状态：`enforced-tested`
- 输入信号：layout plan 的 `two_col` region 及其 left/right blocks。
- 正式 owner：阅读顺序唯一实现 `app/services/renderer/layout_plan.py::split_two_col_blocks`（RenderPlan 与逻辑表格位置账共用，不得另建副本）；分栏写入 `page_layout_renderer.py::_set_section_columns`。 完整文字流由 `render_plan.py::_complete_two_column_text_region` 冻结调度，`layout_plan.py::complete_two_column_tails` 补全已证明连续的局部正文栏尾。
- 预期输出：通过 continuous section 的 `w:cols` 进入两栏，按左栏自上而下、column break、右栏自上而下渲染，再用 continuous section 恢复单栏；不使用布局表格承载普通双栏正文。新建多栏节时，若继承的栏间距缺失或为零，使用 `720` twips（0.5 英寸）；已有正间距原样保留，不修改发布模板字节。
- 完整文字流：页面已有双栏几何证据，正文仅含 heading/paragraph/formula、全部有明确左右栏提示，且原来源顺序恰为完整左栏后接完整右栏时，以一次原生双栏调度保留该来源读序；高度差和纵向空隙不得把右栏续句提前到左栏段首之前。空合并残留仍保留在库存与目标证据中。只合并本次调度，不更改原 LayoutPlan 区域或聚合统计，确保历史冻结 trace 与内容表物理顺序仍可恢复。
- 混排栏尾：未使用完整文字流合并时，仅把紧接既有双栏区的 one_col 前缀 paragraph 补回该栏流。必须与前区内直接来源前驱均为 paragraph，order 和 source_index 各连续，左右栏提示相同，bbox 有效，纵向间距和左起始边缘偏差均不超过两块较小高度的 1/4。遇到首个不满足块立即停止，混合尾区的剩余标题、图片和表格保留原分区。原 LayoutPlan 及聚合统计不变，只调整新件调度；图片 overlay 使用同一补全调度，不回读旧区域覆盖补全结果。
- 适用边界：缺宽度或无双栏几何证据、真实 wide 块、表格、图片、其他正文类型、缺少左右栏提示，以及来源栏位多次交替的页面，不做整页文字流合并；局部栏尾补全只按上述证据生效，真实单栏间隙、不确定图片组和其他区域继续保持既有合同。
- 冲突/例外：COL-003 的严格图片组使用无边框布局表格；continuous section 的实际栏平衡需要 Word/WPS 视觉验收。栏距不由 RenderPlan 指定：`w:space` 随模板 sectPr 继承，缺省按 720 twips；渲染器可用宽度与图片证据都读取实际值。LibreOffice 26.2.4.2 实测（2026-11-02）缺省与显式 720 排版一致、1440 按实际生效；Microsoft Word 未验证。
- 禁止：按全局 y 顺序交错左右栏；渲染完双栏后不恢复单栏；用 1×2 表格包装普通正文。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_uses_native_columns_for_v2_region`、`.test_render_to_bytes_prefers_column_hint_when_ordering_native_columns`、`.test_render_to_bytes_keeps_continuous_restore_when_wide_content_follows_columns`、`.test_render_plan_uses_the_shared_two_column_split`、`.test_native_column_order_matches_shared_split_for_hints_and_bbox_centers`、`.test_two_column_width_assumes_720_twips_when_template_omits_space`、`.test_native_columns_restore_spacing_from_single_column_template`；`tests.test_two_column_reading_order` 覆盖错开高度、跨栏/跨页空残留、适用边界、实际目标与冻结旧件恢复，另覆盖含窄表/图片的混排、混合尾区拆分、三个条目实际处于原生双栏右侧、十类不适用反例，以及严格/不确定图片报告和旧冻结 trace 不变。
- 样本证据：SC2167 为 external historical WPS/LibreOffice evidence；2026-10-30 实际数据手册以原任务 IR、发布模板和图片重放，线上关联任务 `docjob_95abeae54edb` 的实际新产物也经 WPS 全部 7 页逐页核对，覆盖栏间距、两页完整文字栏流与公式显示；第 6 页 Soft-start 的续句在同页右栏正确衔接。用户原始文件和预览仍为外部验收证据，不进入 committed fixture，也不代表其他客户端已验收。
- 来源/取代：commit `5d4a02d7` 与 `32edca58`；取代布局表格模拟普通栏。**策略范围**：仅适用于 `legacy_source_layout/v1`；新任务默认的单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）见 `LAYOUT-SINGLE-001`。

### COL-003 严格图片行与无边框布局表格

- 状态：`enforced-tested`（RND-503结构/内容与恢复本地验证通过；Word/部署预览尚待人工验收）。
- 输入信号：最终IR同页、源连续image run，具有有效有限bbox与页面尺寸；不跨正文/真实section，不猜caption归属。
- 正式owner：`app/services/renderer/layout_plan.py`拥有image-group/v1；image_renderer/word_renderer只消费其计划和单次有效输入。
- 预期输出：确认行用固定1×N无边框Word布局表格，每图inline且等比；各自caption/footnote在本cell完整独立渲染。共同纵向交集/max高≥0.80，高度比≥0.80，中心偏移/min高≤0.10，顶边偏移/页高≤0.015，相邻横向间隔/页宽≤0.08且不重叠；全部成立、源序与x序一致并无竞争才接受。连通分量须全组复核，不能传递猜配。
- 冲突/例外：替代旧COL-003的25%/75%制表位图片例外；普通正文COL-002继续原生栏。IR-204 uncertain/evidence-only竞争否决并排；正常多annotation不是拒绝理由；不确定按源序单图并标记。
- 禁止：全局bbox重排，复制/拆分或搬独立段落caption，仅凭marker/总数豁免数据表对账；布局表不能伪造数据表可编辑性。
- 自动/样本验证：可靠图5/6与24/25、单图/阈值/OOXML/历史恢复/冻结输入/B1有定向测试；全新critical复审另覆盖原生栏混合单图、全部报告键缺失、模板继承定位及真实旧产物兼容。各轮unit/component/direct/release/B1和LibreOffice辅助预览的准确结果见任务implementation-validation.md与post-implementation-review.md；Word/部署预览/Golden未验边界仍独立记录，不以本条代签。
- 来源/取代：2026-10-23用户接受的RND-503 v2；原制表位行为仍保留在旧测试/历史证据中，不再约束新图片writer。

### TEXT-001 原生标题语义与内容组保持

- 状态：`enforced-tested`
- 输入信号：MinerU 显式 heading 的可见文字与源层级、IR schema version、显式 IR heading、v1 heading-like paragraph、配置的 heading Word style 和层级。
- 正式 owner：源层级由 `app/services/document_ir/mineru_converter.py::_heading_level` 与 `app/conversion/docx_rules/text_semantics.py::infer_source_heading_level` 负责；输出由 `app/services/renderer/word_renderer.py::_render_block`、`app/services/renderer/text_renderer.py::_fill_heading_paragraph` 负责；旧三级兼容推断仍由 `text_semantics.py::infer_heading_level` 负责。
- 预期输出：显式 heading 使用 Word heading 样式并 `keep_with_next`；`document-ir/v2` paragraph 不根据文本升级 heading，`document-ir/v1` 顺序兼容才允许可靠 heading-like 推断。编号图/表题注和正文引用不属于 heading-like。配置存在时使用配置的 named style。
- 源标题层级：仅对已分类 heading 调用 `infer_source_heading_level(text: str, *, source_level: int) -> int`；`source_level` 来自 converter 既有字段解析和 1–6 级裁剪。十进制编号按深度取 1–6 级，超过六层仍取 6；现有章/节/附录格式为 1；无编号返回原源层级。仅探测文字，不重写原文、ID、顺序或源定位。
- 冲突/例外：页顶分页由 FLOW-002；v1 推断得到的 heading-like paragraph 不设置 `keep_with_next`，也不能触发 FLOW-002。v2 paragraph 仍保留 TOC/list/bullet 识别，不因禁止标题推断而降级这些显式或可靠语义。旧 `infer_heading_level` 的三级兼容行为保持，不将该上限套到源 heading。
- 禁止：只加粗/放大而不使用标题语义；所有短句均升级；按“工作原理”等具体标题硬编码；用编号规则升级普通 paragraph，或把源标题四至六级压到旧三级上限。
- 自动验证：编号层级、无编号源层级、普通段落和源记录保真由 `tests.test_document_ir_numbered_heading_levels` 经过正式 converter 直接验证，并保护旧三级兼容；既有渲染入口为 `tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_writes_heading_list_and_formula_ooxml_semantics`、`.test_render_to_bytes_keeps_v1_heading_like_paragraph_compatibility`、`.test_render_to_bytes_uses_explicit_v2_semantics_without_heading_guessing`、`.test_render_to_bytes_uses_configured_heading_word_style_when_available`；图/表反例见 `tests.test_text_render_characterization.TextRenderingCharacterizationTests.test_looks_like_heading_text_rejects_english_sentence`。
- 样本证据：OPA228 最小 fixture 包含 heading，但 runner 只断言标题文本可见；CM4112 当前 external 样本显式 heading 为 18，DOCX heading 段落为 18；WPS 实际观察“工作原理”从新页开始。
- 来源/取代：commit `32edca58` 正式 renderer 语义化；任务 `10-31-mineru-root-heading-minimal` 仅适配源标题编号层级，不引入整套语义重分类。

### TEXT-002 列表必须使用原生编号且保留续行

- 状态：`enforced-tested`
- 输入信号：IR list block 或普通 paragraph 中可靠的 bullet marker；item level 和换行由 INPUT-004 产生。
- 正式 owner：`app/services/renderer/render_plan.py::select_text_policy` 决定文本策略，`text_renderer.py::_fill_planned_text` / `_fill_list_paragraph` 执行计划；`list_numbering.py::_apply_bullet_numbering` 写原生编号，`app/conversion/docx_rules/text_semantics.py::normalize_list_item` 提供共享语义。
- 预期输出：列表项使用 Word `numPr`/bullet numbering，不保留手写 marker；同一 item 的续行内容不丢失。
- 冲突/例外：负数、负温度和普通破折号句不判为列表；v2 explicit list 优先于文本推断。
- 禁止：用“• ”等字符模拟列表；全局拆分所有换行；为满足 analyzer 删除可见 marker 却不写 numbering。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_writes_heading_list_and_formula_ooxml_semantics`、`.test_render_to_bytes_promotes_bullet_like_paragraphs_to_word_lists`；converter 测试见 INPUT-004。
- 样本证据：OPA228 最小 fixture 是 committed smoke，但当前 runner 未断言原生编号；OPA228 P2 历史 signoff 含手写列表风险，不能证明当前无回退。
- 来源/取代：commit `32edca58`；取代手写 bullet 输出。

### TEXT-003 富文本与普通正文保真

- 状态：`enforced-tested`
- 输入信号：v2 rich text、inline HTML 的 sub/sup/bold/italic、普通文字和术语配置。
- 正式 owner：`app/services/renderer/text_renderer.py::_fill_paragraph`、`::_render_inline_children`、`::_prepare_text_for_rendering`；`app/services/renderer/formula_renderer.py::_render_mixed_math`；`app/services/renderer/semantic_text.py`。
- 预期输出：支持的 inline 标记转为 Word run 语义；数学先分段，普通文本单独进行术语替换；数学与降级原式不经过术语替换或有损归一化，普通正文和未知路径字符保持可见。
- 冲突/例外：原生 OMML 只在共享扫描识别的数学片段或显式 formula block 生成；普通正文不因包含分式而整体进入 OMML，新增识别规则必须覆盖非数学负例。不支持的 inline markup 应保持可见文本。
- 禁止：为公式清理全局删除反斜杠/括号/空格；静默丢弃未知 inline node；在表格、正文和题注维护不同清理实现。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_preserves_inline_rich_text_markup`、`.test_render_to_bytes_applies_subscript_config_to_formal_renderer_outputs`。
- 样本证据：无当前 committed 富文本真样本。
- 来源/取代：commit `32edca58` 和 `674ce937` 的共享文本路径。

### TEXT-004 富文本题注节点不得拆成多条题注

- 状态：`enforced-tested`
- 输入信号：v2 table/image/figure/chart caption 字段中的 flat inline-node list，或 legacy string list/多个 nested rich-node groups。
- 正式 owner：`app/services/document_ir/caption_reconciler.py::reconcile_captions`；现有文本/公式清理 helper 只作为片段归一化依赖。
- 预期输出：一个没有可靠换行标题边界的 flat `text/equation_inline/text` 节点数组形成一个完整 `DocumentIRBlock.captions` 元素；可靠显式换行拆分只按 IR-005 的严格规则执行，进入 Word 后只占一个题注段落；string list 和多个 nested rich groups 继续形成多条独立题注。可见 inline 语义、SEQ/bookmark、fallback、table context 和 COL-003 annotation 数量判断均基于完整逻辑题注。
- 冲突/例外：footnote 继续按现有 marker/连续性规则合并；无可靠结构时保持原分组，不按图号、标点、页码或 bbox 猜测。renderer 继续坚持“一 caption 元素一段落”，不负责恢复 converter 已丢失的边界。
- 禁止：用 `collect_text_from_fields()` 把 flat rich nodes 直接拍成多条 captions；在 image/table renderer 合并相邻题注；修改 continuous section 或 `pageBreakBefore` 掩盖孤立题注行。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_maps_nested_v2_chart_to_image_and_records_source_inventory`、`.test_convert_zip_preserves_multiple_logical_caption_groups`、`.test_rich_chart_captions_render_without_isolated_fragments_and_keep_paired_layout`、`.test_convert_zip_demotes_table_condition_caption_to_context_paragraph`。
- 样本证据：CM4112 新候选的图 33 为单条 `['图 33 通道隔离度 (± 18V)']`，OOXML 不含仅为 `±`/`18V)` 的段落；WPS GUI 第 12 页实际包含图 31～33 及完整题注，第 13 页直接以“工作原理”起页，旧碎片极稀疏页消失。完整记录见当前任务 `research/cm4112-validation.md`。
- 来源/取代：当前任务新增目标；取代把富文本 inline node 数量当作 annotation 数量的行为。

### TABLE-001 原生可编辑表格与 span 保真

- 状态：`enforced-tested`
- 输入信号：IR table block 的 HTML table、rowspan/colspan、表格规模和模板表格配置。
- 正式 owner：`app/services/renderer/logical_table_plan.py::build_content_table_plan` 固定逻辑表与内容 owner；`app/services/renderer/native_table_renderer.py::_render_native_unit` 消费同一计划写入。HTML 解析复用现有共享 parser，不能以旧 writer 的策略代替冻结计划。
- 预期输出：受支持 HTML 生成原生可编辑 Word table，以 gridSpan/vMerge 保留合并结构，合并单元格内容由 owner 写入一次；规模超过旧展开阈值不会自动改为复制内容的规则网格。
- 冲突/例外：`_render_table`、`_render_standard_html_table`、`_render_expanded_table` 保留旧写法的兼容与历史验证，不是当前正式计划的 owner；旧展开产物继续按原 occurrence 投影认证。无效 HTML 和缺少占位来源继续按各自输入合同失败关闭，不能为测试继续执行而放宽。
- 禁止：把表格截图作为默认输出；为某一列数复制新 renderer；以旧 runtime writer 的测试声称正式输出已覆盖。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_preserves_html_table_spans_and_annotations`、`.test_render_to_bytes_styles_later_th_cells_as_table_headers`；`tests.test_formula_rendering` 的 native 大表与 `tests.test_formula_rendering_compatibility` 的独立旧展开回归分别保护合并 owner 和历史重复 occurrence。
- 样本证据：OPA228 P6/P7 manifest 包含表格焦点但当前 Golden 未实际转换；CM4112 表格为 external negative evidence。
- 来源/取代：commit `32edca58` 正式 renderer 收敛；保留共享 parser，取代旧 writer 权威性。

### TABLE-002 表题、条件正文、表体和表注顺序

- 状态：`enforced-tested`
- 输入信号：table captions、condition/context-like annotation、table HTML 和 footnotes。
- 正式 owner：`app/services/document_ir/table_annotations.py::is_table_context_annotation` 与 `mineru_converter.py` 的来源项消费负责分类接线；原生计划由 `app/services/renderer/native_table_renderer.py` 写注释，兼容路径保留 `table_renderer.py::_render_table_captions` / `_render_table_notes`。
- 预期输出：真表题在表格前，条件/测试环境文字降为普通 context paragraph 并在表格前，表注在表格后；context 不生成 SEQ 题注。
- `annotations-v1` 译后 IR 依据源字段和下标保留注释归属。独立注释即使译文相同也各自输出。续表注释需要已验证的源代表且译后仍满足续表兼容条件。已确认的 `text` 题注别名沿同一题注显示。原范围继续按其历史投影认证。
- 冲突/例外：页顶表格组的分页挂在首个真实 caption/context；复合编号题注按 FIELD-002 处理。
- 禁止：把测试条件当作表题；把表注放到表格前；为修分页拆散 caption/table/note 内容组。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_demotes_table_condition_caption_to_context_paragraph`；`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_preserves_html_table_spans_and_annotations`、`.test_render_to_bytes_renders_context_like_table_caption_as_body_text`。
- 样本证据：CM4112 表格条件为 external evidence；线上合成 worker 测试覆盖 portrait wide table/context，但非视觉样本。
- 来源/取代：commit `32edca58` parity 审计。

### TABLE-003 表头、行跨页、边框和列宽

- 状态：`enforced-tested`
- 输入信号：Word table 首行/后续 `th`、列数、配置的 border/header fill/font 和表格规模。
- 正式 owner：`app/services/renderer/table_renderer.py::_configure_data_table_rows`、`::_table_column_widths`、`::table_config_for_columns`、`::_set_table_borders`。
- 预期输出：表头行标记 `tblHeader`。在 `legacy_source_layout/v1` 下所有行标记 `cantSplit`，5 列数据手册表优先给描述列宽度，6 列及以上使用等宽策略；在单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）下采用内容驱动确定性列宽、`w:tblLayout w:type="fixed"`、多列表收窄内边距及计划驱动的逐行 `cantSplit`（见 `LAYOUT-SINGLE-001`）。两种策略均只在显式非空 `table_content.min_font_size` 时额外缩小为紧凑字号，`null` 不额外缩字；应用配置边框与表头样式。
- 表头校核：`MinerUToDocumentIRService.convert_zip(..., table_header_reviews=...)` 通过可信 PDF loader 核对 PDF SHA-256，并通过原始表账本核对 content list SHA-256、源 Pointer、零基页号和原 HTML SHA-256。完整且跨度闭合的上游 `<th>` 首部优先。采用人工校核时，`header_row_count` 指定零基首部连续范围，跨度不得越过该范围，单元格占位须完整。位置、指纹或行范围无效时拒绝校核。
- 来源与写入：已采用的 `header_review` 进入来源片段和表格验证证据。Grid、Word 及翻译表上下文复用这份记录。实际 `tblHeader` 范围以已校核首部为准。下方的 `<th>` 仍具原单元格语义。校核可确认上游预合并已经省略的共享表头范围，仍须通过 FLOW-003 的行覆盖核对。两段完整片段的去重继续采用原生表头签名，原 HTML 与无校核历史序列保持原值。验证见 [表头来源与本地校核](../../tasks/11-11-datasheet-quality-baseline-contracts/table-header-review.md)。
- 冲突/例外：XML 结构不能证明 Word/WPS 实际无挤压；整文档视觉门禁见 QUALITY-003。
- 禁止：把 `cantSplit` 写成“表格不会挤压”的证明；按源页缩放整表；为一个器件硬编码列宽。
- 自动验证：`tests.test_table_header_review`；`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_preserves_html_table_spans_and_annotations`、`.test_render_to_bytes_styles_later_th_cells_as_table_headers`、`.test_datasheet_five_column_table_widths_prioritize_description_column`、`.test_render_to_bytes_uses_configured_long_table_caption_and_border_color`。
- 样本证据：OPA228 P6/P7 与 CM4112 均缺当前排版后的自动/人工闭环。
- 来源/取代：commit `32edca58` 与两个 08-18 归档任务；明确不继承 legacy 页高估算器的已实现声明。

### TABLE-004 无效表格输入与有来源的非编辑占位

- 状态：`enforced-tested`（输入拒绝、占位来源与质量阻塞；不代表非编辑表格可交付）。
- 输入信号：不可支持的 HTML，或可信表格来源账本中仍需占位的 missing/empty HTML 片段（见 FLOW-003）。
- 正式 owner：`logical_table_plan.build_content_table_plan` 的原生输入规划；`document_ir.table_placeholder.prepare_placeholders` 的来源绑定；`infrastructure.pdf_crop.PopplerPdfTableCropProvider` 的受控裁图；`table_placeholder_evidence` 与 `base_quality` 的占位认证及质量分级。
- 预期输出：不可支持的 HTML 在输入/规划边界明确拒绝；missing/empty 片段须有可验证参考图，或原 PDF loader 与裁图 provider。后者核对文件身份/checksum、页码、有限 bbox、明确 frame 和实际 PDF 页面边界。没有图片/PDF 来源时保持 `table_placeholder_source_unavailable`，不得用题注或空表冒充表体。
- 裁图几何：`PopplerPdfTableCropProvider.crop(PdfCropRequest)` 校验 PDF 字节身份、零原点、未旋转以及相同的完整 MediaBox 与 CropBox。声明 frame 须等于 Poppler 报告的点框。已确认的归一化坐标经 `from_normalized_bbox=True` 标识时，声明 frame 也可逐轴恰等于该点框向下取整后的整数尺寸。整数截断情形按报告宽高重映射 bbox，重检边界和预算，结果仍携带原声明 frame。其它偏差返回 `table_placeholder_geometry_invalid`。本地正式适配器通过显式 `placeholder_source: PdfCropSource` 复用同一裁图器，未传入时沿用参考图路径。真实裁图等价与非法几何回归见 `tests.test_pdf_crop`。
- 运行依赖：API/Worker 共用镜像及开发镜像均安装 `poppler-utils`，提供 `pdfinfo` 和 `pdftoppm`；只有 Python provider 接线而缺 CLI 不构成可用裁图。不得在请求中临时安装或改用未认证服务。
- 冲突/例外：有来源的非编辑占位可以生成完整候选 Word；`table_evidence` 中必须保留 `table_noneditable_placeholder`、producer=`table_placeholder`、severity=`blocker`，由正式质量分级阻止交付。在单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）下，坏表或空表既无参考图也无法源 PDF 裁图时，可按 `LAYOUT-SINGLE-001` 降级为显式登记的 `missing_notice`（`table_evidence.tables[].render_state="missing_notice"` + `table_missing_source_notice` blocker），仍可产出内部草稿并强制 `quality_status="blocked"` 阻断发布。单栏容错保留为 `preserved_as="native"` 的 `invalid_table_merge` / `invalid_table_html` 表格在经过正式翻译后（`translation_item_scope="annotations-v1"` 且 `translation_items_applied=True`），`fragment.raw_html` 保持不可变，`validate_structure_reviews` 改以双侧规范化网格骨架、单元格非空位图、零不安全标签剔除、`<eq>` 数学子树与 DOM 元素骨架等价认证译后 `block.html`（直转与未译源 IR 继续要求 `fragment.raw_html == block.html`）；翻译 fan-in 在登记译后 IR 前执行 `validate_structure_reviews` 与 `DocumentIR.model_validate_json` 闭环重验，不合法译后 IR 在 `translation_validating` 阶段失败关闭。完好占位或已登记 `missing_notice` 不是未登记的静默内容丢失，不能混入 renderer 的未登记阻断；也不能因草稿可下载就声明质量通过。
- 禁止：放宽 HTML/图片/来源校验使旧夹具通过；为空路径/目录路径猜图；静默丢正文；将占位图片算作可编辑原生数据表；以整体 DOCX hash 失败代替缺图/缺表专用验证。
- 自动验证：`tests.test_document_ir_word_renderer_layout` 分别验证有效基线的缺图/缺表对账及无效 HTML 拒绝；`tests.test_document_ir_mineru_converter_layout` 覆盖来源缺失、记录型 provider 的续表与方向、真实正文缺失；`tests.test_conversion_sandbox_dev_tools` 覆盖真实参考图与已准备裁图资产消费、坏/缺图拒绝及占位 blocker 保留。
- 样本证据：2026-10-30 旧线上镜像实测两个 CLI 均缺失，真实 PDF 裁图报 `table_placeholder_crop_failed`；补齐依赖的隔离镜像实际裁得 400×200 PNG，完成 MinerU→IR→候选 Word，保留来源 checksum、完整 trace 和非编辑质量阻塞。同日 23:26 已部署 `md2word-table-crop:12188b04b7b4`，实际线上 Worker 再次完成真实裁图、候选 Word 与质量阻塞校验。该探针使用合成 PDF，不代替其他文档或 Word/WPS 视觉验收。
- 来源/取代：实际原生表格/占位实现与本轮布局回归；取代将无效 HTML 与有来源占位合并描述为 `_render_table` 未来缺口的旧说明。

### TABLE-005 参数表数值列归属与复核

- 触发条件及 owner：`app/services/tables/validator.py` 检查源 Grid 中同一组独立 MIN/TYP/MAX、MIN/MAX、LOW/NOM/HIGH 或最小/典型/最大。只含 `td` 的表可从首部独立标签识别该规则的数值列。已核验同宽无表头续片复用上一片的列义，位置和值取自本地片段。跨越组内多个值列的技术数值生成 `table_semantics:value_column_span_ambiguous`。
- 证据合同：常规报告使用 `table-validator/v2`，在 finding 中绑定片段、单元格和行列位置。含未决或核定记录的新版取证报告使用 `table-validator/v3`，加入经验证的双值列表头，未决数值跨列 finding 作为 `warning`。内部 `GET /quality` 复用与 `review_writer` 同源的 `required_table_semantics_report_sha256` 投影整份报告级的 `table_semantics_confirmation_required` 与可选 `required_table_semantics_report_sha256`（主件证据摘要损坏时标记需要确认且省略摘要）；`GET /quality/tables` 在分页切片前从全量表格计算 `report.table_semantics_confirmation_required` 与去重 `report.table_semantics_findings_count`，并返回仍有效的 `value_column_findings` 及报告摘要，活动数值列疑点和未决定位带 `manual_review_required: true`，防止超过 100 张表分页时隐藏确认入口或截断发现。历史 v3 报告按保存的原正式 blocker 策略复验证据和摘要。历史 `table-validator/v1` 按保存的证据区分原无跨列规则、共享上下限提示和旧跨列阻断，省略该字段。旧报告、渲染计划和预览采用同一套历史规则复验。数值文本只投影到受权详情。没有核定证据时按 TABLE-001 保留源 span，生成可编辑 Word 表格。
- 审核合同：`PATCH /review` 在批准当前主 DOCX 时接受 `acknowledged_table_semantics_report_sha256`，格式为 64 位小写十六进制，与 `report.report_sha256` 一致。既有授权、主件绑定与锁内提交复用这次确认。复核有效性、发布预检和原子发布共同消费主件与报告身份。分页与整份报告级语义确认回归见 `tests.test_quality_review_pagination_and_semantics_state`。
- 边界：有疑似项且确认缺失或摘要变化时，批准分别以 `table_semantics_confirmation_required`、`table_semantics_confirmation_stale` 拒绝。确认凭据引用的报告无法验证时使用 `table_semantics_evidence_invalid`。此类拒绝保留可下载的内部草稿。确认当前报告后，`quality_status=warning` 的结果可批准并满足其他发布条件后正式发布。系统完整性失败和其他质量阻断仍按原合同处理。
- 基准与负例：合法跨列标题、空数值格和竖向合并可通过本规则。普通批准不能确认疑似项。常规待确认项由审核员对照源 PDF 后用当前报告摘要确认，原风险记录保留。同源取证的修正须经实际 Word 认证后，才移除对应活动 flag 并附加修正证据。表格外框不足以确认单元格在 PDF 中的正确列。
- 验证：`tests.test_parameter_table_value_column_binding` 检查规则与历史报告读取。通过 `scripts.dev.replay_parameter_table_value_columns` 校验三份固定 ZIP 指纹、质量项目与实际 Word 单元格合并。审批、下载和正式发布的权威回归在 Document Jobs 测试中验证。 [样本定位与回放入口](../../tasks/archive/2026-11/11-16-parameter-table-value-column-binding/research/samples.md)

#### 参数值列的同源人工修正

- 适用于正式原排版转换中的单片原生表和 `rowspan=1` 的跨列数值格。将值移到原范围内经人工核定的单列。
- 本地入口为 `scripts/dev/run_local_mineru_conversion.py` 的 `--table-value-column-reviews <JSON>` 和 `--source-pdf <PDF>`。转换入口 `MinerUToDocumentIRService.convert_zip(..., table_value_column_reviews=...)` 校验 `TableValueColumnReview` 数组，合同版本为 `table-value-column-review/v1`。
- 每条记录绑定实际 PDF 与选用的 MinerU 内容列表 SHA-256、源页、JSON Pointer、原 HTML 和 normalizer 版本。源行/源格序号、原格哈希、原列区间、目标零基列号及标题须匹配同一份源 Grid。整批通过后才将可选的 `value_column_review` 写进 IR。来源不匹配、定位冲突或未支持形状以 `table_value_column_review_invalid` 和固定原因拒绝，发生在本次结果写入前。
- `build_content_table_plan` 应用同一份核定记录，把核定指纹纳入渲染输入，保持原 HTML、源 Grid、源报告、未命中位置和其他内容。只有正式实物认证通过后才附加 `table_evidence.tables[].value_column_corrections`。已证明修正对应的 finding 退出交付 flags，原始发现继续留在 `validation`。重读基于本次 IR 与实际 DOCX 重建证据。
- 例 `gs-008` 源行 2、3 的 `±5`、`±100` 分别只占 TYP、MAX，`±75`、空出的值列与单位纵向合并由 Word 实物核对。历史样本报告有 23 项，已核定两项后，该版策略保留 21 项跨列阻断。旧记录遇 PDF 或内容列表指纹变化、原格或目标列不符时整批失败。带校核的旧渲染证据及真实错列的输出拒绝认证。
- 无校核输入沿用原序列化和证据路径。验证入口为 `tests.test_table_value_column_review` 和 `tests.test_table_value_column_review_delivery`，前者覆盖来源和原格拒绝，后者覆盖 Word 列位置、交付证据和重读。

#### 参数值列的同源 PDF 自动核定

- 本地正式原排版转换可用 `--auto-table-value-columns` 与 `--source-pdf` 开启。实际输入 PDF 的指纹必须与所选 v2 内容列表对应的同包原件一致。唯一同文档 layout 必须确认源表范围，页坐标通过 IR-002 投影到 Poppler 核实的页框。显式人工核定先按原合同校验，有效记录控制其所在的源格。
- 从 `REVIEWABLE_VALUE_COLUMN_RULES` 指定的原跨列规则中取候选，自动取证、人工核定和证据对账统一依据 `finding.evidence.rule_id`。旧共享限值提示有独立规则，不参与核定。Poppler 的词框、可见字面与实际绘制共同证明独立表头、物理行列边界、精确值及单位。支持用贯穿的竖线和封闭行带确定列，或以实际表头色块、数据行分段线及右沿对齐互证。相邻行有内竖线而候选行断开时，分段横线不足以确认本行分列。同行证据可来自原独立锚点，或数值区唯一的精确可见值与单位、参数或条件上下文互证。重复值须由精确组合消歧。表内数值唯一性仍计入数值区的不可见词框及未落在完整行带内的词框。跨行参数和单位格以物理边界证明连续行带及相对偏移，同一源合并格的已确认行必须指向同一 PDF 合并格，各源合并格须有独立的 PDF 实物。 已获严格同行证据的格也参与跨行一致性检查，包括目标字框贴列界而无法修正的格。目标列须位于原跨度内，释放格的 PDF 区域须无其他词或未匹配字形。涉及竞争、贴边、来源或取证不足时保留源跨度与原警告，`metadata.pdf_value_column_unresolved` 提供原 finding ID、源格和原因。
- 对局部有多个同行候选的表，先核对源行与完整 PDF 行带数量。顺序只在已生成的取证候选之间做单调一对一匹配，固定独立锚点，且仅在全局最优映射唯一、目标处于独立前后锚点之间时采纳。相等的行号或同列数字不能生成候选。并列最佳或跨行组冲突保持警告。
- 唯一同页 layout 已确认的表体在原框无法证实完整表头时，可用上传 PDF 的相接外竖线与横线证明单侧截断。以 layout 的点坐标侧缘为基准，搜索及最终侧缘均限 1 pt；保持原框的上下缘和另一侧。证据需连接最外列表头的上下边和至少一条表体横线。新增条带内有相邻版面块、可见文字、未匹配字形、未证填色或实际描边、共边或竞争边线时不采纳。实际描边按墨迹范围判断，线轴在条带外也可能侵入。
- `pdf_binding.table_bbox` 仍使用原始源框。可选内部 `table_edge` 记录同包 layout 点框、实测取证框、证实边界的关键横线和贯通竖线。重读独立核对原框投影、页范围、相接和单侧 1 pt 上限，同表各自动修正须引用同一证明。旧件无此字段时沿用其原摘要。已产生新证明的环境须使用支持该字段的读者做停用或回退。校正只改变列核定取证范围，原 Grid、人工输入、定位框和 Word 认证门禁沿用。
- 自动核定把可复核坐标记录为逐格内部 `pdf_binding`，其指纹随核定纳入正式渲染输入。复用人工修正的源 Grid、原发现和实际 DOCX 认证。只有实际 Word 与修正计划一致时才生成带 `pdf_binding_sha256` 的交付修正证据，移除对应活动 flag，原发现保留在来源验证报告。重读从当前 IR 与实际 Word 重建证据。人工 JSON 入口拒绝自动出处字段。
- 文字归属以可信原件的 PDF 字体字符映射为前提。Poppler 的字形取证核实绘制及位置。若 PDF 内部字体映射误标字形对应的字符，现有文字工具可能给出相同的误读，仍需比对实际字形外观。
- 自动验证覆盖独立 LOW/HIGH 实物 PDF、同名异源、可见性及归属冲突、Word 错列和来源证据篡改。完整 `gs-008` 仅用于本地同源回放。

#### 线上原排版的同源取证与人工核定

- Worker 在正式建 IR 时通过 `DOCUMENT_TABLE_VALUE_PDF_BINDING_ENABLED` 接入，默认关闭。新自动绑定和管理员新同包接纳还要求当前任务的 `(tenant_id, company_id)` 在服务端 `DOCUMENT_TABLE_VALUE_PDF_BINDING_COMPANY_ALLOWLIST` 中。名单为 JSON 数组，每项包含两个非空 ID，例如 `[["tenant_demo","company_demo"]]`。默认空名单。API 和所有 Worker 使用同一配置，资格取自已登记任务。使用当前归属、原解析批次、明确的 raw 文件指针、实读长度与摘要和包内原件核对同源。启用取证时，历史缺绑定或可选 PDF 来源不可用的跨列候选保留 warning 与逐格原因。关闭或名单外的新任务沿用常规跨列复核。正式输入身份、字节完整性和必需裁图按原合同校验。单任务可选 Poppler 取证预算为最多 60 秒且不超过当次剩余执行时限的一半，同页复用已有观测。
- 包内对应 PDF 指纹一致时沿用原判断。指纹不同时，线上逐页比对要求本次 PUT 字节与登记原件摘要及长度一致，并有实际 MinerU 完成结果回显的批次和 data ID、原解析代及原包身份。仅用本地补值或历史缺提交证明的包走原证据路径。回调不得把已提交的批次或 data ID 换成其他结果。异指纹比对使用匹配版本的 Poppler，在同一预算内核对整份文档的同序页框、完整词框及 96 与 144 DPI 渲染像素，并逐页核对唯一同文档 layout。工具错误、越界或不匹配时保留原警告。后续取证只读取已核实的实际上传 PDF。
- `GET /api/v1/document-jobs/{job_id}/quality/tables` 从已认证的当前代 IR、报告和 Word 投影仍有效的 `unresolved_value_columns`。条目携带片段、finding、源页、表框、零基行格和固定原因。对含活动待核定数值列发现或未解析项的**单片段**原生表（`len(validation.fragments) == 1`），同一快照同时投影可选 `value_column_review_bindings`（按片段绑定 `report_sha256`、`generation`、`table_id`、`fragment_id`、`page_index`、`json_pointer`、`raw_html_sha256`、`content_list_sha256`、`source_pdf_sha256` 与逐格 `finding_id`/`cell_id`/`source_row_index`/`source_cell_index`/`content_sha256`/`original_column_range`，仅含不透明指纹与整型索引，无活动项时省略）；对跨页多片段逻辑表（`len(validation.fragments) > 1`），与 `resolve_table_value_column_review` / `validate_logical_table_groups` 单片段约束保持一致，不投影 `value_column_review_bindings`（但保留 findings/unresolved/`source_spans` 与整份报告级 `table_semantics_confirmation_required`）。前端人工核定工作台对已绑定单片段表锁定只读来源指纹，JSON 导入仅按唯一身份（已绑定 `json_pointer` 或显式 `fragment_id`）两阶段原子校验回填，禁止按同页顺序或数组下标猜测匹配；对无绑定的跨页多片段表收敛为只读态，禁用编辑、导入与重放提交，明确提示在生成的 Word 中人工修改，且不阻断同报告内单片段表的核定提交。现有权限与报告快照控制可见范围。渲染降级的最终 IR 移除被删组的悬挂引用，原 IR 和独立的整页质量 blocker 保留。
- `reason_code` 的行定位诊断是兼容性追加。历史 `row_ambiguous` 和 `unit_mismatch` 继续由当前接口读取，已有 IR 无需重写。要回退匹配逻辑时，仍需由支持新增原因的 API 读取已生成结果。

  | 诊断 | 触发场景 |
  | --- | --- |
  | `row_anchor_missing` | 缺少可信同行上下文，或完整原文与同一物理格的 PDF 文本不符 |
  | `row_anchor_nonunique` | 行上下文支持多个行带，其他证据未能确定唯一行带 |
  | `rowspan_context_unresolved` | 物理合并格无连续对应，或同一源合并格的候选落入不同 PDF 合并格 |
  | `value_word_nonunique` | 存在竞争数值词框或源值争用，缺少独立归属证据 |
  | `unit_row_mismatch` | 关联单位不能在对应的物理行格或共享单位格取证 |
  | `source_row_band_count_mismatch` | 需按序消歧，源行与完整 PDF 行带数不合 |
  | `row_sequence_ambiguous` | 顺序约束冲突，或有多个同样符合证据的最佳映射 |

- 内部 Admin 可为现有 `POST /api/v1/document-jobs/{job_id}/new-generation` 选择 `action=replay_table_value_columns` 并提交整批 `table_value_column_reviews`。普通请求保留原解析路径。同包动作在同源及当前报告已验证时原子冻结累计人工记录、文件身份、核定规则、执行摘要和审计，从 `parsed` 重新构建 IR 与 Word。旧 `table-value-column-replay/v1` 意图继续使用其原跨列阻断规则。无效记录在接纳前拒绝新代请求，当前代、主件指针和内部下载保留。既有 UUID 幂等、代次与预算继续约束接纳。关闭开关或移除公司后停止新接纳，已接纳 UUID 保留对账回执，其执行继续使用冻结来源和规则。
- 逐页比对通过时，最终 IR 记录两份 PDF、所选 v2 与 layout、原包和原解析来源的绑定及页面观察摘要。管理员同包接纳从已认证 IR 复核这些描述，成功时冻结该证据。重放在复核完全相同的源与结果包后复用证据；人工请求只能提交逐格核定。已有逐页证据的重放记录要求兼容读写版本，功能停用仍用兼容镜像。
- 基础质量保留原报告，只按实物认证移除已修正的活动数值列 flag。已认证修正片段的分栏候选提示保留为诊断。完整 v3 报告中，带活动数值列警告且源行全部经实物认证的原生表片段，其 `layout_wide_table` 同样保留为诊断。其他自由风险仍参与基础质量。带核定证据的正式结果在锁外重验独立报告、IR 与实际 Word。批准写入在现有 job 序列化点重核其当前登记和生命周期，依赖描述变化或失效返回 `review_result_integrity_conflict`。发布独立重验并在提交时核对依赖文件，审批与发布均继续执行当前主件和代次门禁。
- 对含已认证数值列证据的 v3 原生表结果，基础质量使用同代完整渲染计划及 Word trace 逐项对账布局提示。按计划处置的装饰块和实际写入单栏的标题可对账分栏候选，同表的所有派生条件段落已写入 Word 才可对账 `layout_table_context_binding`。提示仍留在原报告。未对账提示仍计入未知风险，无 blocker 时基础质量保持 `pending`。
- 本地验收用真实 Poppler、正式 Worker 与生成的实际 Word。独立 LOW/HIGH 夹具覆盖 `row_ambiguous`、`source_pair_unverified`、`pdf_observation_unavailable` 的警告与下载，以及缺失或过期报告确认、确认后批准发布、无效新代保留主件和实际 Word 中的独立格。同源取证使用当前 v3 策略，有原 blocker 策略的 v3 实物对照验证历史报告可重读。完整 `gs-008` 使用同源缓存做本地实物验收，生产回包和 Worker 环境另行验证。

### IMAGE-001 图片资产绑定、显示宽度和可见失败

- 状态：`implemented-gap`（RND-503结构/内容与历史fallback测试已补，真实Word/部署预览仍独立待验）。
- 输入信号：IR image asset_id、MinerU 包内资产路径、bbox/page width、当前栏宽和 captions。
- 正式 owner：包路径 `mineru_package.resolve_asset_path`、输入资产 `artifact_validator`；图片计划 `layout_plan`；显示/fallback `image_renderer._render_image_span/_write_image`；冻结输入/实际包认证 `image_evidence`。
- 预期输出：资产位于包根内；python-docx 可识别的资产保持原字节不转码/重采样，按有效区域等比缩放且inline，禁止自动压缩。例外（P0c，2026-11-01 用户批准）：仅当资产已通过安全解码而 python-docx 拒绝原字节（实测为 WebP、CMYK/Adobe JPEG、无 APP0/APP1 的 JPEG）时，`artifact_validator._word_compatible_png` 按解码像素无损转 PNG（保持尺寸与 DPI、多帧取首帧、输出确定），登记文件 MIME/扩展名随之为 PNG 并在 metadata 记源格式与源 sha256；正文必需图片同时记 `image_asset_normalized` warning，表格参考图不记。仍禁止重采样、缩放、有损压缩。源 PDF 回退（P0-4，2026-11-02 用户批准）：正文图片缺失、不可解码、非栅格白名单格式或规范化后 Word 仍不接受时，在页面已确认 `mineru_normalized_1000` 坐标空间、源 PDF 与裁切器可用的前提下，`mineru_converter._crop_image_fallbacks` 经 `pdf_point_bbox` 换算后用现有 Poppler 裁切器裁出对应区域作为 PNG 资产，原错误降为同码 warning 并追加 `image_asset_pdf_fallback`；登记 metadata 记 `origin=pdf_region_crop` 与页码、原始 bbox、PDF 点框、frame、源 PDF sha256。回退失败且块带页码时转入 INPUT-002 的整页降级，降级前提不满足或块无页码时所有失败块恢复为原中止错误后整体失败；路径安全与单文件超限永不回退。每图全部注释与原来源保持；新组用COL-003布局表；缺/坏图显示受控诊断及全部已有注释，确定性缺图仍拒绝登记成功件。
- 冲突/例外：不承诺放大小图到某个历史最小宽度；清晰度取决于源像素和客户端。单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）下的单栏可读缩放与无回退缺图 `missing_notice` 契约见 `LAYOUT-SINGLE-001`（强制 `quality_status="blocked"`，不拖垮同页正文，未登记缺图仍失败关闭）。正式MinerU输入在旧策略下对必需坏图/非法bbox保持原整页降级或失败关闭；历史IR仍有可见fallback。非有限历史bbox只禁并排，图片报告采用JSON安全确定投影；不扩大为修改IR模型/序列化合同。
- 禁止：静默丢图；无条件拉伸到全栏；用截图替换可编辑正文；按某个样本设置固定厘米宽度。
- 源题注前的独立章节以 `annotation_role=figure_section_heading` 派生并绑定原图 owner。渲染计划按所属图片 span 在首个图前安排章节标题，保留图源 bbox。封底筛选将已确认的错分图计为实质内容。图表冲突和来源重读的回归见 `tests.test_document_ir_mineru_converter_layout` 与[同页图表复验](../../tasks/11-11-datasheet-quality-baseline-contracts/table-figure-validation.md)。
- 自动验证：`tests.test_image_group_rendering` 的横竖非方图/完整注释/资源失败/资产交换/比例/快照与恢复负例，既有bbox宽度测试和converter正常路径测试保留；源越界/歧义/坏图见INPUT-002。
- 样本证据：中性非方PNG、正式可靠图5/6及24/25 ZIP、已接受去标识不确定caption-pair；SC2167仍是外部历史清晰度证据，不能代签当前Word。
- 来源/取代：已批准RND-503 v2取代旧制表位writer，保留5d4a02d7的源字节/可见失败原则；源字节原则仅被上述 P0c Word 拒绝格式例外收窄（任务 `11-01-p0c-image-normalization`）。

### IMAGE-002 编号图片及表题只做严格重关联

- 状态：`enforced-tested`
- 输入信号：同页原始源索引连续的 image/chart/figure 或独立 table group 的题注数量失衡，所有题注具有相同 label、唯一连续编号且数量与对象严格相等。
- 正式 owner：`app/services/document_ir/caption_reconciler.py::reconcile_captions`；converter 只消费统一结果。
- 预期输出：按连续编号为每个对象分配唯一题注；原来已一对象一题注时保持原关联，条件不完整时保持原文并按 IR-005 记录 uncertainty。
- 冲突/例外：此规则不通过视觉最近邻猜关联；多 annotation 渲染由 COL-003/IMAGE-001 保持，普通正文栏仍归COL-002。
- 禁止：只按出现顺序重排任意题注；跨页关联；丢弃无法识别的原题注。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_reassociates_only_strict_numbered_image_groups`。
- 样本证据：SC2167仍为external历史证据；RND-503复用已授权去标识caption-pair，并以可靠合成ZIP验证图5/6、24/25。原不可靠源串不预修，保留uncertainty及可见次数。
- 来源/取代：归档任务 `08-18-fix-layout-formula-image-caption/research/caption-reassociation.md`。

## 5. 原生字段与公式

### FIELD-001 目录只写一个原生 TOC 字段

- 状态：`enforced-tested`
- 输入信号：目录标题和可识别的目录项。含公式策略要求来源条目通过既有 TOC 识别且含 `content_math_spans`。
- 正式 owner：`app/services/renderer/render_plan.py::build_render_plan` 冻结代表和文本策略，`app/services/renderer/text_renderer.py::_fill_toc_entry_paragraph` 及 `word_renderer.py::_render_block` 按计划输出。
- 目录区域：`render_plan.py::toc_region_block_ids` 按写入顺序确定全文唯一的目录区域，从首个含目录标题或目录项的正文块开始，到其后首个非目录正文标题为止（不含）。页眉、页脚、页码及表格、分栏操作不改变状态。区域外调用 `select_text_policy(allow_toc=False)`，带点引导符和页码的正文（如修订历史）按原文作为列表项或段落输出。
- 预期输出：写入一个原生 `TOC` complex field 并应用配置的 TOC styles。区域内普通目录项共享实际字段。含公式的目录标题另写独立可编辑段，移除点引导符与旧页码，保留原始数学字符串和源公式书签。首条含公式时字段和公式分别占段，普通项仍绑定字段段。
- 版本与对账：新策略使用 `render-plan/v2` 和 `word-renderer-policy/v3`，普通目录沿用原计划身份。持久化证据核对字段指令、begin/separate/end、源公式字段和书签、目录别名目标。表格上下文保持正文。需要估算目录字段页面位置时使用已认证的物理字段路径。
- 更新边界：`updateFields` 请求客户端刷新。LibreOffice 完整刷新会重建目录缓存，并可能重写数学排版属性。带公式的源标题位于独立段落，刷新后可继续从原书签定位。Word/WPS 客户端的刷新验收单独记录。
- 生成期门禁：`render_evidence_validation.py::validate_render_result` 独立重算目录区域；区域外出现 `toc_title`/`toc`/`coalesced`/`toc_formula`/`toc_formula_first` 时报 `ir_docx_integrity:toc_coalesced_outside_region` 并阻断。持久化读取不加此检查，历史产物不重新判定；不新增 policy 版本，持久化计划逐项记录 mode。
- 禁止：把目录区域外的正文并入 TOC 字段。整页逐行静态点线目录与原生 TOC 重复输出。一个 entry 一个 TOC 字段。用字段缓存或同一字段段落保留必须跨刷新追溯的来源公式。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests` 的普通目录、配置样式、含公式目录、表格上下文、归并预览映射、正文标题后目录样式条目保持可见（`test_toc_like_items_after_body_heading_stay_visible`）及区域外目录策略阻断（`test_generation_rejects_toc_policy_outside_toc_region`）用例。
- 样本证据：[SN74AC244 原生目录公式验证](../../tasks/11-11-datasheet-quality-baseline-contracts/toc-formula-verification.md)。
- 来源/取代：commit `5d4a02d7` 建立原生字段行为。本轮把含公式条目保留在字段更新范围之外。

### FIELD-002 题注、书签与交叉引用唯一性

- 状态：`implemented-gap`
- 输入信号：可解析的 Figure/Table 单一整数题注，以及正文中对唯一题注目标的引用。
- 正式 owner：`app/services/renderer/text_renderer.py::_parse_caption_text`、`::_fill_caption_paragraph`；`app/services/renderer/formula_renderer.py::_render_mixed_math`；`app/services/renderer/word_renderer.py::_build_render_context`。
- 预期输出：题注编号使用 `SEQ`，目标使用唯一 bookmark，正文唯一匹配时使用 `REF`；复合编号保留普通文本，避免错误链接；bookmark 映射只属于单次 render context，不存入可复用 renderer 实例。
- 冲突/例外：同编号多目标、复合编号或不可解析题注不自动建立交叉引用。当前 `SEQ` instruction 未用 `\\r` 固定源编号；Word/WPS 更新字段后，非 1 起始或跳号题注可能被重新编号，现有 OOXML 测试不证明更新后的编号保真。
- 禁止：生成重复 bookmark；把所有数字都当引用；为复合编号创建错误 `SEQ`。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_links_unique_caption_references_with_native_fields`、`.test_render_to_bytes_keeps_compound_caption_numbers_as_plain_text`、`.test_render_to_bytes_keeps_paired_image_caption_fields_in_row_order`。
- 样本证据：SC2167 为 external historical evidence；无 committed captions/REF fixture。
- 来源/取代：commit `5d4a02d7` 与归档任务 `08-18-fix-layout-formula-image-caption`。

### FIELD-003 页脚页码必须是 PAGE 字段

- 状态：`planned`
- 输入信号：模板配置 `footer.enabled=true` 且 `show_page_number=true`。
- 正式 owner：部分实现位于 `app/services/renderer/page_layout_renderer.py::_apply_header_footer`、`app/services/renderer/formula_renderer.py::_add_complex_field`；纯页码无左右文字分支尚不满足合同。
- 预期输出：无论是否配置左右文字，页码都应使用原生 `PAGE` field；左右文字路径用 positional tab 布局，不把数字写死。
- 冲突/例外：明确禁用 footer 时保留模板继承；字段视觉位置需要 Word/WPS 验收，LibreOffice 对 `w:ptab` 展开不同。
- 禁止：输出只有“第  页”的静态占位；写死页码；以 LibreOffice positional tab 视觉替代 Word/WPS 结论。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_writes_native_custom_footer_and_ignores_source_footer` 只覆盖配置左右文字的 PAGE field；纯页码分支无测试且当前会写“第  页”。
- 样本证据：SC2167 自定义 footer 为 external historical WPS evidence；没有纯页码当前真样本。
- 来源/取代：归档任务 `08-18-fix-layout-formula-image-caption/research/configurable-footer.md`；当前代码审计将完整合同降为 planned。

### MATH-001 v2 公式输入只接受明确数学字段

- 状态：`enforced-tested`
- 输入信号：v2 block 的 `content` dict 及 `math_content`/公式字段；legacy block 的历史字段。
- 正式 owner：`app/services/document_ir/mineru_converter.py::_formula_text`、`::_text_for_block`。
- 预期输出：v2 公式只从非空字符串数学字段读取，避免把元数据 dict 序列化为公式；legacy JSON 才使用其兼容字段。
- 冲突/例外：缺失/无效 v2 math field 会返回 `None`，并由 IR-004 的 source inventory 对账产生稳定 `source_ir_integrity:payload_missing:*` 阻断标记；不得降级成普通文本继续发布。
- 禁止：对 v2 dict 执行 `str(content)`；因公式字段坏掉而回退读取 `full.md`；猜测任意 text 为公式。
- 自动验证：`tests.test_document_ir_mineru_converter_layout.MinerUToDocumentIRLayoutTests.test_convert_zip_structures_v2_multiline_lists_and_preserves_math_sources`、`.test_convert_zip_accepts_nested_v2_pages_and_rich_content_fields`。
- 样本证据：CM4112 公式为 external evidence；没有 committed MinerU 真公式 fixture。
- 来源/取代：归档任务 `08-18-fix-mineru-first-page-layout`。

### MATH-002 支持子集通过共享入口生成 OMML

- 状态：`enforced-tested`（有限子集；当前执行证据见 RND-502 任务 validation）
- 输入信号：显式 formula block、semantic formula、inline 分隔符及保守裸数学、HTML `<eq>` / sub/sup；不以任意反斜杠判断数学。
- 正式 owner：`app/conversion/docx_rules/formula.py` 的共享扫描和有限 parser；`WordTextRendererMixin` 按原顺序写 run/OMML，表格及题注复用同一入口。
- 预期输出：支持分式/根式/上下标/符号/样式/overline/boxed/left-right 子集；合法简单 tag 保留主体 OMML 与可见编号。裸脚本参数不吞运算符，显式 group 与命令产生的原子作为完整脚本基底保留（OMML box），text wrapper 保留空格，style wrapper 后接脚本不能重建成默认直立体，`\vee` 不得写成 V。闭合的纯数字数学分隔符和 MinerU numeric semantic formula 必须登记，未闭合金额继续作为普通正文。数学内容不经过普通术语替换，HTML 标签不进入公式字面内容。
- 有限字面量与函数：既有数学边界内，`\,` 生成 U+2009 薄空格，`\_` 生成 U+005F 字面下划线而非下标；`\ln/\log/\exp/\sin/\cos/\tan` 输出有限函数名并复用现有 p 样式。不将它们加入普通文本命令表或裸数学扫描；默认样式、显式 b/i、text 空格和脚本原子保持。
- 已观察语法：数学边界内的 `\_`、`\%` 保留字面下划线和百分号，`\eta` 写入希腊字母 η；不因此扩大保守裸数学扫描器的命令集或改变历史 occurrence 身份。
- 冲突/例外：不是完整 TeX 引擎；matrix/cases/align、自定义宏等安全降级，不新增 TeX/AI/图片服务。不能只用零残留证明数学语义正确。
- 闭合的无基底纯脚注标记（如 `$^{(1)(2)}$`）用 `semantic_runs` 输出原生 Word 上标，保留括号编号及组间空白。含基底的一般数学表达式继续使用 OMML。输出证据校验 `w:vertAlign`、文字和原位置。
- 若旧公式扫描把空白分隔的前一词收进同一来源范围，新输出依次写普通文字和上标 run，认证仍使用原范围及原字节摘要。旧图注、表题、表注按已校验的出现位置重放当时的 OMML 或保真降级。报告核验仍包括来源、锚点、顺序和实物输出。
- 禁止：全局删反斜杠/dollar/空格；将含分式整段自然语言转为数学；公式编号静默丢失；建立第二套解析器。
- 自动验证：`tests.test_formula_literal_support` 的精确字符/六函数、正式三入口、样式与边界直接回归；既有入口为 `tests.test_formula_rendering`、现有 renderer 公式矩阵、`tests.test_formula_translation_boundary` 合成 MinerU→IR→fake translation→原生表格 DOCX。
- 样本证据：committed 精确结构单测与合成链路；external 样本/Word 签字按任务记录分层，不冒用历史验收。
- 来源/取代：RND-502 v2；取代 parser 位于 text_renderer 和 tag 静默丢弃的旧行为；任务 `10-31-formula-literal-minimal` 仅在共享 parser 补齐两个转义和六个函数，不迁入旧 parser 或字体上下文。

### MATH-003 解析失败保持原式且降级可审计

- 状态：`enforced-tested`
- 输入信号：非空数学中的未知命令、畸形语法、不支持结构或不能证明安全的归一化。
- 正式 owner：共享 `FormulaRenderResult` 与 renderer 单次 context；`docx_quality.py` / `render_evidence.py` 校验最终字节。
- 预期输出：原位置 literal run 写 `【公式降级，需复核】` 加逐字原式，mode=`text_fallback`、warning=`formula_text_fallback`；reason 仅 `unsupported_command/invalid_syntax/unsupported_structure/unsafe_normalization`。原式不再按 HTML 解析或术语替换。合法 semantic sub/sup 内 b/i 和换行保留原生样式；未闭合/错配 HTML 为 invalid_syntax，嵌套脚本或 semantic 脚本包裹显式/裸 TeX 数学的未支持组合为 unsupported_structure，整式降级，不能丢掉外层脚本。
- 字面下划线例外：先验证公式报告并通过 `_formula_ranges` 核对锚点、覆盖、mode 和输出 hash，再只按 mode=omml 的 m:t 在原残留字符串中的位置豁免纯字面下划线匹配。原正则、实际文字和诊断文字保持；普通 w:t 同值文字不获豁免。匹配本身含反斜杠或紧邻前置反斜杠时仍检查，例如 `$Noise\_$\unknown` 输出后的原始 `_\unknown` 残留不得隐藏。其他命令、dollar/caret、无报告旧路径、未登记对象及损坏绑定保持原检查，不能全局跳过 m:t。
- 源字面标识符：正式聚合证据核对完整公式来源清单与物理报告后，按共享数学边界从源 IR 收集 `4V_VDD`、`file_name` 等整词标识符，只豁免该词范围内的下划线匹配；独立 `_RMS`、花括号脚本、上标、命令与美元数学残留继续检查。无报告旧路径不使用词汇白名单。
- 冲突/例外：空源仍按输入完整性失败；缺内容、锚点或输出绑定损坏仍失败关闭。仅在报告、可见提示、原式与预期输出一致的受控区域允许原始 TeX；其他残留保持 `docx_latex_residue:*`。旧无报告 analyzer 仍保留原残留字段，不伪造通过。
- 历史重放：parser 扩展后，旧表格 cell、表题与表注仍按已认证报告中对应 occurrence 的降级模式重放固定提示和逐字源；先验证全源覆盖与物理输出，再逐叶核对来源、边界、锚点次序和完整消费次数。只在独立 scratch part 安装重放入口，结束或异常时清理；正式写入和并发渲染不受影响。不能用当前 parser 的新能力否定旧的合法降级产物，也不能照抄实际输出作为预期值。
- 禁止：失败删公式/空段落；用 broad catch 把 XML/文件/程序错误变成降级；将 warning 塞进 fatal flags；为清残留放宽全局扫描。
- 自动验证：`tests.test_formula_literal_support` 的认证范围/同值正文/跨范围命令、失败降级、篡改与旧产物直接回归；既有入口为 `tests.test_formula_rendering` 的失败原因、精确保真和篡改测试；`tests.test_document_job_result_persistence` 的三入口恢复与质量投影；`tests.test_formula_rendering_compatibility` 覆盖旧降级、来源错配、重复公式次序、篡改、正文残留与已认证 OMML 反例。
- 样本证据：合成失败公式与当前本地报告；真 Word 视觉签字另行记录。
- 来源/取代：RND-502 v2；将原普通文本回退升级为有提示、逐式证据与预期输出绑定的受控文本降级；任务 `10-31-formula-literal-minimal` 保留报告版本和历史降级验证，只对认证 OMML 的合法字面量窄处理。

## 6. 样式、页眉页脚与质量门禁

### STYLE-001 模板配置优先且版本合同独立

- 状态：`enforced-tested`
- 输入信号：绑定模板 DOCX、layout config、document language 和 subscript/terminology config。
- 正式 owner：`app/services/renderer/word_renderer.py::_open_document`、`::_load_template_config`（渲染器外部调用方——如发布来源核验——只经公开入口 `::load_template_resources` 取得版式配置与 logo 路径）；`app/services/renderer/template_config.py`；版本/API owner 见 [模板布局配置合同](./template-layout-configuration.md)。
- 预期输出：renderer 清空模板 body 但保留 sectPr 和模板 header/footer，应用绑定版本的页面、段落、表格、字体及术语配置；发布版本不可变性不在本文重复定义。
- 冲突/例外：模板决定 Word 样式和绝对页面设置，源 layout 决定内容顺序、分栏和方向；显式空字体值保留继承语义。
- 禁止：为适配 PDF 修改已发布 seed；在 renderer 猜另一套 schema；让源 bbox 覆盖模板字体/边距。
- 自动验证：`tests.test_template_layout_config_schema.TemplateLayoutConfigSchemaTests.test_real_seed_matches_editor_and_renderer_contract`、`.test_published_v2_hash_is_immutable`、`.test_legacy_font_fields_are_completed_without_overwriting_explicit_empty_values`；renderer 配置测试见 PAGE-001/TEXT-001。
- 样本证据：Golden 历史验收绑定旧 commit，不能证明当前版本；当前无模板组合视觉基线。
- 来源/取代：`template-layout-configuration.md` 和 commit `32edca58`。

### STYLE-002 页眉页脚优先级与 section 限制

- 状态：`implemented-gap`
- 输入信号：模板已带 decoration、配置 `header/footer.enabled`、自定义 footer 文本，以及 IR 的 page_header/page_footer/page_number blocks。
- 正式 owner：`app/services/renderer/page_layout_renderer.py::_apply_header_footer`、`::_render_page_decoration`、`::_resolve_decoration_font`。
- 预期输出：配置禁用时保留模板 decoration；显式自定义 footer 高于源 footer；未自定义时才允许源 decoration 写入 section，并继承配置/legacy/template font 次序；后续 section 沿用 Word 标准 relationship 继承，不复制 header/footer relationship。
- 冲突/例外：Word decoration 属于 section；相同方向源页共享 section 时，当前逐页写源 header/footer 会互相覆盖，只剩该 section 最后一次内容，源 header 也可能覆盖 `_apply_header_footer` 先写入的配置 header 文本。正式本地请求的 `use_mineru_header_footer` 当前也未传入 renderer，不能视为有效开关。
- 禁止：声称支持每个同向源页不同页眉；在自定义 footer 后再写源 footer；把未消费的 request 字段写成已实现行为。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_render_to_bytes_preserves_template_decorations_when_config_disabled`、`.test_render_to_bytes_writes_native_custom_footer_and_ignores_source_footer`、`.test_extracted_decorations_keep_normal_style_and_legacy_font_inheritance`、`.test_decoration_font_resolution_preserves_explicit_empty_and_fallback_order`；没有同 section 多源页不同 header 的正式测试。
- 样本证据：SC2167 自定义 footer 为 external historical evidence；源页 header 逐页差异无样本门禁。
- 来源/取代：归档任务 `08-18-fix-layout-formula-image-caption`；当前代码审计补充 section 覆盖和未消费开关缺口。

### STYLE-003 四类字体槽独立写入

- 状态：`enforced-tested`
- 输入信号：eastAsia/legacy font、ascii、hAnsi 和 complex script 字体配置，包含显式空值。
- 正式 owner：`app/conversion/docx_rules/run_fonts.py::apply_run_fonts`；`app/services/renderer/text_renderer.py::_apply_run_style`；`app/services/renderer/page_layout_renderer.py::_resolve_decoration_font`。
- 预期输出：分别写入 eastAsia、ascii、hAnsi、cs 槽；缺少新槽时回退 legacy font，显式空值保持继承，不被默认值覆盖。
- 数学字号：OMML run 按正文、表题或紧凑表格的有效 `font_size` 写入 `w:sz` / `w:szCs`，位于 `m:rPr` 之后、`m:t` 之前；显式空值继续继承。数学字体和数学语义样式保持原规则，不以写入字号为由修改源表达式或缩小到配置下限之外。规范依据见 [OOXML 数学 run](https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.math.run?view=openxml-3.0.1)。
- 冲突/例外：字段 schema/version 属于模板配置合同；本文只约束最终 run 输出。
- 禁止：只写 eastAsia 造成西文/公式字体漂移；用 truthy 判断覆盖显式空值；在表格/页眉维护独立字体逻辑。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_seed_config_declares_western_and_complex_fonts_for_all_text_groups`、`.test_render_to_bytes_writes_configured_body_header_and_footer_font_slots`、`.test_decoration_font_resolution_preserves_explicit_empty_and_fallback_order`。
- 样本证据：无当前跨 Word/WPS 字体视觉基线。
- 来源/取代：commit `5d4a02d7` 与模板 v2 合同。

### STYLE-004 正式入口必须绑定明确模板配置

- 状态：`enforced-tested`
- 输入信号：本地正式 CLI/adapter 的显式 template/layout config、缺省参数与 `no_template`，以及线上已固化 Template Version。
- 正式 owner：本地默认资源选择由 `scripts/dev/formal_mineru_conversion.py::run_conversion` 负责；默认路径来自 `app/core/config.py::Settings`；带资源快照的正式任务由 `WordRenderExecution._resolve_render_resources()` 与 `JobResourceSnapshotService.materialize_render_resources()` 负责；无快照的历史任务沿用 `TemplateReadService.resolve_template_version()`。
- 预期输出：本地显式路径优先；省略时使用当前 `Settings.default_template_path/layout_config_path`，`no_template=true` 只禁用 DOCX 模板而不禁用 layout config。本地所需默认资源不存在时显式失败，不以空配置继续；共享 renderer 只消费调用者传入路径，线上版本缺失/损坏继续失败关闭，不回退 bundled 配置。
- 冲突/例外：`DocumentIRWordRenderer` 的低层 `template_path=None/config_path=None` 仍表示无模板/空配置；字体安装由目标系统负责。可见 Word 文本受 STYLE-003 四槽约束，OMML 公式由独立 `m:mathFont` 控制。
- 禁止：省略本地参数时静默使用空 `TemplateConfigPackage`；在 renderer 读取全局 Settings；以本机字体别名改写已发布 seed；把 OMML run 错计为缺少段落字体槽。
- 自动验证：`tests.test_conversion_sandbox_dev_tools.LocalMinerUConversionCliTests.test_formal_adapter_converts_minimal_mineru_package_to_openable_docx`、`.test_formal_adapter_resolves_default_explicit_and_no_template_resources`；既有显式配置四槽测试继续保护 renderer。
- 样本证据：CM4112 新候选省略 template/layout config 后，666/666 个可见 `w:t` run 写入 `宋体/Arial/Arial/Times New Roman`，OMML 仍独立；WPS GUI 选中标题时显示请求字体“宋体”，同时提示“缺失字体”，WPS CLI 仍有单位/公式替换字符。本机字体安装边界不改写配置。完整记录见当前任务 `research/cm4112-validation.md` 与 `research/font-config-root-cause.md`。
- 来源/取代：模板布局配置合同中“本地当前内置配置指向 v2”的既有要求；补足正式 local adapter 的缺省绑定缺口。

### QUALITY-001 DOCX 结构证据与风险标记

- 状态：`enforced-tested`
- 输入信号：生成的 DOCX bytes/file 以及 DocumentIR/layout plan。
- 正式 owner：`app/services/renderer/docx_quality.py::analyze_docx_quality_bytes`、`::build_docx_quality_flags`；`app/services/renderer/render_evidence.py::build_renderer_evidence`。
- 预期输出：记录可编辑段落/表格、heading、numbering、TOC clue、keepNext、表头/cantSplit、宽表、横向节、图片和 LaTeX residue 等 OOXML 指标，并对无可编辑内容、图片化、手写列表、静态目录、未样式化标题、公式残留等风险生成 flag。
- 来源感知诊断：只有图片报告完整认证后，其 annotation 物理锚点才可从正文标题候选中排除；图片说明不按 `Figure` 或括号文本猜测，不改变显式 IR heading 与实际 heading 的计数核对。未认证说明和真实无样式正文标题仍走既有诊断；严格图片分组的不确定提示保留。
- 质量版本与恢复：非空正式质量结果记录 `analysis_version=docx-quality/v2`；无版本历史字典按原算法完整重算并逐值比较，未知或空版本拒绝。空分析结果保持 `{}` 与 `docx_quality_unavailable`，版本标记不得把不可用结果包装成成功。新质量版本落盘后，回退必须保留兼容 reader；文件、prepared receipt、当前及历史复核绑定、发布快照均在版本检查范围内。
- 模板符合性：`WordRenderResult.template_conformance` 使用实际输入和最终 DOCX 生成 `template-conformance/v1`。按有效 Section 引用核验未覆盖一侧的装饰与媒体 SHA-256，已覆盖一侧校验输出关系。清除多节模板正文前固定末节生效的继承引用。报告失败并入既有质量门。历史缺字段保留原认证，已存报告重验产物及模板/配置身份。事件和管理文件摘要只投影布尔状态、计数和受控码，私有哈希留在证据。专项回归为 `tests.test_template_conformance`、`tests.test_template_package_contract`。
- 冲突/例外：指标或 flag 只证明包内结构，不证明 Word 实际页数、溢出、栏平衡、表格不挤压或图片清晰；`wide_table_count`/`landscape_sections` 当前不会自动形成方向风险 flag。
- 禁止：把 `quality_flags=[]` 当作视觉验收通过；把“可打开”当作质量通过；用 analyzer 指标替代真客户端排版。
- 自动验证：`tests.test_golden_sample_manifest.GoldenSampleManifestTests.test_docx_quality_analysis_reads_ooxml_structure_without_python_docx`、`.test_docx_quality_flags_obvious_word_semantics_risks`、`.test_docx_quality_analysis_flags_image_only_docx`；`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_renderer_evidence_summarizes_layout_and_docx_quality`；`tests.test_formula_rendering_compatibility` 与 `tests.test_image_group_rendering` 覆盖字面标识符、真实残留、图注来源认证、真实标题、空分析、旧新质量重放与未知版本拒绝。
- 样本证据：线上 worker 持久化 evidence；只有 `blocking_quality_flags` 触发失败关闭，既有非阻断 `quality_flags` 仍允许成功并进入人工复核。2026-10-30 线上新任务 `docjob_142032db0e33` 的实际产物经 WPS 全部 7 页逐页核对，字面标识符残留和图注标题误报均为 0，70 处原生公式无降级；严格图片分组的不确定提示仍保留。实际 DOCX SHA256 为 `05b105294b831df21810eb6e875a55a888fa2917709fcef95137f59117536f5b`；这是该外部样本的 WPS 验收，不替代其他样本或客户端的验收。
- 来源/取代：commit `32edca58` 的 OOXML evidence 合同。

### QUALITY-002 样本证据必须分层

- 状态：`implemented-gap`
- 输入信号：Golden manifest、component MinerU manifest、验收记录、外部本地文件和历史报告。
- 正式 owner：`tests/fixtures/golden_samples/manifest.yaml`、`tests/fixtures/component_pdf_samples/manifest.yaml` 的治理合同；执行入口 `scripts/dev/run_component_pdf_regression.py::run_regression`。
- 预期输出：明确区分 committed runnable fixture、committed PDF 但执行依赖外部环境、external evidence 和 historical evidence；空验收模板不算验收记录，旧 commit 的 signoff 不证明当前版本。
- 冲突/例外：Golden governance tests 证明清单库存和签字协议，不证明 4 个 PDF 已被当前 renderer 转换；component runner 只证明最小包成功/可打开。`external`/`historical` 的分类目前仍依赖规范和 reviewer 纪律，没有自动化 owner 阻止错误升级证据层级。
- 禁止：把 `${DEVELOPER_HOME}` 文件、`tests/tmp` 未跟踪报告或历史哈希写成长期门禁；把 manifest 的 acceptance focus 写成已通过断言。
- 自动验证：`tests.test_component_pdf_sample_governance.ComponentPdfRegressionRunnerTests.test_regression_runner_converts_committed_minimal_mineru_sample`；`tests.test_golden_sample_manifest.GoldenSampleManifestTests.test_manifest_defines_required_sample_coverage`、`.test_current_sample_inventory_reports_four_runnable_samples`、`.test_admin_manual_signoff_requires_matching_job_and_docx_hash`。
- 样本证据：committed：OPA228 P1/P2/P6/P7 PDF、OPA228 P1 最小 MinerU 包；external：SC2167、CM4112/CM4114、TPL51200、BL0942、RS2G04；historical Golden 4/4 绑定旧 commit `20d496e...`。
- 来源/取代：Golden/component 样本 README、manifest 和归档 acceptance audit；取代把一次性本地结果写成当前回归通过。

### QUALITY-003 版式行为变更必须过冲突与整文档视觉门禁

- 状态：`planned`
- 输入信号：任何改变分页、分节、分栏、表格、图片尺寸、字体/边距或公式文本长度的正式 owner 修改。
- 正式 owner：尚无自动化 owner；治理入口为本文“规则变更流程”，现有 Golden 回归和 component runner 只能提供部分基础设施。
- 预期输出：先运行受影响规则的正式单测，再运行冲突矩阵共同回归；用正式入口生成 committed 样本/受影响 external 样本，并在 Word/WPS（必要时 LibreOffice 辅助）检查实际页数、空白页、关键内容组落页、表格挤压、栏平衡和图片清晰度，记录当前 commit/hash。
- 冲突/例外：不默认要求 PDF 与 Word 页数完全一致；但页数变化和内容溢出必须解释并人工判断，不可被局部 OOXML 断言掩盖。
- 禁止：只凭一个新 PDF 或局部单测通过合并结构性布局变更；用 LibreOffice 单一结果替代 Word/WPS；旧验收记录跨 commit 复用。
- 自动验证：当前无整文档分页/视觉自动门禁。Golden preflight/signoff 测试只验证治理协议，component runner 只验证可打开。
- 样本证据：R6/R7 后 CM4112 候选经 LibreOffice 26.2.4.2 得到 23 页，图 33/“工作原理”分别位于第 14/15 页；WPS CLI 与 WPS 12.1.26055 GUI 均为 20 页，图 31～33 及完整题注位于第 12 页，“工作原理”直接从第 13 页开始，旧 `±/18V)` 碎片极稀疏页消失。WPS 仍提示“缺失字体”，CLI 仍存在单位/公式替换字符。由于 GUI 未逐页放大复核全部 20 页，且 LibreOffice/WPS 仍有 23/20 页客户端差异，本规则保持 `planned`，不能写成整文档视觉通过。完整边界见本任务 `research/cm4112-validation.md`。
- 来源/取代：本任务 PRD；明确补上 `674ce937` 后局部测试通过但整文档负优化的缺口。

### QUALITY-004 输入丢失与质量 flag 不得伪装成功

- 状态：`enforced-tested`
- 输入信号：有 source inventory 的 v2 source→IR 对账，及任意 DocumentIR→layout→DOCX 渲染结果。
- 正式 owner：source→IR 由 `app/services/document_ir/integrity.py`；IR→layout/DOCX evidence 由 `app/services/renderer/render_evidence.py`（构建）与 `app/services/renderer/render_evidence_validation.py`（发布前完整性门）负责；发布边界由正式本地 adapter 和 `DocumentJobExecutionService` 负责。
- 预期输出：evidence 同时记录 expected、actual、差值和稳定 `blocking_quality_flags`。可见 body block 必须且只能进入 layout 一次；每个可渲染 image 和 v2 显式 heading 必须分别对应 DOCX drawing/heading；表格按实际 RenderPlan 的逻辑表输出单元对账，逐源片段仍须唯一消费并留证。原生逻辑表对应 Word table，非编辑占位对应 drawing，分别认证，不要求每个源 table block 各有独立 Word table。确定性丢失失败关闭：source→IR 在线任务归类 `document_ir_failed`，IR→DOCX 归类 `render_failed`，本地不发布最终 DOCX。
- 冲突/例外：LaTeX residue、实际分页、栏平衡、清晰度和其他现有 `quality_flags` 仍是非阻断人工复核风险；旧 IR 无 inventory 时只跳过 source 对账，不能跳过 IR→layout/DOCX 对账。
- 禁止：把全部 quality flags 升级为 fatal；先写入/上传最终 DOCX 再检查；吞掉完整性异常或返回伪成功。
- 自动验证：`tests.test_document_ir_word_renderer_layout.DocumentIRWordRendererLayoutTests.test_renderer_evidence_blocks_missing_layout_drawing_and_table`；`tests.test_conversion_sandbox_dev_tools.LocalMinerUConversionCliTests.test_formal_adapter_does_not_publish_docx_when_renderer_integrity_blocks`；`tests.test_fastapi_jobs_backend.FastAPIJobsBackendTests.test_document_job_integrity_gates_fail_before_ir_or_word_publication`。
- 样本证据：CM4112 当前 external 样本 expected/actual 为 53/53 drawings、8/8 tables、18/18 headings，`blocking_quality_flags=[]`；旧候选 15 drawings 的确定性丢失现会被阻断。
- 来源/取代：当前正式代码/调用链审计发现。

RND-502 补充：`formula_text_fallback` 是内容完整、可见、可审计的 warning，不是 fatal。新报告中的源/锚点/预期输出投影不一致属于确定性完整性失败，必须阻断新候选；receipt 后损坏按 uploading/oss_failed 保留选件，不重渲染掩盖。详细版本合同见下方 RND-502 场景。

## 7. 冲突优先级矩阵

| 冲突 | 基础规则 | 优先规则/裁决 | 必须共同保护的回归 |
|---|---|---|---|
| 同方向自然流 vs 章节/表格组起页 | FLOW-001 | FLOW-002 只对非首页页顶 heading、captioned table、table context 的真实段落设置 `pageBreakBefore` | SC2167 无 blank body pages；CM4112“工作原理”和独立表格组起页；整本文档页数变化须解释 |
| 自然流 vs 长表跨页 | FLOW-001 | FLOW-003 的 `tblHeader`/`cantSplit` 与 Word 自然分页；不得恢复逐源页硬分页 | CM4112 第 3/4 页、SC2167 长表不挤压且无空白页 |
| 源页方向 vs 宽表 | PAGE-001 | 源 page 方向事实优先，未声明时才比较宽高；宽表本身不触发横向 | OPA228 P7 portrait wide table；真实 landscape page |
| 普通原生双栏 vs 成对图片 | COL-002 | COL-003 对严格图片组使用无边框布局表格 | 左→右阅读顺序、多 annotation 不错配、SC2167 图片网格 |
| 双栏 vs wide/局部单栏 | COL-001 | wide block 与真实单栏 gap 留在单栏 region；仅实际 band 进入双栏 | OPA228/CM4112 首页内容顺序与表格宽度 |
| 模板绝对样式 vs 源版式 | STYLE-001 | 模板决定纸张/边距/字体；源 IR 决定内容语义、相对布局和方向 | 模板版本测试 + PAGE/COL/FLOW 共同回归 |
| 模板/自定义 decoration vs 源 decoration | STYLE-002 | 配置禁用保留模板；显式自定义 footer 高于源 footer；同 section 逐页源 decoration 及源 header 覆盖配置 header 是已知缺口 | 模板继承、自定义 footer PAGE field、同向页不同 header 缺口样本 |
| 可编辑结构 vs 源像素外观 | TABLE-001、FIELD-001、FIELD-002 | 原生 table/TOC/SEQ/REF 优先，但不得改变内容顺序或静默丢失 | OOXML 结构 + Word/WPS 视觉检查 |
| 源 span 保真与参数列归属风险 | TABLE-001、TABLE-005 | 保留原生可编辑 span，报告疑似项并要求对当前结果和证据确认 | SN74AC244 双包与 OPA228 P7 的 Grid/OOXML、当前和过期确认 |
| 数学归一化 vs 普通正文保真 | TEXT-003 | 所有共享文本入口都会归一化，但只允许证据充分的 TeX 模式改写；OMML 限于数学边界/整段公式，普通路径/UNC 保持，失败按 MATH-003 可见 | CM4112 公式矩阵 + 普通反斜杠正文 |
| 富文本题注 vs 多条真实 annotation | TEXT-004 | flat rich-node list 是一条逻辑题注；string list/多个 nested groups 保持多条，renderer 不重猜边界 | v2 rich chart/table caption + 多题注负例 + COL-003 + WPS 图 33 |
| 正式入口默认配置 vs 版本化配置 | STYLE-004 | 本地 adapter 省略参数时使用 Settings 当前默认；线上只用固化 Template Version，renderer 无全局 fallback | local 缺省/显式/no-template + 线上模板版本 + STYLE-003 四槽 |
| 尾页清理 vs 内容保真 | INPUT-003 | 实质内容保真优先；过滤必须同时满足末页、CTA、视觉资产和无实质结构 | 保守负例 + SC2167 external evidence |
| OOXML 指标 vs 实际视觉质量 | QUALITY-001 | QUALITY-003 的当前 commit 真客户端验收决定视觉结论 | CM4112 21→23 页负例；表格/栏/图片实际排版 |

## 8. 规则回归矩阵

“自动测试”列只列正式 converter/renderer/pipeline 证据；legacy characterization 不计入。

| 规则 | 正式 owner 层 | 自动测试层 | Committed 样本 | External/人工证据 | 当前缺口 |
|---|---|---|---|---|---|
| PIPE-001、INPUT-001、INPUT-004 | formal adapter、MinerU package/converter | conversion sandbox、converter layout、component runner | OPA228 P1 最小 MinerU v2 包 | 无 | fixture 不含表格/图片/公式/双栏；runner 只断言可打开 |
| INPUT-005、FLOW-003 | layout signals、共享占位符规则、converter | converter layout | 无 | `docjob_cfcdfa737312` external failure ZIP | 无 committed 真 MinerU 包；原用户 ZIP 仅作临时只读回归 |
| PIPE-002、IR-001 | models、layout plan、renderer | IR contract、converter/renderer layout | 无复杂 IR 基线 | 线上合成 worker | 无当前真样本 IR snapshot |
| INPUT-002 | package extraction、artifact validator、formal adapter | 已接受依赖的ZIP/path/坏JSON/资产/报告边界及converter测试 | OPA228 P1 正常包与中性负例 | 无 | 不代表线上真实存储或Word视觉 |
| INPUT-003 | shared content rule、converter | conservative/filter converter tests | 无 | SC2167 historical | 无 committed 宣传尾页包 |
| IR-002、PAGE-001、PAGE-002 | layout signals、section setup | converter/renderer layout | OPA228 PDF 仅作为输入资产 | CM4112 external | 没有当前真实纵横向/页数视觉基线 |
| IR-003、IR-004、QUALITY-004 | integrity、converter、renderer evidence、正式发布边界 | converter/IR contract/renderer/formal adapter/document job | 无 | CM4112 当前 external 对账 | 无 committed 含 chart 的 MinerU fixture；实际分页不属于阻断计数 |
| TABLE-004 | 原生表规划、placeholder 来源/crop、typed table evidence | 无效 HTML/缺源拒绝、续表/方向、三类资产消费 | 合成 MinerU 表格包与有效 PDF | 线上基底缺 CLI 实证；隔离镜像实际 Poppler 裁图 | 非编辑占位仍质量阻塞；合成探针不代替 Word/WPS 视觉验收 |
| TABLE-005 | table validator、表格质量投影、复核与发布 | 受控定位、旧报告复验、内部草稿及确认有效性 | OPA228 P7 PDF | SN74AC244 两份 v4 ZIP、OPA228 保存包 | 真实样本缺可信单元格 bbox；本规则覆盖跨列歧义 |
| FLOW-001、FLOW-002 | renderer page loop、semantic break | renderer layout | 无 | SC2167、CM4112 external | 无跨客户端实际落页自动断言；完整文字栏流已覆盖实际分页目标，混合区域组合仍需视觉验收 |
| FLOW-003、TABLE-001、TABLE-002、TABLE-003 | layout signals、table renderer | converter/renderer table tests | OPA228 P6/P7 PDF 未执行 | CM4112、SC2167 external | continuation height 无消费者；无表格挤压/跨页视觉门禁 |
| COL-001、COL-002 | layout plan、renderer columns | renderer layout | OPA228 P1/P2 PDF 未执行 | CM4112 当前 LibreOffice/WPS、SC2167 external | 无自动 Word/WPS 栏平衡断言；WPS 分页仍与 LibreOffice 不同 |
| COL-003、IMAGE-001、IMAGE-002、IR-005 | image plan/writer/evidence、converter/reconciler | 阈值/比例/OOXML变换/注释/三恢复入口/B1及源安全负例 | 可靠图5/6、24/25合成ZIP、中性非方图、已接受去标识不确定caption-pair | SC2167 historical；本轮LO26.2.4.2辅助预览 | Microsoft Word更新字段前后及部署预览待验；无真实专有ZK全册签字，不承诺源图清晰度 |
| TEXT-001、TEXT-002、TEXT-003、TEXT-004 | converter caption owner、text renderer、shared semantics | converter/renderer layout、shared text characterization | OPA228 P1 最小包 | CM4112 当前 heading 18/18；图 33 单题注与 WPS GUI 关键页；OPA228 historical signoff | component runner 未断言 heading/list/unit focus；无 committed 富文本 caption 包 |
| FIELD-001、FIELD-002 | text renderer、render context | renderer layout | OPA228 P2 PDF 未执行 | SC2167 external | 字段更新和视觉仅客户端可确认；SEQ 更新可能重排非 1 起始/跳号编号 |
| FIELD-003、STYLE-002 | renderer header/footer | custom footer/template tests（部分） | 无 | SC2167 historical | 纯页码无 PAGE field；同 section source header 覆盖；adapter 开关未消费 |
| MATH-001、MATH-002、MATH-003 | converter、共享 formula owner、单次 render context、analyzer/evidence | 精确公式结构/输出篡改/翻译边界/三恢复入口与并发测试 | 合成 MinerU→IR→fake translation→原生表格 DOCX；无专有 MinerU 公式包 | CM4112、RS2G04 external；当前本地证据见 RND-502 validation | 有限 TeX 子集，复杂结构受控降级；合法简单 tag 已保留编号；当前真 Word 视觉签字仍待验 |
| STYLE-001、STYLE-003、STYLE-004 | formal adapter、renderer/template config/fonts | template schema、formal adapter、renderer layout | 模板 seed 与 OPA228 PDF | CM4112 当前四槽与 WPS 请求字体/缺失字体边界；Golden old-commit signoff | 目标系统未安装精确宋体/Cambria Math；OMML 字体独立 |
| QUALITY-001、QUALITY-002 | analyzer/evidence、sample governance | Golden/component governance | 4 个 OPA228 PDF + 1 个最小 MinerU 包 | 历史/外部样本分层 | Analyzer 不测实际分页；Golden 当前不离线 deterministic；外部/历史层级未自动强制 |
| QUALITY-003 | 尚无 | 无整文档视觉自动门禁 | 仅输入资产 | CM4112 当前 LibreOffice/WPS 有界记录 | 图 33 碎片稀疏页已消失；仍无 WPS GUI 全 20 页、自动栏平衡/清晰度门禁，LibreOffice 与 WPS 为 23/20 页 |

## 9. 规则变更流程

1. 先找到受影响规则 ID；没有稳定通用规则时新增 ID，不以 PDF 型号命名。
2. 在改代码前更新输入信号、唯一 owner、冲突和回归矩阵；产品意图不明确时标 `planned`，不得把当前 bug 写成合同。
3. 只修改正式 owner；调用者只传递合同需要的数据，不复制规则。复用 legacy 目录中的 parser/纯函数时，必须由正式链路测试证明。
4. 先运行该规则最小正式测试，再运行冲突矩阵中的共同回归。共享布局/文本/表格 owner 变更必须检查所有行为不同的正式调用路径。
5. 使用正式入口生成受影响的 committed fixture 和必要 external sample；记录当前 commit、输入/输出 hash、工具版本和验收结论。
6. OOXML analyzer 用于结构检查；Word/WPS 用于最终分页和视觉判断，LibreOffice 可辅助但不得替代 Word/WPS 特有字段/栏行为。
7. 只有证据随当前版本更新后才能提升状态；单个新 PDF 通过不能覆盖旧样本失败。若出现整文档回退，先回到冲突矩阵和共同 owner，不继续堆叠型号特例。

## 10. 非权威 legacy runtime 历史附录

本节只记录差异和迁移线索，不定义正式输出。下面的 legacy tests 除非测试的是被正式链路直接复用的纯函数，且同时有正式 renderer 测试，否则不能提升任何规则状态。

| 历史 owner/证据 | 历史行为 | 对应正式规则/历史行为状态 | 迁移或取代结论 |
|---|---|---|---|
| `app/conversion/runtime/input_adapter_runtime.py` 与 `tests.test_input_adapter_characterization` | legacy/v2 输入、页面清理、visual block 适配 | INPUT-001/003/004 已由正式 converter 测试；其余 `historical` | 不迁移编排；共享 `docx_rules` 纯函数由正式测试证明后使用 |
| `app/conversion/runtime/page_layout_runtime.py` 与 `tests.test_page_layout_characterization` | 页面分区、TOC continuation、dense visual page、1×2 或 section 布局 | PAGE-001/002、FLOW-001/002、COL-001/002 | 旧页面 renderer 已取代；dense visual/appendix 细分没有正式证据时保持 historical |
| `app/conversion/runtime/page_flow_runtime.py` 与 `tests.test_page_flow_characterization` | 基于估算高度为 heading/table unit 规划分页 | FLOW-003 `implemented-gap` | 正式 renderer 未迁移页高估算；不得把 legacy 测试写成当前长表已解决 |
| `app/conversion/runtime/table_render_runtime.py` 与 `tests.test_render_table_from_html_characterization` | legacy 长表拆分、caption、table writer | TABLE-001/002/003 | writer 非权威；`table_html_parser.py` 是正式 renderer 当前实际依赖，但 legacy writer 测试仍不算正式证据 |
| `app/conversion/runtime/text_rendering.py` 与 `tests.test_text_render_characterization` | legacy paragraph/TOC/title/list writer | TEXT、FIELD、MATH、STYLE 正式规则 | writer 非权威；指向 `app/conversion/docx_rules/text_semantics.py` 的共享纯规则测试只能作为补充证据 |
| legacy static TOC/caption/page number | 静态点线、普通题注或静态页码 | FIELD-001/002 已取代；FIELD-003 尚有纯页码缺口 | 不恢复静态字段；缺口进入正式 owner 后续任务 |
| legacy 每源页硬分页 | 物理页与 Word 页一一硬切 | FLOW-001/002；历史行为为 `superseded` | commit `5d4a02d7` 明确取代；章节/表格组只走 FLOW-002 |
| legacy 固定/最小图片宽度 | 以固定尺寸提高可见性 | IMAGE-001；历史行为为 `superseded` | 正式 renderer 使用 bbox 相对宽度；清晰度问题应通过真实图片样本处理 |
| legacy 1×2 布局表格 | 用表格模拟正文双栏或图片对 | COL-002/003；历史行为为 `superseded` | 普通正文用原生栏；严格图片组按RND-503使用无边框布局表格 |

## 11. 已确认但本任务不修复的产品缺口

- `DocumentIRBlockLayout.continuation_heights` 在正式转换中写入，但 renderer 没有消费者；不能证明续表高度已影响分页。
- 同方向源页共享一个 section；反复写源页 header/footer 会覆盖为该 section 最后一次内容，源 header 也会覆盖同 section 中先写入的配置 header 文本。
- `FormalMinerUConversionRequest.use_mineru_header_footer` 当前未被 `_render_document` 消费。
- footer 仅启用页码、没有左右文字时，当前输出静态“第  页”而不是 `PAGE` field。
- 无效/缺失 table HTML 且 `block.text` 与 caption 相同时，当前会重复输出题注。
- 多套 MinerU 结果共存时，content list 与 layout JSON 没有绑定同一结果根目录；资产路径则按 `mineru_package.resolve_asset_path` 精确绑定，多义时以 `ambiguous_asset_reference` 拒绝，不按 basename 择首。
- heading-like paragraph 的样式推断不会获得显式 heading 的 `keep_with_next` 和页顶语义分页。
- 双栏页的语义分页目标在栏重排前选取；目标位于右栏时，`pageBreakBefore` 可能出现在已渲染的左栏内容之后。
- v2 无显式 page size 时会使用 A4，可能覆盖 DOCX 模板自身的非 A4 页面尺寸。
- TOC 只保留一个原生字段并按合同抑制后续静态目录项，但尚无 Word/WPS 更新后目录内容的当前验证；SEQ 未使用 `\\r` 保留源编号，Word 更新字段后跳号/非 1 起始题注可能被重新编号；源 `page_number` block 仍只是普通页脚文本。
- RND-502 已支持简单 tag 可见编号；复杂或不完整 tag 必须整式受控降级，不能静默消费编号。
- 新翻译入口以 `annotations-v1` 处理 captions 与 footnotes；无 scope 的历史源件继续按旧范围读取，可能保留原文注释。范围和回填要求见[翻译完整性合同](./translation-integrity-validator.md)。
- `build_docx_quality_flags()` 只记录结构风险；线上任务当前不会仅因这些 flags 自动失败。
- 没有当前版本的整文档页数、空白页、实际落页、表格挤压、栏平衡和图片清晰度自动门禁；CM4112 最新 external 结果已证明局部测试不足。

## RND-502：公式报告与结果绑定的可执行合同

### 1. 范围与触发

修改公式解析、混排、renderer/evidence 或新报告恢复时适用。该机制证明写入保真，parser 数学正确性仍由精确节点测试保护。

### 2. 接口

- `render_to_result(...) -> WordRenderResult`：返回同次 DOCX、计划、块证据、`renderer_content_contract_version`、`formula_source_coverage` 和公式/图片报告；旧 `render_to_bytes(...) -> bytes` 委托同一核心。旧 `DocumentIRRenderResult` 形态不能代替新件的完整结果。
- `build_renderer_evidence(ir, content, layout_plan=None, *, render_result=None, formula_report=None, ...)`：新渲染须传完整 `render_result`；历史恢复按原产物显式版本字段选择原合同，不能仅凭新件公式报告套用旧库存。
- `validate_formula_report(report) -> dict`：校验版本化持久化报告并派生安全摘要，不执行文件 I/O。
- `docx_rules.table_expansion.expanded_table_rows(HtmlTable)`：旧大表展开路径共用的内容投影；`TableCellOccurrence` 保留原 `HtmlCell` 及源 row/column。旧阈值仍为 >400 行或 HTML >30000 字符，跨行重复、跨列尾格空白规则保持。当前原生表格由冻结的逻辑表计划确定实际内容 owner 和公式来源覆盖，不把旧展开次数或含 HTML 标签的偏移强加给新件。

### 3. 合同

`formula-render/v1` 每次出现记录源位置/sha256、确定性 bookmark、mode/reason、`formula-output/v1` 与写 DOM 前确定的预期输出哈希。投影保留数学节点/顺序/语义属性、文本值、上下标和编号；忽略 prefix/bookmark ID/rsid/容器及非语义字体尺寸。最终 OOXML 从完整 bookmark 范围重建并比较。run 内所有可见/行为节点与全部 rPr（包括重复属性节点）均进入投影，只有明确的字体/字号和 rsid 等非语义属性排除；追加 noBreakHyphen/cr/sym/field 或 vanish/webHidden 等不能被忽略。报告不含原式全文或路径。

metadata=`formula_report/formula_summary`；摘要含 schema、formula/OMML/semantic/fallback 次数、warning/reason counts、report hash。普通事件排除逐式报告和旧 `docx_quality.latex_residue_examples`。报告仍遵守既有 `/files/{id}` 内部 owner/admin 权限，没有新端点。

单次 RenderContext.formula_location 从真实 block/field 调用点绑定来源，包含 list、cell、caption/note 和 image annotation；不能只按源 hash 或库存遍历次序猜位置。相同原式跨入口必须由实际 anchor 所在位置回查正确 source。

采用旧超阈值展开策略的产物，每次实际显示均登记 occurrence；跨行重复保留同一源 cell 坐标并各有独立锚点。当前原生表格的合并单元格内容由 owner 写入一次，`gridSpan`/`vMerge` 保留合并语义；其公式次数按实际 owner 对账。新旧策略分别验证，不把原式先压成纯文本，也不放宽各自的重复计数对账。

完成时在既有 job 锁内仅由匹配 generation/最终 IR/结果 ID 的选中 receipt 合并 `quality_summary.formula`，保留其它摘要；pending/blocked 不提升，passed 遇 fallback 降 warning。不扩展状态机/DDL。三恢复入口均对新报告读取实际字节及文件原始 IR 重验，I/O 在 job 锁外；历史明确指针跨代复用不导入旧报告到新代摘要。无新字段旧件维持原合同，新字段损坏不能降级 legacy。已发布件和审计不回写。

空 m:t 在保存前后的空字符串/None 统一投影为 None；节点本身仍保留，不能因此忽略追加空 run、删除字符或结构变化。上下标参数的纯文本压缩不得重建带显式数学样式的节点而丢弃 i/b 等语义属性。有限解析尚不支持的 \left./\right. 不可见 delimiter 整式按 unsupported_structure 降级，不能把句点作为可见符号输出并报告成功。

### 4. 校验与错误矩阵

| 情形 | 行为 |
|---|---|
| 支持且完整消费 | OMML/semantic run，逐式登记 |
| 非空不支持输入 | literal 原式+提示，formula_text_fallback warning |
| 空源或输出丢失 | 既有输入/输出完整性失败 |
| 新渲染报告/字节不符 | quality_checking/render_failed，不登记候选 |
| 新报告恢复损坏 | uploading/oss_failed，保留 receipt/历史件 |
| 非公式 LaTeX 残留 | 保持原 flag，不豁免普通正文 |

### 5. 正常、历史与失败场景

正常：重复原式按出现次数登记，同一 renderer 并发调用不共享 collector。历史：缺报告旧件按既有证据恢复，不自动补字段。失败：相同 anchor/source/mode/count 下改数字、移动脚本、截断原式或删除提示仍须拒绝。

### 6. 必要测试

`tests.test_formula_rendering`、`tests.test_document_ir_word_renderer_layout`、`tests.test_formula_translation_boundary`、`tests.test_document_job_result_persistence`、`tests.test_document_job_delivery_state`；分别断言精确结构、原生表格/正文顺序、最终输出篡改、三恢复入口、选中摘要及三 adapter 状态列往返。公式书签篡改须按报告中的 `entry.anchor` 定位，并直接验证公式校验器拒绝，不能选取第一个通用书签或仅依赖整件哈希失配。`tests.test_conversion_sandbox_dev_tools` 须以真实 MinerU 公式表格验证本地 adapter 的完整新件合同、trace 与失败不落盘；旧展开表格另保留独立历史回归。fake MySQL 不证明真实 InnoDB；OOXML 不代替 Word 视觉签字。

### 7. 错误与正确做法

错误：从最终 XML 生成“expected”哈希后再比较自身；仅按一个 OMML 对一个 formula block 计数；从迟到 renderer 的内存报告更新质量。

正确：先由转换结果计算 expected，再写 DOM；最终 analyzer 独立读取锚点范围并核对源 inventory/投影；完成只消费当前选定不可变 receipt 的摘要。部署/回退先暂停或排空相关旧任务，只有理解新报告和旧计划边界的兼容执行器可继续在途工作，不删除历史字段/文件/审计。

## RND-503：图片布局与原文件输入的可执行合同

### 1. 范围与触发

修改图片同行判定、图片 writer、布局表计数或图片报告恢复时适用。几何阈值及源连续边界以 COL-003 为准；IR-204 仍拥有题注重关联。以下为已实现合同，实际验证状态由任务 implementation-validation 记录决定，不宣称 Word 视觉已通过。

### 2. 接口与 owner

- `layout_plan.build_image_plan(document_ir) -> tuple[ImageSpan, ...]`：纯附加决策，旧 `build_layout_plan()` 的结构/aggregate/历史解释保持。
- `WordRenderResult` 同时携带公式与图片报告：正式 Worker 和本地 adapter 传递完整新件结果，旧 bytes 调用仍共用渲染核心。
- `DocumentIRRenderOptions.template_version_id`：正式外层身份，恢复取自原文件 metadata，不能取当前 job 默认版本。
- `build_renderer_evidence(..., image_layout_report=None, expected_template_version_id=None, expected_generation_policy=None)`：新件认证；恢复不强求当前生成构建策略，只按原文件策略解释。
- `image_evidence.verify_image_report(...) -> dict`：源计划、冻结输入、实际包独立重验，返回有界安全摘要；不得反向依赖 word_renderer 或另建分组算法。
- `TemplateConfigPackage.load_content(bytes)` 与 `load(path)` 共享原归一化/校验；renderer 从一次实际读取同时取得解析值及内容 hash，不改公开 template-config/v1 schema。
- `TerminologyReplacer.freeze_rules()/from_frozen_rules()` 复用同一替换算法，保留生效规则顺序、pattern/replacement、regex flags 和作用域，不重读历史路径。

### 3. 私有报告与兼容合同

报告 `image-layout/v1` 绑定规则 `image-group/v1`、阈值、原 IR hash、span/block/page/order/bbox、实际 mode/reasons、布局表 marker、逐图资产 hash/尺寸、逐注 field/source hash/expected 投影和实际锚点。每次预期投影由原 IR 字段与冻结输入重建，不能仅比较报告内 expected 和输出自己生成的 hash。

`image-render-inputs/v1` 包含已知 `image-annotation-output/v1`、`image-writer/v1`、原文件生成构建身份、实际模板版本及 DOCX/配置内容 hash、语言、必要 caption style/格式规则、写 DOM 前每个 span 的有效 section 几何；整个输入 canonical hash 绑定到报告。builtin 来源必须显式标识。禁止保存任意 YAML、Settings、路径、翻译术语、Prompt、凭据；报告/必要规则只在现有 owner/Admin 文件 metadata 内，普通事件不展开报告或规则快照。

确认组为固定 1×N 原生布局表，每图一 cell，全部 `wp:inline` 且按真实像素比例缩放；六边 nil、显式 grid/tcW/margin，cantSplit，逐注独立段落并保持所属图。只有完整认证的表可排除在内容表计数外。旧 `table_count/table_count_delta` 仍表示实际总数/总数减 IR 内容表数；新 layout/content/total 字段各自对账。standalone analyzer 保守排除布局候选造成的虚假内容可编辑性，正式 evidence 必须完整认证，marker 本身不是通行证。

图片段首行/左右缩进和 inline distT/distB/distL/distR 必须显式0，内外两层图片尺寸一致；不能仅按 width/height 宣称没有裁切。LibreOffice 26.2.4.2省略inline距离会引入约9.05pt左右图距，实际右图clip小于绘制宽度；四距0产物对照恢复完整边界。tcMar在vAlign前、tblBorders在tblLayout/tblLook/tblCaption前，遵循安装库schema。跨span实际DOM源序、资源/尺寸降级依据及无额外正文也独立认证。 布局表显式左对齐、tblInd=0dxa；reader认证direct优先、basedOn/默认表样式继承后的有效定位，拒绝非零缩进、不支持的对齐及exact行高。有效零缩进下left/center/right均在已认证有效宽内；新writer固定left不构成旧件新硬条件。旧无direct属性但有效零和受支持对齐的已生成件继续接受（缩进dxa按实际值；pct/auto按Word忽略值的零位移解释，nil按无宽解释；type省略按dxa、宽度省略按0；未知单位拒绝）。Word对非left对齐仍可能应用非零缩进，因此不按ISO通则直接豁免非零dxa，不能把新增直接属性变成旧件必需字段。

cell宽度必须同时认证数值和dxa单位；源图矩形/填充矩形不得非零裁切，内部offset为0、无旋转/翻转，缺省和显式0等价。保持asset hash和外框extent不变的变换同样必须拒绝，不能以源字节未变推导显示保真。

历史无效bbox的报告源位置采用确定JSON安全投影（非有限坐标→null），writer与源重算共用，不修改原IR。报告经真实DocumentFileRecord JSON往返后证据必须一致。正式MinerU非法bbox仍在映射前拒绝；不承诺typed IR经model_dump_json把非有限值转null后可重新读取。私有快照模型/regex校验异常转换成无原输入的受控错误，普通error/event不得暴露必要格式规则值。

metadata 使用 `image_layout_report/image_layout_summary`；摘要只含版本、组/单图/不确定次数、受控 reason 计数、report hash 和有界 ID examples。`image_group_uncertain` 是复核 warning，不加入 blocking_quality_flags，不提升质量/审核/发布状态；确定性丢图/漏注/篡改仍失败。普通单图和 B1 主动单图不产生无意义不确定 warning。

legacy 发现、明确历史指针、receipt 三入口对新报告读取原文件字节/原始 IR/外层模板身份重验；当前配置变化或删除原临时路径不能影响合法旧件。历史无报告件保持原字段集合，不强制补写；新字段部分缺失不能降级旧合同。即使全部图片证据键和两项公式键都缺失，legacy扫描仍须在prepare/select receipt之前从实际DOCX识别新图片标记并拒绝；真正无marker旧件继续恢复。既有 formula 报告、选中 receipt、CAS、retry_count/generation 和原子边界保留，I/O 在 job 锁外。

普通混合原生双栏中的单图和不确定顺序图，若原生栏读序与图片源序一致，必须在原region实际位置逐图消费，保留栏流和列宽；只有确认并排组或真实图片读序冲突的span抽离。后者保留既有原因和源序单图，不能靠重排图像满足栏序。源计划/span成员不变，每图只写一次。

同一不确定span中已知bbox图片可位于two_col region、缺bbox成员位于后续one_col region，单一span几何不足以表达真实位置。冻结输入span的可选 `image_geometries` 仅保存与首图 `geometry` 不同的成员（block_id→geometry）；无此键的历史报告继续使用原span.geometry。报告hash覆盖该输入，每图从实际OOXML所属section独立重验，不能用新字段跳过源成员、尺寸、源序或注释校验。它是内部私有报告的兼容附加数据，无公开API/DB列/运行时开关；B1必须包含当前完整reader，不能以修复前旧B1二进制冒充当前回退构建。

### 4. 校验与错误矩阵

| 情形 | 输出/错误 |
|---|---|
| 同页源连续且全组阈值成立、无绑定竞争 | 固定无边框布局表及逐图完整证据 |
| 几何不足、源序冲突、竞争或 IR-204 uncertain/evidence-only | 源序单图，`image_group_uncertain` 和受控 reason；不修改 IR 归属 |
| 单张正常图/清晰独立行 | 正常单图，不制造 warning |
| 已确认组资产/尺寸不可用 | 整组源序单图；缺/坏图显示诊断及全部已有注释，完整性仍拒绝缺图成功件 |
| marker 复制/伪造、交换资产/注释、漏注、浮动对象、宽度越界、源/快照错绑 | 新登记 `quality_checking/render_failed`，不登记候选 |
| 新报告缺必要字段、未知版本、hash/原身份不符、实际包损坏 | 恢复 `uploading/oss_failed`；保留 receipt/历史文件，不 fallback |
| 旧件缺三个依赖附加摘要键 | 只在旧 metadata 未保存该键时不强求新增键；已有摘要/核心必要字段仍严格比较 |
| 已有新报告后部署回退 | 使用 B1 保留 reader，只切生成侧 single-only/v1；不能卸载 reader 回 B0 |

受控 reason 集合：`geometry_unavailable`、`geometry_invalid`、`page_or_section_boundary`、`source_order_conflict`、`row_alignment_insufficient`、`horizontal_overlap`、`gap_too_large`、`competing_row_membership`、`caption_binding_uncertain`、`external_caption_binding`、`asset_unavailable`、`image_size_unfit`。

### 5. 正常、历史与失败场景

正常：两图/三图各有多 caption/footnote，按源序成组，各注仍在自己的 cell。历史：无图片报告但有旧公式报告的文件按旧必要字段恢复；有新报告的跨代明确指针按原文件冻结输入恢复。失败：保留表格和图片总数，仅交换两图关系或题注，也必须拒绝；新增内容表不能靠复制 marker 被豁免。

兼容构建 B1 仅把源码生成常量 `IMAGE_GENERATION_POLICY` 固定为 `single-only/v1`，没有运行时 feature flag 或用户任务参数。报告 reader 继续解释 `grouped/v1` 和 `single-only/v1`；两种构建互读原文件策略。必须记录 B1 源码指纹和三入口/旧公式/篡改拒绝验证，不以排空在途任务代替历史兼容。

### 6. 必要测试与证据

`tests.test_image_group_rendering`：阈值内/等/外、竞争及源序、固定布局表/比例/注释、实际 OOXML 篡改、冻结输入和并发隔离。`tests.test_document_ir_mineru_converter_layout`：正式可靠图5/6、24/25及去标识不可靠样本、单图。`tests.test_document_job_result_persistence`：三入口、跨代、当前配置变化后恢复、损坏拒绝、B1、公式/receipt/事件隐私。`tests.test_rnd503_dependency_integration`：缺字段/None/原 IR 非空旧 reader 忽略/已有非空摘要 × 三入口。

定向 unit、component、direct matrix、check_release、Golden 和客户端证据分别记账；实际新测试模块/选择以任务 validation 为准。OOXML 证明结构，不代签 Word 更新字段前后、长注释分页、目标图对及部署预览的视觉结论。没有触及 API/前端/DDL 时不得为该任务凭空生成迁移或前端业务状态。

### 7. 错误与正确做法

错误：只凭 marker 把表当布局表；从当前符号 YAML 生成历史 expected；以整篇最后 section 猜所有 span 宽度；B1 删除新 reader 后仅渲染单图；事件展开完整 frozen rules。

正确：源 IR/冻结输入/实际包三方认证后分类；使用原文件身份及已知投影版本重算；逐 span 比较写前和实际所属 section；B1 保留全部读取/拒绝与 receipt 接线，仅固定生成策略；事件只投影有界摘要。
