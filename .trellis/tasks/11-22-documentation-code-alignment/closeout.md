# JWT键名与审计路径的限定收尾

## 本轮只改两类内容

本轮依据用户在最终反馈后的明确授权及 [followup-plan.md](followup-plan.md) 实施；上一轮复核发现的问题保留原记录，不改写成原始复核通过。

- 部署说明的现行登录排障行仅将 `AUTH_JWT_SECRET` 改为 `AUTH_JWT_SECRET_KEY`。依据：`app/core/config.py:133`、`app/services/auth/service.py:142–144` 及该说明配置表第91行。审计中的历史错误引文和原修正经过保留。
- 19份本任务记录仅规范化个人绝对路径；加上部署说明，共20份既有文件变更，另新增本收尾记录1份。未改变155个候选及其136个成立、4个剔除、15个待定结论。

## 定位规范化及原始证据

- 原仓库根下文件/目录定位去除真实仓库前缀，成为仓库相对路径；原文只指仓库根时改用 `${PROJECT_ROOT}`。这只改定位表示，不改变搜索范围。
- 仓库以外开发者主目录改为 `${DEVELOPER_HOME}`；其后的安装版本、包名、文件内位置、行号、命令参数和判断原样保留，不替换为其他源码或上游版本。
- 4个外部安装文件的 Markdown 链接改为非可点击的代码定位，完整保留原标签及带行号的目标；不把占位符伪装为现存本地链接。仓库内href如涉及路径转换须按所在文件相对重定位；本次没有这类href。
- `${PROJECT_ROOT}`、`${DEVELOPER_HOME}` 和 `${CLOSEOUT_SNAPSHOT_ROOT}` 均是记录定位占位符，不是新增运行配置。补丁前250个现存文件的原字节保留在 `${CLOSEOUT_SNAPSHOT_ROOT}/files/`，原清单及Git状态在该根的 `manifest.json`、`index.diff`。
- 规范化后的材料不再代表原始字节；原始核验提交、制品身份、数值、状态与执行结论不重算，原始审计资料按上述快照追溯。JSON键重写前后均检测冲突，禁止覆盖证据。

## 实际修改文件

- `.trellis/tasks/11-22-documentation-code-alignment/report.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/E03-candidates.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/E04-candidates.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/adjudication.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/candidates.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/changes.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/changes.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/discovery-D37.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/discovery-D38.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/discovery-D38.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/discovery-D41.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/discovery-brief.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/evidence-E03.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/evidence-E03.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/evidence-E04.json`
- `.trellis/tasks/11-22-documentation-code-alignment/research/evidence-E04.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/evidence-brief.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/implementation-brief.md`
- `.trellis/tasks/11-22-documentation-code-alignment/research/repair-plan.json`
- `docs/deploy/p0-docker-deployment.md`

## 检查记录

### 现有卫生脚本：全部本任务记录与部署说明

实际按下面的参数构造运行现有脚本，没有运行钩子或 Gitleaks：

```python
from pathlib import Path
import subprocess

task = Path(".trellis/tasks/11-22-documentation-code-alignment")
files = sorted(str(p) for p in task.rglob("*") if p.is_file())
subprocess.run([
    ".venv/bin/python", "scripts/ops/check_repository_hygiene.py",
    "--files", *files, "docs/deploy/p0-docker-deployment.md",
], check=True)
```

结果：退出码 `0`；**185份文件（184份任务记录 + 1份部署说明），内容跳过0，未发现规则命中**。该次输入包含本收尾记录初稿；最终正文更新后仅对本文件补做同一脚本的 `--files` 检查，退出码 `0`、文件1、跳过0、无命中。没有范围外卫生命中需要另行修复。

### 路径规范化、JSON/JSONL及裁定等价

实际运行 `python3 /tmp/md2word_doc_closeout.py` 完成受限替换，使用临时 Python 检查器和内联续跑对照 `${CLOSEOUT_SNAPSHOT_ROOT}/manifest.json` 与 `files/`：

- 26处项目内前缀转为仓库相对路径，10处仓库根转为 `${PROJECT_ROOT}`，119处主目录前缀转为 `${DEVELOPER_HOME}`；其中4条外部链接的标签和目标各自保留。19份记录只有这些定位变化。
- **115份JSON及2份JSONL**均可按重复键拒绝的方式解析，路径键规范化前后冲突0；原树应用上述确定性路径转换后与当前树相等。数组顺序、对象结构、非路径字段、版本、行号、数值与原执行结论保持。
- `candidates`、`adjudication`、`repair-plan` 的155个ID集合及顺序保持；逐项裁定、分类、查找/举证身份及action保持。结论仍为 **136成立、4剔除、15待定**。
- 4条受影响外部href均已转为非可点击定位，原标签及带行号的目标保留；未新建或改变仓库内href。本记录指向 `followup-plan.md` 的新增相对链接实际存在。旧资料断链不纳入本轮重新修正。

### 只改已授权差异，保护原修正与Git状态

- 对快照250个原有现存文件逐字节对照：20份仅出现JWT键名或上述路径规范化差异；**其余230份逐字节相等**，含本轮范围外原文档修正及已有脏文件。快照中已有删除保持删除；主会话新增的 `followup-plan.md` 按本轮开始时字节单独核对未改。
- `git rev-parse HEAD` 仍为 `8d28a60ce6f30b257272c6c9569a09f3825d17ed`；`git diff --cached --binary` 与快照 `index.diff` 逐字节相等。`git status --porcelain=v1 -z --untracked-files=all` 的路径清单只增加已知的新计划与本收尾记录，无范围外状态变化。
- 对20份实际改动逐个执行 `git diff --no-index --check -- <快照原件> <当前文件>`，无空白错误输出；同时检查新增行尾空白。`--no-index` 在有差异时返回1，并不表示空白错误；临时执行器最初误将1当失败，修正此判断后只续跑受影响的后半段。新增 `closeout.md` 单独逐行检查，无尾空白。
- 原有效应用/结构/合并检查没有因收尾重跑；本轮未改变其相关输入，仍按各自原范围阅读。上面是新授权补丁的最小核对，不改写上一轮独立复核结论。

## 保留的边界

原20条代码偏离、15条待定及两条receipt历史资料缺口保留；未重跑应用测试、构建、浏览器、线上或产品验收，未运行钩子/Gitleaks，未改业务代码、配置、权限、index或HEAD，无提交、推送、归档或会话记账。其他有效检查的输入未变，沿用原记录。
