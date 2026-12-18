# Continuity Plane Alpha50 · 提交身份仅重写本次作业新建的提交

A hotfix for Alpha49: the commit identity feature could put the project's name on a collaborator's commit. Upgrade from 0.1.0a49 if several people commit to your projects.

Alpha49 的紧急修复：提交身份功能可能会把协作者的提交署成项目身份。如果你的项目有多人提交，请从 0.1.0a49 升级。

### 🪪 提交身份 · Commit identity

- Alpha49 会改写作业范围内所有作者不是项目身份的提交。执行者在作业中拉取或 cherry-pick 协作者的提交时，这些提交会被署成项目身份。Alpha50 仅处理本次作业在任务卡分支上新建的提交：其他分支、远端分支或标签已有的提交一律不动；只有提交者（committer）是外来身份时才改，作者只有和那个外来身份是同一个人时才跟着改，所以 cherry-pick 和变基保留原作者。
  Alpha49 re-created every commit in a job's range whose author was not the project identity, so a collaborator's commit a worker pulled in or cherry-picked would have been republished under the project identity. Alpha50 touches only commits the job made on the card branch: a commit any other branch, remote-tracking branch or tag already has is never changed, and a commit changes only when its committer is foreign — its author only when it is that same foreign identity, so cherry-picks and rebases keep their authors.
- 因其他分支已有而没有改动的外来提交会在结果里报出（`foreign_on_other_refs`）；`identity audit` 为每个提交标明是否已推送到远端。
  Foreign commits left alone because other refs have them are reported (`foreign_on_other_refs`); `identity audit` says whether each commit is already on a remote.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a50'
```

完整变更：[CHANGELOG](../CHANGELOG.md)
