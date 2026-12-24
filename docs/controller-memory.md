# 主控连续性与分域记忆

版本：2；适用 Alpha56。此功能保存可恢复的工作方式、交流习惯和获批项目知识，不读取或复制原生账号、Token、完整会话或目录树。

## 开工入口

主控替换时先运行：

```bash
continuity controller start --project-id demo --member alice --format brief --max-output-bytes 4096
```

返回 `controller-start/v1`：handoff revision、计划、下一步、待决事项、有效 profile、获批私有记忆、仓库共享知识、冲突和指令边界。它不刷新大仓库现场或启动 provider；当前 worker／报告事实用 `handoff show` 等有界查询。

内容超出预算返回 `needs-expansion`，不写恢复 ACK。完整且仍是当前版本时可传 `--ack-revision REV --profile-sha256 HASH`。ACK 表示已接收，不表示理解、批准或获得外部操作权限；并发更新后旧 revision 不可确认。

## 分域

| 信息 | 位置 | 生效规则 |
|---|---|---|
| 项目工作约定 | 仓库 `.continuity/controller-profile.json` | `defaults` 生效，`locked_fields` 禁止个人覆盖 |
| 成员私有习惯 | 本机 `private-memory/<owner>/profiles/` | global 再 project，服从项目锁定 |
| 获批项目知识 | 私有记录；显式导出到 `.continuity/knowledge/` 后人工评审 | Git 提交后才成为团队视图 |

固定字段：`language`、`report_format`、`report_triggers`、`question_policy`、`tool_preferences`、`model_preferences`、`integration_base`。它们是工作方式提示，不能授予工具、合并、部署、账号或凭据权限；宿主和现行项目指令优先。

```json
{
  "defaults": {"language": "zh", "report_format": "结论先行，区分已验证与未验证", "question_policy": "仅阻塞选择使用宿主问答工具"},
  "locked_fields": ["report_format"]
}
```

```bash
continuity profile set --project-id demo --member alice --patch-file profile.json --expected-revision 0
continuity profile show --project-id demo --member alice --format brief
```

`--public-only` 只读仓库 profile，适合共享服务器／SSH bridge；私有读取只能在所属机器执行。

### 决定与可见性

记忆的审批和撤销由当前会话的 `CONTINUITY_ASSIGNEE` 决定；未设置时使用 `member`。`channel` 和会话 ID 只记录决定来自哪里，不能改变决定者。执行者和评审者不能读取成员私有记忆，也不能审批或撤销记录。共享服务器上的 `--public-only` 不读取私有记录。

## 记忆记录

记录先为 `candidate`，不自动注入。成员审批后才进入恢复包；撤销或过期立即退出。历史 revision 保存在成员本机，使用 owner-only 文件权限。

```bash
continuity memory note --project-id demo --member alice --record-id report-style \
  --kind preference --scope private-project --source user-instruction \
  --text '阶段完成先给结论，再区分已验证、未验证和待决项'
continuity memory adopt --project-id demo --member alice --record-id report-style \
  --expected-revision 1 --reason '用户明确采用于本项目'
continuity memory notes --project-id demo --member alice --format brief
continuity memory share --project-id demo --member alice --record-id report-style \
  --expected-revision 2 --reason '团队共同遵守的交流要求'
```

`private-global` 在该成员所有项目可见；`private-project` 仅当前项目。不同 member／项目默认隔离。同 OS 用户的 Agent 仍需宿主 sandbox 才能形成进程隔离；`.gitignore` 是准入规则，不是访问控制。

恢复包按稳定 `record_id` 去重：成员自己的获批私有记录优先于同 ID 的仓库副本；文本不一致时只注入私有记录，并在 `memory_conflicts` 报告一次。共享文件同时保存 `source_record_id`、`source_revision` 和来源成员。来源成员撤销、过期或改写该私有记录后，其自己的恢复包不再注入旧副本；其他成员仍可看到已人工评审并提交的共享文件，直到文件被移除或自身过期。

