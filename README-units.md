# Systemd 单元同步说明（可选系统级部署）

默认推荐由 OMP Studio 直接在用户级 `systemd --user`（`~/.config/systemd/user/`）管理各项目的定时任务；若你选择在服务器使用系统级 `/etc/systemd/system/`，可使用仓库根目录的 `install-units.sh` 同步 `systemd/` 目录下生成的单元文件。

`systemd/` 中的单元文件是系统级部署的**唯一来源**；修改后必须重新同步到 `/etc/systemd/system/` 并执行 `daemon-reload` 才会生效。

## 用法

```bash
bash install-units.sh --dry        # 只列出差异，不改动 /etc
bash install-units.sh --selftest   # 仅运行自检，不改动 /etc
sudo bash install-units.sh         # 同步安装并 daemon-reload
```

## 自检校验项

| 断言 | 说明 |
|---|---|
| 每个 `*.service` 包含 `User=` | 防止系统级服务以 `root` 身份运行并污染仓库文件权限 |
| 每个 `StandardOutput=append:` 指向的父目录存在 | systemd 不会自动创建日志目录，缺失会导致服务以 `ExecMainStatus=209`（`EXIT_STDOUT`）静默退出 |
| `systemd-analyze verify` 无报错 | 拦住拼写错误（例如 `IOSchedulingClass=best-effort` 误写成 `besteffort` 被静默忽略） |

## 定时周期说明

`run-phases.sh` 内部按仓库真实路径计算 `flock` 文件锁，同一仓库同时只跑一轮。单轮规划与执行可能超过 15 分钟，因此 runner 定时器周期默认设为 15 分钟，运行中再次触发由 `flock` 安全跳过。
