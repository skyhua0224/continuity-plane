# Continuity Plane Alpha46 · 每个项目一个唤醒中继，测试走真实链路

Alpha46 fixes the wake relay on a host that serves more than one project, reported by a controller session: a second setup overwrote the first project's service without restarting it, and the setup test passed even though the running relay served the other project.

Alpha46 修复一台主机服务多个项目时的唤醒中继，问题由一个主控会话报告：第二次 setup 覆盖了第一个项目的服务却没有重启它，而 setup 的测试消息照样显示成功，其实运行中的中继在服务另一个项目。

### 🔔 每个项目一个中继 · One relay per project

- 每个项目一个登录服务（`continuity-controller-wake-relay-<项目>`），为另一个项目 setup 不会覆盖它；安装后重启服务，结果里的 `replaced` 说明是否替换了原有配置。旧版本以默认名称为同一项目安装的服务会被迁移，为其他项目安装的保持原样并在结果里说明。
  Each project gets its own login service (`continuity-controller-wake-relay-<project>`), so setup for another project does not overwrite it; install restarts the service and `replaced` says whether an existing unit changed. A unit an older version installed under the plain name for the same project is moved; one for another project is left alone and named in the result.
- 中继的锁和日志按项目区分，不同项目的中继可以共用一台主机和一个数据目录；状态主机上的认领和回写会短暂等待彼此，而不是直接失败。
  The relay lock and log are per project, so relays for different projects share a host and a data directory; state-host claim and report calls wait briefly for each other instead of failing.

### ✅ 测试走真实链路 · A test that proves the path

- `wake-relay setup` 的测试改为在状态主机上记一条测试唤醒请求，等安装好的服务投递出来才报 `ready`；超时报 `attention` 并给出读日志的命令。新命令 `controller wake-relay test` 单独做这项检查。
  `wake-relay setup` now records a test wake request on the state host and reports `ready` only after the installed service delivers it; on timeout it reports `attention` with the command to read the log. `controller wake-relay test` runs the same check on its own.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a46'
continuity controller wake-relay setup --project-id P --remote STATE_HOST --remote-root /path   # 每个项目运行一次 · once per project
```

已在运行的中继是常驻进程，升级后用 `systemctl --user restart` 重启它们。
Running relays are long-lived processes; restart them with `systemctl --user restart` after upgrading.

完整变更：[CHANGELOG](../CHANGELOG.md)