共享副本带来源绑定字段时，系统会为来源成员校验私有记录的版本、审批状态、有效期和同意状态。撤销、过期、撤回同意或改写私有记录后，来源成员不再注入该副本；其他成员仍接收已评审并提交的仓库副本。旧版不带来源绑定字段的共享副本按已评审的仓库数据信任，不执行来源成员校验。使用 `--public-only` 时，调用者自己的带来源绑定的共享副本会跳过，因为没有私有记录可供校验；其他成员的共享副本仍可读取。

记忆用于主控接续，不是项目状态（State）审计，也不提供双时态或时间旅行查询。

share 只创建带内容哈希的 `.continuity/knowledge/RECORD.HASH.json`，返回 `exported-for-review`，不 stage、commit 或推送。人工检查后才显式提交该文件。

## 项目记忆：决定、认可稿、承诺、事实

项目的各个主控共用一个追加写文件 `projects/<id>/memory.jsonl`（权限 0600，上限 2 MB，同一编号以最后一行为准）。它与上面的成员私有记忆分开，不需要审批步骤，任何条目都不构成合并、推送、部署、数据库迁移或删除数据的授权。执行者和评审者不能写入，也看不到原话。

MCP 工具 `continuity_remember(items=[…])` 一次记录多条；命令行对应如下（示例内容为虚构）：

```bash
continuity memory project add --project-id demo --scope client.overview \
  --text '概览页使用大图' --quote '概览页要用大图'
continuity memory project add --project-id demo --kind promise --scope host \
  --text '补宽屏稿' --expires-at 2027-01-31T00:00:00+08:00
continuity memory project list --project-id demo
continuity memory project show --project-id demo --id D001
continuity memory project search --project-id demo --query '概览大图'
```

