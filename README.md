# OMP Studio

独立的多项目无人值守编排控制台与执行引擎，基于 [oh-my-pi (`omp`)](https://github.com/oh-my-pi/oh-my-pi) 与文件级阶段卡状态机驱动多个代码仓库的自动化开发、测试门禁验证、失败诊断恢复与进度可视化。

## 核心特性

- **多项目无人值守编排**：按项目配置 `configs/<project>.env` 隔离运行，支持同时纳管多个 Git 仓库。
- **阶段卡 + 只读测试门禁**：每张阶段卡限定允许改动路径、必须遵守约束与完成证据，门禁不通过自动回滚并记录失败摘要。
- **一键工厂建仓（Factory）**：只需提供目录与一份 Markdown 需求说明书，自动拆分阶段卡 DAG、生成接口契约与基线门禁并注册定时调度。
- **自动排障与人工兜底**：支持基于任意 OpenAI-compatible LLM 的失败诊断，以及 Web 控制台一键重试、带提示重跑、人工标为完成与签名审批。
- **零侵入轻量部署**：编排引擎全部基于 Python 标准库，Web 控制台仅依赖 `fastapi` + `uvicorn`，前端静态资源已预构建，安装机无需 Node.js。

## 前置条件（Linux）

1. Linux + `systemd`（推荐启用 `systemd --user` + `linger`；也支持 `--system` 系统级服务）
2. 已安装 **`omp`** 可执行文件（在 `PATH` 中，或安装时通过 `--omp-bin` 指定）
3. `python3 >= 3.10`（含 `venv` 模块）、`git`、`bash`、`flock`、`timeout`、`md5sum`
4. 一个 OpenAI-compatible LLM API（OpenAI / DeepSeek / OpenRouter / Ollama / vLLM 等均可，用于规划与失败诊断）

## 一键安装

```bash
git clone https://github.com/xaminxan/omp-studio.git ~/.local/share/omp-studio
cd ~/.local/share/omp-studio
./install.sh
```

安装脚本会自动完成：
1. 检查 `python3`、`git`、`flock`、`omp` 等运行依赖
2. 在目录内创建隔离虚拟环境 `.venv` 并安装 `requirements.txt`
3. 从模板初始化 `.env`、`engine/env.json` 与审批签名密钥 `~/.omp-approve.key`（权限 `600`）
4. 注册并启动 `omp-studio.service`（默认用户级 `systemd --user`，免 `root`）
5. 探测 `/healthz` 并输出访问地址与首次登录令牌（`.studio-token`）

### 常用安装参数

```bash
# 自定义端口与允许管理的代码根目录（默认 $HOME）
./install.sh --port 8092 --workspace "$HOME/projects"

# 手动指定 omp 路径（当 omp 不在默认 PATH 中时）
./install.sh --omp-bin /opt/oh-my-pi/bin/omp

# 安装时直接传入 LLM 配置
OMP_LLM_BASE_URL="https://api.deepseek.com/v1" \
OMP_LLM_API_KEY="sk-xxx" \
OMP_LLM_MODELS="deepseek-chat" \
./install.sh

# 系统级安装（写入 /etc/systemd/system/omp-studio.service）
sudo ./install.sh --system

# 仅做环境与健康自检（不改动系统）
./install.sh --check
```

> **提示（后台持久运行）**：使用默认 `--user` 模式时，为避免退出 SSH 后用户级定时器暂停，建议执行一次：
> ```bash
> sudo loginctl enable-linger "$USER"
> ```

## 首次使用

1. **配置 LLM（可选，仅在需要 AI 拆卡 / 工厂建仓 / 自动诊断时必填）**
   编辑安装目录下的 `.env`：
   ```dotenv
   OMP_LLM_BASE_URL=https://api.openai.com/v1
   OMP_LLM_API_KEY=sk-your-key
   OMP_LLM_MODELS=gpt-4o-mini
   ```
   然后重启服务：`systemctl --user restart omp-studio.service`。
2. **登录 Web 控制台**
   浏览器打开 `http://<服务器IP>:8092`，使用安装结束时打印的初始令牌（保存在 `.studio-token`）登录，并在登录后设置管理员密码。
3. **接入第一个项目**
   点击「＋ 添加项目目录」：
   - **一键建仓并自动开发**：指定空目录 + Markdown 说明书，自动初始化仓库、门禁、阶段卡并启动定时调度。
   - **仅接入已有代码库**：纳管工作区下已有的 Git 仓库，支持在控制台输入自然语言需求生成任务草案。

## 可选集成

全部通过 `.env` 配置，**未配置时自动静默禁用**，不影响主流程：

- **Webhook 告警推送**：配置 `OMP_ALERT_WEBHOOK_URL`（及可选 `OMP_ALERT_WEBHOOK_SECRET`），或使用 `OMP_ALERT_ENDPOINTS="url1|secret1,url2|secret2"` 配置多端点容灾，在阶段通过、失败、停滞、基线变红时自动推送事件 JSON。
- **长期记忆（Hindsight）**：若本机或内网部署了 Hindsight，配置 `HINDSIGHT_API="http://127.0.0.1:18888"` 即可为每个项目自动隔离记忆库。

## 常用运维与二次开发

```bash
# 查看运行日志
journalctl --user -u omp-studio.service -f
# 或查看文件日志
tail -f logs/omp-studio.log

# 卸载（默认保留 .env / configs / data）
./uninstall.sh
# 彻底清理运行时数据与虚拟环境
./uninstall.sh --purge

# 前端二次开发与重新构建（仅修改 frontend/ 时需要 Node.js）
cd frontend && npm ci && npm run build

# 运行单元测试
python3 -m unittest discover -s tests -v
```

## 目录结构

```text
omp-studio/
├── app.py                 # FastAPI 入口 + 静态前端托管
├── auth.py                # 独立鉴权（初始令牌 + PBKDF2 管理员密码）
├── router.py              # /v1/orchestra/* REST API
├── service.py             # 多项目编排控制面服务
├── run-phases.sh          # 通用阶段卡执行器（flock + 门禁 + 回滚）
├── engine/                # 规划、诊断、自愈、工厂建仓、告警、记忆引擎（纯标准库）
├── frontend/              # Vue 3 + TypeScript + Naive UI 源码
├── static/                # 预构建前端产物
├── templates/             # systemd 服务模板
├── configs/               # 项目配置目录（含 project.env.example）
├── install.sh             # Linux 一键安装与自检脚本
├── uninstall.sh           # 卸载脚本
└── tests/                 # 后端与引擎单元测试
```
