---
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  此前治理记录：全文说明/空白模板用途与相应 runner 参数、样本清单的局部静态核对；未运行回归、填验收或签字。输入身份见 ../../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
  2026-11-22 仅静态核对并修正 D44-11 所列章节/导航；逐条原文、源码入口及修改见 ../../../.trellis/tasks/11-22-documentation-code-alignment/research/changes.md。未运行应用、示例命令或产品验收，未改变任务状态；其余历史结论保留原范围。
---

# Golden Sample 回归样本

本页维护 P0 canonical suite 与执行程序；manifest 的样本声明及 `available` 不代表本批运行通过。本批仅对照清单 ID 和脚本参数，实际运行与 admin 签字请结合 [P0 联调说明](../../../docs/testing/pdf-to-word-p0-integration-guide.md) 和 [验收模板](acceptance-record-template.md)。

本目录用于 P0 PDF 到 Word 主链路验收。`manifest.yaml` 是版本化样本清单，`pdfs/` 放真实 PDF。回归输出默认在 `tests/tmp/golden_sample_runs`，可用 `GOLDEN_SAMPLE_RUNS_DIR` 覆盖；配置入口为 `scripts/ops/run_golden_sample_regression.py` 的 `RegressionConfig`。

当前仓库已将 4 个 OPA228 单页 PDF 映射到 `manifest.yaml`，作为正式可运行样本：

- `gs-003` / `OPA228_P1.pdf`：英文双栏 datasheet 首页，用于验证双栏阅读顺序、标题层级、图表和 Device Information 表格。
- `gs-004` / `OPA228_P2.pdf`：目录和 Revision History，用于验证双栏目录、页码和项目符号列表。
- `gs-006` / `OPA228_P6.pdf`：Thermal Information 表，用于验证多表格、热学符号和脚注。
- `gs-008` / `OPA228_P7.pdf`：Electrical Characteristics 宽表，用于验证宽表、分组、单位和上下标/特殊符号。

这 4 个 OPA228 PDF 是当前 P0 canonical suite，覆盖本阶段需要优先解决的 datasheet 版式、表格、符号和列表场景。P0 不再以 10-20 份样本数量作为阻塞门槛；后续扩展样本应另开 P1/P2 backlog，不混入当前阻塞验收。样本来源确认、reviewer 指派和最终签字都由 admin 负责。

运行当前 canonical suite 前先做预检：

```bash
GOLDEN_SAMPLE_USERNAME=admin \
GOLDEN_SAMPLE_PASSWORD='<admin-password>' \
.venv/bin/python scripts/ops/run_golden_sample_regression.py \
  --preflight \
  --preflight-output tests/tmp/golden_sample_runs/preflight.json
```

预检会检查样本文件、登录凭据、登录账号是否为 admin、API `/health/ready`、MySQL metadata、Celery worker 和 `p0_document_jobs_ready`。预检通过后运行真实回归：

```bash
GOLDEN_SAMPLE_USERNAME=admin \
GOLDEN_SAMPLE_PASSWORD='<admin-password>' \
.venv/bin/python scripts/ops/run_golden_sample_regression.py
```

验收口径：

- P0 阻塞验收只统计 `gs-003`、`gs-004`、`gs-006`、`gs-008` 四个 canonical 样本。
- manifest 外 PDF 只报告，不计入正式通过率；要使用它必须先映射或新增到 `manifest.yaml`。当前目录中没有 manifest 外 PDF。
- canonical suite 必须 4/4 核心链路成功、4/4 生成可打开 `.docx`、4/4 由 admin 人工验收通过。
- 回归报告会从下载的 DOCX 包中提取 heading、Word numbering、TOC 点线制表位、表头重复、防跨页断行、表格单元格零段前后距、landscape section、表格形状、图片数量和 LaTeX 残留证据，并把明确机器风险汇总为 DOCX quality flags，供 admin 人工验收定位质量缺口。
- `--preflight` 失败不能记为样本失败；应先修复环境 blocker，再运行真实回归。
- 人工验收判断接近原版排版且符合 Word 文档排版标准；当像素级还原和可维护 Word 结构冲突时，以 Word 标准结构为更高优先级。heading/list/table/caption/symbol/wide-table/double-column 均不能存在 P0 阻断问题。
- 缺少 PDF、后端未启动、账号未配置、MinerU 未配置都不能记为通过。