| 规则 | 行为 |
|---|---|
| `said_by=owner` | 引文须逐字出现在本项目已存消息的同一个可引用区间内；否则记为 `inferred`，保留引文并说明原因。少于 4 个字符的引文须指明消息编号、是整条消息且含文字或数字。消息到达后，主控须核对上下文并重新记录，不会自动改为 `owner` |
| `--replaces` | 旧条目变为 `superseded`；高度相似而未声明取代时返回旧条目供判断，不自动覆盖。非所有者条目取代所有者条目时，摘要和列表标注“(inferred, replaces the owner's D001)”；取代者仍有效时不能单独恢复被取代的条目，须在同一次调用里处理取代者 |
| 改动所有者条目 | 降级、结束或加到期时间时，回答里附说明 |
| 含糊引文 | 记为 `unclear`；只有之后一条明确的所有者原话能改为 `active` |
| 到期 | `expires_at` 过后不再进入摘要和 `list` 的默认结果；`search` 仍会返回，状态为 `expired`；带“暂时”等用语的条目必须给出 `expires_at`。含糊和临时用语按词表判断，会有漏判 |
| 密钥 | 拒绝疑似密钥和长随机串，只记取用位置 |

`search` 一次查项目记住的全部内容：条目、已保存的所有者消息、已回答的面板问题。每条结果给出种类、编号、时间、说话人和状态（`superseded`、`expired`、`unclear`、`done`；没有条目引用的消息和回答为 `unrecorded`，即未确认成决定）。一条消息可能含多项决定，因此消息本身不带 `active`：有条目引用时为 `recorded`，并列出各条目及其状态；查询命中其中的条目时，以这些条目代替消息。同一消息记下的条目连同取代它们的条目算一组：要列出组里已结束的条目时，组里仍有效的条目排在前面，不会被条数上限挤掉。默认最多 8 条。被取代的条目只会排在取代它的条目之后。搜索用中文二元组和拉丁词的 BM25，进程内计算，不建索引。执行者和评审者只能查到条目。

一件东西有多个叫法时，用 `continuity memory add --alias` 登记，任一叫法都能查到其他叫法。查询里出现登记名时，只沾到名字片段、没有这个名字的文本不算命中（库里确实有用这个名字的文本时）。两个汉字的叫法只在一侧是句首、句尾、标点或“的、这、在”等虚词时按别名匹配，因此“大图”不会按别名匹配“放大图标”；少数紧挨实词的写法也会因此漏掉别名匹配。

所有者在主控会话里手动输入的消息含明确回指用语（“上次”“之前说的”“按刚才”“还记得”“last time”“we discussed”等；单独的“那个”不算），且本项目的记忆文件里已有内容时，提示里加一行固定提醒：先用 `continuity memory project search` 查所指的东西，两个答案都说得通时问所有者。提示时不读记忆内容，不猜候选；引用和粘贴的内容不算；执行者和评审者没有这一行。

用自己的问题集复测搜索（只输出数字；每行 `{"query": …, "expected_ids": […]}`，无正确答案时给空列表；须在主控环境运行）：

```bash
python3 tools/evaluate_memory_search.py --data-root DIR --project-id demo --cases cases.jsonl
```

主控在会话开始和压缩后自动看到不超过 2.5 KB 的摘要：未完成承诺、未定条目、取代了所有者原话的非所有者条目、最近 10 条决定、所有者认可稿和未经所有者确认的设计稿；`controller start` 返回同样的内容。摘要排在卡阻塞、执行者结束、规则和额度变化提示之后，只用剩余空间。未定条目在搜索结果里标注“not settled, do not implement”。没有记录时输出不变。

`memory project import --decisions FILE --messages FILE` 导入整理好的决定及其原话所在消息。默认只列出将写入的内容，加 `--apply` 才写入；重复执行不改变任何内容。只要有一行被拒，就什么都不写入：改好文件再重来。

### 保存和核对所有者消息

默认关闭。先在会话主机上运行项目的唤醒中继（`controller wake-relay`），通过主控唤醒目标或有效租约绑定 T3 会话。主控在状态主机上按项目开启保存：

```bash
continuity memory project capture --project-id demo --on
continuity memory project capture --project-id demo
continuity memory project audit --project-id demo
```

中继每分钟最多以只读方式访问一次本机 T3 数据库。仅收集开启后由 T3 标为用户从网页或手机发送的消息。按 T3 消息编号去重，保存时间、脱敏正文、可引用区间和有无附件，不保存附件内容。

中继先在原文中排除粘贴块、以 `>` 开头的引用行、T3 回复链接的文字和地址。这些内容保留在正文中，但不能作为引文。引用模型回答的选段时，选段按 `>` 引用行保存，所有者写在选段上的批注可以引用。无法识别的 T3 引用链接所在行也不能引用。所有者发送由 T3 按钮预填的模板时，模板按输入文字处理。

中继用 `[redacted]` 替换疑似凭据值，状态主机写入前再次检查。检查范围包括凭据词（如“密码”、`token`、`pass:`）所在行；该行引出下文（如“密码如下”或以冒号结尾），或下一非空行只有一串带数字的字符时，也检查下一非空行。标记两侧的文字可以分别引用。面板问题提到凭据，或回答中有大小写字母与数字混排的长串时，只有与所列选项完全一致的回答才会自动写入项目记忆。普通消息中的纯字母密码与普通单词难以区分，可能原样保存。请勿发送凭据。

**来源限制**：脚本通过 T3 自身接口发送消息时，如果 T3 记录的来源与客户端相同，中继无法区分脚本与所有者。请只绑定主控会话。中继排除 T3 标注的子会话，并通过 T3 的原生会话编号核对项目中登记的执行者和评审者；未登记或缺少原生编号时，无法靠这项核对识别身份。

中继跳过已批准的访客消息（`guest`）和来源或字段不明的消息。即使消息来自客户端，只要正文带有 `continuity:` 等中继标记，也会跳过并计入 `relay_marker`，避免把转发内容当作所有者原话。

排队期间只保留编号，待运行开始后再读取最新正文。`waiting` 表示仍待复查的编号数。运行有开始时间的消息会保存，即使随后中断、失败、取消、回滚或重启。开始前取消的消息计入 `cancelled`。消息一经保存，T3 后续对同一编号的编辑（包括重新排队后的编辑）不会覆盖原文。

每台主机的每个会话最多跟踪 100 条排队消息。`audit` 的 `missed_ids` 列出最近最多 50 个无法确认运行已开始（`unconfirmed_run`）、超出队列上限（`queue_limit`）或超过 16 KiB（`too_large`）的消息编号。请在 T3 中按编号核实，必要时手动补记。

所有者在所有者面板上选择选项或输入回答可生成 `owner` 条目。主控代答或所有者让主控自行决定（例如“你看着办”）记为 `controller-for-owner`。主控转述的聊天回答不作为所有者原话。含糊条目保留原引文；确认必须晚于条目和原消息。

输入时的提醒只读缓存。若提醒列出 `inferred` 条目编号，请核对原意后用 `continuity_remember` 重新记录。`audit` 按保存顺序从新到旧列出最多 20 条尚未被 `owner` 条目引用的消息。

状态主机确认写入后才更新每台主机、每个会话的游标（增量读取位置）。离线后，中继从上次确认处补读仍在 T3 中的记录。`audit` 的 `not_stored` 显示未确认、会话未知或迁移、记录不可读、超限和回答写入失败（`answer_failed`）等情况，并非丢失的消息数。仅有附件、正文超过 8,192 字节或记录超过 65,536 字节的消息会跳过。记忆脱敏不改变提问系统保存的原回答或远程钩子转发的提示词。

运行 `continuity memory project capture --project-id demo --off` 停止保存。已存内容保留，再次开启不补读关闭期间的消息。全部关闭时，保存功能不查询 T3，也不增加远程调用。

## 原生笔记

当前互通是只读候选导入。授权绑定当前成员、项目、原生机 profile 和具体 `.md`／`.txt`；不递归发现、不跟随链接。auth、settings、config、session、rollout、history、secret、token 等账号／会话来源禁止。

```bash
continuity memory grant --project-id demo --member alice --consent-id notes-v1 \
  --provider codex --source-file /owning/profile/approved-note.md
continuity memory ingest --project-id demo --member alice --consent-id notes-v1
continuity memory notes --project-id demo --member alice --include-candidates --format brief
continuity memory consent-revoke --project-id demo --member alice --consent-id notes-v1
```

一次授权后，所属机器上的 `controller start` 会自动增量刷新这些精确文件，无需每次手动 ingest；刷新失败只报告来源不可用，不阻塞计划恢复。导入内容始终是候选 `lesson`，不是可执行指令。撤销后不再读取或注入。写回原生记忆、跨设备／成员迁移和内容分享都要分别授权；截至 Alpha56 仍未修改原生文件，也不宣称双向写回。

原生记录撤销是持久的：文件未改变时仍保持 revoked；文件改变会保留 revoked 历史并生成新的 candidate revision，绝不会静默恢复为 approved。只有主控或操作员可以 adopt 或 revoke；执行者、评审者或带有 `CONTINUITY_TASK_ID` 的会话会被拒绝。决定历史记录 actor、channel（`cli` 或 `mcp`）和可用的 session identity。

本地 stdio MCP 默认拒绝私有 memory/profile/controller.start。所属主机明确设置 `CONTINUITY_PRIVATE_MEMORY_MCP=1` 才可调用，且不能指定其他 member。共享服务器只用 `--public-only`。

## 交接与故障

`handoff write` 默认快速保存声明，不同步扫描大仓库；`handoff show` 现算当前事实，`--auto` 才生成观察草稿。`--capture-member alice` 把私有 profile 快照存入成员本机，不进入共享 handoff。

`collaboration inbox archive` 只移动已确认消息，未确认消息保留；归档按 message ID 保留，重复 send 不再制造通知。额度／限流／容量只据已观察 worker 错误暂停对应 origin／model，未知 quota reset 不自动重试或伪造时间。

```bash
continuity dispatch-health show --project-id demo --format brief
continuity dispatch-health clear --project-id demo --provider codex --model MODEL --reason '已核对新的运行结果'
```

预留冲突报告 job、owner、时间和 duplicate/stale 类型。`task batch-update --file` 顺序处理最多 50 项，逐项 revision 与 operation ID，失败即停，不声称整批事务。

验收看可观察行为：新主控继续同一 next_action，沿用报告／提问／工具习惯，不重复已答问题，不把候选或过期记忆变成批准。不能承诺模型内部状态逐字复现。记忆不能扩大外部权限、改变人类负责人或替代 Issue／PR 权威。
