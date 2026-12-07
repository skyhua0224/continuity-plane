# Continuity Plane Alpha47 · 交付前先过检查，规则只投该投的

Alpha47 turns project rules into checks that run before a card reaches review, with one diagnostic format for every check. Rules carry metadata, so a worker gets the rules for its task's domain, and a rule backed by a check is no longer sent as text.

Alpha47 把项目规则变成在卡片进入待审前就运行的检查，所有检查用同一种诊断格式。规则带上元数据，worker 只收到与任务领域相关的规则；已经有检查兜底的规则不再以文字投递。

### 🧪 检查与诊断 · Checks and diagnostics

- 在 `continuity-checks.toml` 里用 `[[check]]` 登记检查，输出可以是编译器格式、正则匹配或只看退出码。`continuity check` 只跑与本次改动相关的检查，`--all` 跑全部。
  Register checks with `[[check]]` in `continuity-checks.toml`; output can be compiler-style lines, a regular expression or the exit code. `continuity check` runs the checks related to the change; `--all` runs every check.
- 诊断统一为 `路径:行号: error [检查 id] 说明; fix: …; why: …`，可以直接点到出错的行。
  Every diagnostic reads `path:line: error [check-id] message; fix: …; why: …`, pointing at the line.
- worker 交付待审时（命令行或 `continuity_report_final`）自动运行检查：观察模式下诊断写进报告，`enforce` 模式下有错误就拒绝交付（`failed_gate=diagnostics`）。派发方在任务结束后也会自己再跑一遍。
  When a worker delivers for review (CLI or `continuity_report_final`) the checks run: in observe mode the diagnostics go into the report; in `enforce` an error refuses the delivery (`failed_gate=diagnostics`). The dispatcher runs them again after the job.
- `continuity check stats` 按检查、执行者和模型统计违规次数。
  `continuity check stats` counts violations by check, executor and model.

### 📏 规则元数据与按领域投递 · Rule metadata and scoped delivery

- 规则可以标注 `class`（always 或 domain）、`domain`、`kind`（judgement 或 enforced）、`enforced_by`（检查 id）、`source` 和 `evidence_at`。标为 enforced 的规则必须指向集成分支上真实存在的检查，之后由检查负责，不再作为文字注入。
  Rules can carry `class` (always or domain), `domain`, `kind` (judgement or enforced), `enforced_by` (a check id), `source` and `evidence_at`. An enforced rule must point to a check that exists on the integration branch; from then on the check covers it and the text is not injected.
- `rules context --role worker|collaborator|controller --task T` 是规则投递的唯一来源；worker 提示用它，主控起始包只带规则条数和这条命令。任务卡用 `--domain` 指定领域，没有时取泳道和里程碑。
  `rules context --role worker|collaborator|controller --task T` is the one source of delivered rules; worker prompts use it, and the controller start packet carries only the rule count and the command. Cards name domains with `--domain`, or fall back to the lane and milestone.
- 预算：worker 8 KB（其中 always 4 KB），主控 16 KB。超出预算的规则照常投递并标记 `over_budget`，不会按顺序被悄悄丢掉。
  Budgets: 8 KB for a worker (4 KB of it always-on), 16 KB for a controller. Rules over the budget are still delivered and flagged `over_budget`, never silently dropped.
- `rules lint` 检查重复与近似重复、互相矛盾、失效引用、缺少元数据、规范性措辞却没有检查、证据超过 90 天、AGENTS.md / CLAUDE.md 里的规则副本和 always 预算；`doctor` 显示问题数量。
  `rules lint` finds duplicates and near-duplicates, contradictions, dead references, missing metadata, normative wording without a check, evidence older than 90 days, rule copies in AGENTS.md / CLAUDE.md and an over-budget always set; `doctor` shows the counts.

### 🔧 修复 · Fixes

- 退出码非零、输出却匹配不到诊断行的检查，以前会被当成通过，现在记为失败。
  A check that exits non-zero with output that matches no diagnostic line used to count as passed; it now fails.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a47'
continuity rules lint --project-id P --format text
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [检查与诊断](commands.md#verification)
