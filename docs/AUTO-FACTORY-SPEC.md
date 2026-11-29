# Peanut × OMP-Orchestrator 下一代多项目无人值守自动编程工厂需求与架构说明书

- **版本**：v1.0（需求定稿版）
- **状态**：已拍板待分期落地（Phase 0 去 MaxKB 化与 Spec 对齐诊断器已同步实施）
- **适用范围**：`/vol1/1000/program/peanut`（控制面入口）、`/vol1/1000/program/omp-orchestrator`（多项目执行与自愈引擎）、任意新建/托管目标仓库（如 `rag`、`tianjige-mcp` 及未来新项目）

---

## 1. 建设目标与核心痛点

### 1.1 终极用户体验目标
用户未来启动一个新的无人值守软件工程项目时，**只需向 Peanut 交代两项输入**（可选附带端口/数据库偏好）：
1. **架构与需求说明书位置**（例如 `/vol1/1000/program/myproj/docs/ARCHITECTURE.md`）；
2. **目标仓库新建位置**（例如 `/vol1/1000/program/myproj`）。

此后系统应自动完成以下全链路闭环，无需人工在终端逐个配置：
- **自动建仓与环境初始化**：建目录、Git 初始化、配置 `.gitignore`、虚拟环境/依赖安装、独立数据库/向量库初始化、`.env` 与测试门禁基座生成；
- **自动拆卡与签约编排**：基于架构说明书生成 `docs/API_CONTRACT.md`、只读门禁 `run_tests.py`、`tests/` 及有序 DAG 任务卡 `docs/omp-backlog.json`，生成 `omp-orchestrator/configs/<project_id>.env` 与全套 `systemd` 单元并激活；
- **无人值守连续执行与自动破局**：后台按卡执行，遇到常规瞬态故障由脚本重试，遇到卡面范围遗漏由自愈器自动扩卡，遇到复杂卡死时由 **对齐架构说明书的强 LLM 诊断大脑（直连本地 `:8317` 网关，彻底脱离 MaxKB）** 自动分析并修复推进，而不是被动 `STOP` 等人裁决；
- **主动进度汇报**：每完成一张卡、每触发一次自动排障恢复、每遇到真正不可自动解决的红线阻断或全量交付完成，均主动向 Peanut Web 面板与手机端推送结构化进展。

### 1.2 现状差距（为什么必须升级）
经对当前代码逐文件审计，现有系统存在以下结构性断层：
1. **Peanut 当前 `/at*` 能力边界过窄**：`limbs/tools/_fs.py` 硬编码沙箱根目录 `ROOT = /vol1/1000/program/peanut`，无法跨目录创建新仓库；`orchestra/service.py` 锁定读取 `configs/peanut.env`，仅能调用旧版 `omp_plan.py` 产出一张草案，且 `/atapprove` 写出的 `action.json` 无 HMAC 签名，会被 `run-phases.sh` 拒绝并归档为 `*-unsigned.json`；`orchestra/commands.py` 甚至遗漏了 `/atresume-halt` 的连字符正则支持。
2. **此前诊断链路强依赖 MaxKB `:8081` 且被动停机**：`omp_dispatch.py` 与 `omp_ga.py` 之前仅能调用 MaxKB `:8081`（`OMP-Diag`），且裁决枚举只有 `RETRY / REVERT / STOP` 三项；`omp_dispatch.py` 未导入正确的 `omp_alert` 模块名且未对 `action.json` 签名，导致 `REVERT` 裁决也会因无签名被 `run-phases.sh` 拦截；一旦遇到卡面描述不清、伴生测试夹具冲突或超时问题，只能被动 `STOP`。
3. **`omp-orchestrator` 提示词残留单仓硬编码**：`prompt-header.txt` 首行硬编码了「你是仓库 peanut 的无人值守执行代理」，对多项目复用不够规范。

---

## 2. 总体三层架构设计

```text
+-------------------------------------------------------------------------+
| 1. 控制面与需求入口层（Control Plane：Peanut + 手机端推送）               |
|  - 对话指令 /atfactory <spec_path> <target_repo> [options]              |
|  - Web 控制台 OrchestraDashboard（多项目切换、进度看板、审计与控制）       |
|  - 主动汇报通道（SSE 推送至 App/手机端 + STATUS.html :8890）              |
+------------------------------------+------------------------------------+
                                     | 受控工厂 Daemon / 签名调度边界
                                     v
+-------------------------------------------------------------------------+
| 2. 多项目执行与自愈引擎层（Execution Plane：omp-orchestrator）           |
|  - 0->1 建仓工厂：omp_factory.py（读 Spec -> 脚手架/门禁/拆卡/注册）      |
|  - 确定性发卡器：omp_backlog.py（零 LLM、依赖 DAG 驱动）                 |
|  - 通用执行循环：run-phases.sh（flock 隔离、预检、OMP 执行、门禁、回滚/提交）|
|  - 4 级自动排障：脚本重试 -> omp_selfheal.py -> :8317 Spec对齐强LLM -> STOP|
|  - 跨周期记忆与状态：omp_memory.py (Hindsight :18888) + omp_status.py     |
+------------------------------------+------------------------------------+
                                     | 文件级邮箱契约（control/ + report/）
                                     v
+-------------------------------------------------------------------------+
| 3. 目标工程工作区层（Workspace Plane：<TARGET_REPO>）                    |
|  - docs/ARCHITECTURE.md（人类拍板的架构单一真相源）                       |
|  - docs/API_CONTRACT.md & docs/omp-backlog.json                         |
|  - run_tests.py & tests/（只读门禁，严禁被执行代理篡改）                  |
|  - control/（phases/*.md, action.json, actions/, inbox/pending/）        |
|  - report/（state/, evidence/, logs/, STATUS.md, STATUS.html）           |
+-------------------------------------------------------------------------+
```

### 2.1 权限与安全边界原则
- **密钥隔离**：`~/.omp-approve.key`（mode 600，32 字节 Hex HMAC 密钥）仅由引擎侧受信任脚本（`omp_sign.py`、`omp_plan.py --ingest`、`omp_dispatch.py`、`omp_factory.py`）读取，不暴露给执行阶段卡的 OMP 代理进程，也不允许 Web 前端直接读取明文密钥。
- **门禁不可弱化**：任何自动化组件（包括强 LLM 诊断器）均受不可变安全红线约束，不得通过修改 `run_tests.py`、删除测试断言、放宽鉴权/租户校验（如 `security.py`）来“伪造绿灯”。
- **隔离运行锁**：每个目标仓库独立持有 `/tmp/omp-orchestrator-<md5(realpath(REPO_DIR))>.lock` 文件锁与 `PROJECT_ID` 角色声明，多项目可完全并发运行互不阻塞。

---

## 3. 核心能力一：0→1 自动建仓与启动流水线（`omp_factory.py`）

当用户向 Peanut 提交「说明书路径 + 新建仓库位置」后，控制面触发工厂流水线按 6 个原子步骤推进：

### 3.1 Step 1：说明书解析与工程蓝图抽取
- 读取 `spec_path`（以及同目录下可选的 `API_CONTRACT.md`、`README.md`）。
- 调用本地 `:8317` 强模型生成结构化工程清单 `bootstrap_plan.json`，包含：
  - `project_id`（小写字母数字连字符，如 `rag`、`billing-api`）；
  - 技术栈与运行时版本（Python `3.11` `.venv` / Node `22` / Docker Compose）；
  - 外部依赖清单（PostgreSQL 独立库与 role、端口分配检查——自动探测 NAS 已占用端口避让冲突、Ollama 模型可用性）；
  - 只读门禁策略（`EVALS_CMD`、`ARCH_GUARD_CMD`、`GATE_SUMMARY_LINE`）；
  - 不可变红线清单（必须写入每张卡 `# 禁止` 段）。

### 3.2 Step 2：工作区脚手架与基础设施初始化
- 若 `target_repo_dir` 不存在则创建并执行 `git init`；确保存在合规 `.gitignore`（强制包含 `/control/`、`/report/`、`.env`、`secrets/`、`__pycache__/`、`.venv/`、`node_modules/`）。
- 创建标准目录：`docs/`、`tests/`、`control/phases/`、`control/actions/`、`control/inbox/pending/`、`report/{state,evidence,logs}/`。
- 将用户指定的架构说明书复制到 `<target_repo_dir>/docs/ARCHITECTURE.md`（若在外部路径则归档为仓库内权威副本并记录来源）。
- 按需初始化独立运行时：如创建 Python `.venv` 并安装核心依赖；若需 PostgreSQL 数据库，在既有实例（如 `5433`）按非特权建库模板或预置管理角色创建独立数据库与 `.env`。
- 写入基线文件（`.gitignore`、`README.md`、初始只读门禁骨架）并生成初始 Git commit，确保满足 `run-phases.sh` 对干净工作树（clean worktree）的 preflight 要求。

### 3.3 Step 3：契约与只读门禁基座生成
- 由强模型依据 `ARCHITECTURE.md` 生成：
  - `docs/API_CONTRACT.md`（若说明书未单列，则自动提炼接口路径、请求头、错误码、数据模型契约）；
  - `run_tests.py`（统一测试总入口，支持 `--suite test_arch` 与全量评测，末尾固定打印 `RESULT: PASS` / `RESULT: FAIL`）；
  - `tests/test_arch.py` 与各阶段渐进式验收门禁（**关键设计**：未开发阶段的功能测试按阶段门控或以待实现阶段显式跳过/占位，确保初始基线 `EVALS_CMD` 为绿灯，随着阶段卡完成逐步激活对应阶段门禁！）。
- 生成后执行一次 `python3 run_tests.py` 验证基线为绿灯并 commit。

### 3.4 Step 4：Spec 自动拆卡（生成 `docs/omp-backlog.json`）
- 调用 `:8317` 强模型将 `ARCHITECTURE.md` 拆解为严格拓扑有序的阶段卡 DAG（`01-...`、`02-...` ...）：
  - 每张卡包含 `phase`、`depends`、`summary` 及完整的五段式 `card` 正文（`# 目标`、`# 允许改动`、`# 必须遵守`、`# 完成证据`、`# 禁止`）；
  - 静态校验器对每张卡执行 `validate_card` 预检（文件名正则 `^[0-9]{2}[a-z]?-.+`、五段齐全、`# 允许改动` 非空且不触及 `run_tests.py` / `tests/` / `control/` / `report/`）；
  - 验收覆盖率核对：要求说明书中每条 P0/P1 核心需求都至少映射到一张卡的 `# 目标` 或 `# 必须遵守` 中。
- 提交 `docs/API_CONTRACT.md`、`docs/omp-backlog.json`、`run_tests.py`、`tests/` 为启动基线 commit。

### 3.5 Step 5：编排配置与定时任务注册
- 自动生成 `/vol1/1000/program/omp-orchestrator/configs/<project_id>.env`（配置 `PROJECT_ID`、`REPO_DIR`、`SPEC_FILE`、`EVALS_CMD`、`ARCH_GUARD_CMD`、`CARDS_FROM_BACKLOG=1`、`HINDSIGHT_BANK="omp-<project_id>"`）。
- 自动生成 6 组调度单元（`runner` 15min、`selfheal` 5min、`dispatch` 10min、`alert` 5min、`memory` 15min、`status` 1min）：
  - 为解决桌面 App / 非特权进程无 `sudo -n` 权限的现实约束，工厂模式统一采用 **用户级 systemd（`~/.config/systemd/user/`，`loginctl enable-linger` 持久化）** 或通过预授权白名单脚本安装系统单元；安装前强制运行 `install-units.sh --selftest` 校验日志目录、`User=`、语法合法性。
- 自动在 Peanut 控制面注册该项目，随后执行一轮 `run-phases.sh <config.env> --dry` 验证预检与发卡链路绿灯，最后触发首轮真实 `runner` 启动。

---

## 4. 核心能力二：去 MaxKB 化与 4 级 Spec 对齐自动排障闭环

### 4.1 彻底脱离 MaxKB `:8081`
- 原 `omp-orchestrator` 中 MaxKB `:8081` 仅用于 `omp_dispatch.py` / `omp_ga.py`（故障诊断）和遗留 `omp_plan.py`（单卡规划）。
- 新架构彻底移除对 MaxKB `:8081` 的运行时依赖，统一改由 `engine/omp_llm.py` 直连本地 OpenAI 兼容网关 `http://127.0.0.1:8317/v1/chat/completions`（API Key 从受保护环境变量或 `/vol1/1000/program/peanut/secrets/.env` 注入，不将明文写入仓库代码）。
- **多模型容错链**：鉴于网关后端各模型可能存在瞬时限流（429）、欠费（402）、上游不可用（503）或假 200 错误文本（`"三方请求失败"`），`omp_llm.py` 按优先级列表依次容错切换，实测可用强模型链路为：
  `cn/glm-5.4` → `gemini-3.8-flash-high` → `glm-5.3-flash` → `glm-5.3` → `cn/deepseek-v4.1-flash`。

### 4.2 4 级自动排障状态机（取代被动 STOP）

当某张阶段卡执行失败并落盘 `state/<id>.failed` 后，系统按从轻到重四级自动处理：

```text
阶段卡失败 (state/<id>.failed)
   │
   ├─► [Tier 1] 脚本级确定性快判（零 Token）
   │      ├─ 若日志仅含瞬态网络/限流/超时错误(429/502/503/timeout/EOF)且无门禁红/无越权
   │      │     └─► 自动签名 RETRY（受熔断次数约束）
   │      └─ 若纯属非受保护伴生文件越权（无门禁红/无零改动/无证据缺失）
   │            └─► omp_selfheal.py 自动扩宽 允许改动（<=2次）并重排
   │
   ├─► [Tier 2] Spec 对齐强 LLM 深度诊断（omp_dispatch.py -> :8317）
   │      输入：ARCHITECTURE.md + API_CONTRACT.md + 阶段卡 + 执行日志 + gate.log + .failed.diff + Hindsight 记忆
   │      输出有限动作枚举：
   │        1. RETRY / RETRY_WITH_HINT : 卡无误但实现跑偏 -> 写入聚焦排障提示并签名 REARM 重跑
   │        2. WIDEN_CARD              : 卡面漏列非受保护伴生文件 -> 扩卡+改 backlog 提交并签名 REARM
   │        3. SPLIT_CARD              : 单卡过大超时/耦合冲突 -> 拆分为子卡更新 backlog（规划中）
   │        4. FIX_GATE_FIXTURE        : 仅当测试夹具与 Spec 冲突且不削弱断言时修夹具（规划中）
   │        5. REVERT                  : 已提交的 auto 提交破坏基线 -> 签名回滚 auto:<id> 并重跑
   │        6. STOP                    : 触及安全红线或 Spec 自身矛盾 -> 冻结并告警
   │
   ├─► [Tier 3] 不可变安全红线与审计护栏（硬编码在 Python 脚本中，LLM 不可覆盖）
   │      - Layer-4 证据逐字校验：LLM 给出的 evidence 必须在本地日志/diff 中逐字命中，否则强转 STOP
   │      - 受保护路径黑名单：禁止把 run_tests.py / tests/ / .gitignore / docs/ / control/ / report/ / security.py 加入允许清单
   │      - 独立自动排障熔断器：state/<id>.autoresolve.count <= MAX_AUTO_RESOLVE（默认 3）
   │      - HMAC 签名闭环：所有由诊断器发出的 action.json 必须由引擎侧私钥签名，防止被 runner 当作无签名拒绝
   │
   └─► [Tier 4] 终极人工介入（STOP + 手机/Control Plane 主动告警）
          仅在超过熔断上限、命中红线、或 Spec 本身存在二义性时停机等待人工拍板。
```

---

## 5. 核心能力三：主动进度汇报与 Peanut 多项目控制面升级

### 5.1 主动进度汇报事件契约
建立标准化事件流（`omp_alert.py` + `omp_status.py`），覆盖全生命周期关键节点：
1. **建仓与启动**：`[FACTORY] <project_id> 初始化完成（N 张卡已入队，首卡 01-xxx 开始执行）`；
2. **阶段卡推进**：`[OMP][<project_id>] <phase_id> PASS -> <commit>`（附改动文件数与累计进度 `done/total`）；
3. **自动自愈/排障恢复**：`[OMP][<project_id>] <phase_id> 自动排障恢复（动作=<verdict>，原因=<root_cause>）`，让用户知晓“曾经卡住但已由系统按说明书自动破局继续运行”；
4. **真阻塞停机**：`[OMP][<project_id>] <phase_id> STOP 需人工裁决`（附逐字证据摘要、已尝试自动修复次数与 `.failed` 诊断结论）；
5. **全量完成交付**：`[OMP][<project_id>] 全量 N 张卡通过验收（.complete）`，同步生成最终交付清单（服务地址、端口、启停命令、门禁全绿结果）。

### 5.2 Peanut 侧改造清单（后续实施）
1. **突破单仓锁死**：在 `peanut/limbs/tools/` 保留 `_fs.py` 对 `peanut` 本身代码的保护同时，新增独立的受控编排注册表（允许对已登记在 `omp-orchestrator/configs/*.env` 中的项目执行读状态/建仓调用，不开放任意宿主机路径写权限）。
2. **修复 `/at*` 协议与多项目路由**：
   - `orchestra/commands.py`：正则升级为 `^/(at[a-z]+(?:-[a-z]+)?)(?:\s+(.*))?$` 与前端 `useAtCommands.ts` 对齐；新增 `/atfactory <spec_path> <repo_dir>` 与 `--project <id>` 上下文切换；
   - `orchestra/service.py` & `orchestra/router.py`：支持多项目列表 `/v1/orchestra/projects` 与 `?project=<id>` 过滤，前端 `OrchestraDashboard.vue` 增加项目切换器；
   - `orchestra/service.py` 调用本地受控 `omp_factory.py` / `omp_sign.py` 边界：App 仅可发起白名单化工厂动作（`create_project`、`rearm`、`stop`、`resume`），签名动作由受控本地 CLI/Daemon 校验证书与权限后执行，Web 请求本身仍不直接暴露 `~/.omp-approve.key`。

---

## 6. 底层无人值守系统全景运作机制与文件清单

> 无论是否通过 Peanut 触发，底层无人值守编程均由 **三类目录** 协同驱动：`omp-orchestrator`（共享引擎）、`systemd`（定时脉冲）、目标仓库（代码/邮箱/状态）。

### 6.1 一次完整的周期是如何运转的（时序闭环）

1. **脉冲触发（每 15 分钟）**：`omp-runner-<project>.timer` 拉起 `run-phases.sh configs/<project>.env`。
2. **互斥锁与预检（Preflight）**：
   - 按 `realpath(REPO_DIR)` 的 MD5 在 `/tmp/omp-orchestrator-<hash>.lock` 上加 `flock -n`，同一仓库同时只允许一个周期运行（运行中再次触发会安全 skip）。
   - 校验 `.gitignore` 忽略 `/control/` 与 `/report/`、Git 工作树干净、项目角色声明唯一、不存在 `.stop` 停机令牌、且基线门禁（`EVALS_CMD`）必须为绿灯。
3. **消费控制指令（`control/action.json`）**：
   - 检查是否存在待处理 `action.json`（`retry` / `revert` / `stop`），使用 `OMP_APPROVE_KEY_FILE`（`~/.omp-approve.key`）校验 HMAC-SHA256 签名；校验通过后解除 `.failed` 阻塞、执行回滚或写入 `.stop`，并归档到 `control/actions/`。
4. **自动发卡（Planner Hook）**：
   - 若 `control/phases/` 下已无待执行的未完成卡，调用 `PLAN_CMD`（当前各项目均为确定性零 LLM 的 `omp_backlog.py` 读取 `docs/omp-backlog.json`）。
   - 找到第一张所有 `depends[]` 已 `.done` 且自身未 `.done`/`.failed` 的卡，产出 `.plan-last.json` 与草案；在 `CARDS_FROM_BACKLOG=1` 下自动晋升写入 `control/phases/<id>.md`。
5. **执行阶段卡（`run_phase`）**：
   - 用 `validate_card()` 静态校验五段式结构与 `# 允许改动` 合法性；
   - 拼接 `prompt-header.txt` + 阶段卡全文，以 `timeout -k 60 $OMP_TIMEOUT omp --cwd $REPO_DIR -p ...` 非交互拉起执行代理。
6. **独立门禁与四重验收（不信任代理自述）**：
   - **独立门禁重跑**：在干净子 shell 执行 `EVALS_CMD` 与 `ARCH_GUARD_CMD`，校验返回码 `0` 且输出含 `GATE_SUMMARY_LINE`（`RESULT: PASS`）；
   - **证据新鲜度**：校验 `report/evidence/<id>.md` 非空且修改时间晚于本轮起点 marker；
   - **改动作用域核查（`allow_violations`）**：比对 `git diff` 与 `git status`，所有变更路径必须落在 `# 允许改动` 白名单内且不命中 `# 禁止` 清单；
   - **非空改动核查**：禁止零改动混过关（明确声明不动代码的清理/署名卡除外）。
   - **全部通过**：将代理可能产生的自提交 soft-reset 后统一提交为 `auto: <id>`，落盘 `state/<id>.done`；
   - **任一失败**：将改动导出到 `evidence/<id>.failed.diff` / `.failed.status` 与 `state/<id>.failed.json`，执行 `git reset --hard $base` + `git clean -fdq` 保持仓库绝对干净，落盘 `state/<id>.failed` 并递增 `.failed.count`。
7. **旁路自愈、诊断、记忆、告警、看板定时器**：
   - **每 5 分钟 `omp_selfheal.py`**：扫描纯「越权改动」失败，若全部路径非受保护文件，自动扩充卡面与 `omp-backlog.json` 并重排；
   - **每 10 分钟 `omp_dispatch.py`**：扫描未诊断的 `.failed`，先做瞬态故障快判，再对齐 `SPEC_FILE` 调用 `:8317` 强 LLM 进行诊断与有界修复，写出带签名的 `action.json`；
   - **每 15 分钟 `omp_memory.py`**：按游标把新增 `.done`/`.failed` 结果写入项目专属 Hindsight bank（`:18888`），供后续诊断召回历史经验；
   - **每 5 分钟 `omp_alert.py`**：扫描新失败、连败停滞、脏工作树阻断及全部完成，向手机端与控制面推送提醒；
   - **每 1 分钟 `omp_status.py`**：汇总状态生成 `report/STATUS.md` 与 `report/STATUS.html`（由 `omp-status-serve.service` 在 `:8890` 托管）。

### 6.2 全链路核心文件清单

| 所属层级 | 文件路径 | 核心职责 |
| :--- | :--- | :--- |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/run-phases.sh` | 核心主控脚本：加锁、预检、消费 `action.json`、发卡、拉起 `omp`、门禁四重验收、提交或回滚 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/prompt-header.txt` | 拼接在每张阶段卡头部的通用无人值守执行规范提示词 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/configs/<project>.env` | 单项目配置文件：定义 `PROJECT_ID`、`REPO_DIR`、`SPEC_FILE`、门禁命令、Hindsight bank 等 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/env.json` | 诊断/规划 LLM 网关配置（`:8317` 端点、多模型容错链、密钥来源，不再依赖 MaxKB） |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_llm.py` | 统一 `:8317` OpenAI 兼容网关客户端，内置模型容错切换与假 200 错误检测 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_backlog.py` | 零 LLM 确定性发卡器：按依赖 DAG 从 `<repo>/docs/omp-backlog.json` 提取下一张卡 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_selfheal.py` | 一级纯脚本自愈器：对非受保护伴生文件的纯越权改动自动扩卡重排（上限 2 次） |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_dispatch.py` | 二级 Spec 对齐自动排障大脑：综合说明书/日志/diff/记忆裁决并签名写入 `action.json` |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_ga.py` | 兼容包装器：供外部按 `--prompt-file` 协议调用 `:8317` 诊断模型 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_plan_next.py` | 说明书续建规划器：backlog 跑完但说明书未交付完时，LLM 读**全文分块**写出下一批五段式卡；同文件 `--check-coverage` 是确定性覆盖审计（条目→done 卡的完成证据） |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_coverage_gate.py` | 覆盖闸门：账本必须对**当前版本**说明书算出、审计条目数 > 0、未覆盖数为 0 才许写 `.complete`；任何拿不准都判红 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_watchdog.py` | 无人值守守护：只处理"再也不会有组件再动一次"的死锁（脏树+长跑 cycle、宿主锁残留、`.failed` 无诊断、`.plan-err` 陈旧），每个动作留审计 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_plan.py` | 按需单卡规划器（供 `/atcode` 使用，已迁移至 `:8317`）及 `--ingest` 草案签名晋升 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_sign.py` | 唯一人工/受控签名工具（`approve` / `rearm` / `revert` / `stop` / `sign` / `verify`） |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_alert.py` | 主动推送器：推送失败、STOP、连败停滞、脏工作树与全部完成事件 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_memory.py` | 长期记忆桥接：读写 Hindsight `:18888` 项目隔离记忆库 |
| **共享引擎** | `/vol1/1000/program/omp-orchestrator/engine/omp_status.py` | 状态聚合器：生成目标仓库的 `STATUS.md` 与 `STATUS.html` |
| **调度运维** | `/vol1/1000/program/omp-orchestrator/systemd/omp-*-<project>.{service,timer}` | 6 类后台服务与定时器（`runner`/`selfheal`/`dispatch`/`alert`/`memory`/`status`）及 `:8890` 面板服务 |
| **调度运维** | `/vol1/1000/program/omp-orchestrator/install-units.sh` | 单元自检（`--selftest`）、差异比对（`--dry`）与同步安装脚本 |
| **目标仓库** | `<REPO>/docs/ARCHITECTURE.md` & `docs/API_CONTRACT.md` | 架构需求说明书与接口契约单一真相源 |
| **目标仓库** | `<REPO>/docs/omp-backlog.json` | 已审定阶段卡有序 DAG 清单 |
| **目标仓库** | `<REPO>/run_tests.py` & `tests/` | 只读自动化验收门禁 |
| **目标仓库** | `<REPO>/control/phases/*.md` | 当前生效的五段式阶段执行卡 |
| **目标仓库** | `<REPO>/control/action.json` & `control/actions/` | 控制指令单次信箱及已消费归档审计目录 |
| **目标仓库** | `<REPO>/report/{state,evidence,logs}/` | 运行状态标记（`.done`/`.failed`/`.stalled`/`.complete`）、完成证据、失败 diff 与全量日志 |
| **安全凭证** | `~/.omp-approve.key` | mode 600 的 64 位 Hex HMAC 私钥，隔离执行代理与审批控制面 |
| **Peanut 入口** | `/vol1/1000/program/peanut/orchestra/{commands,router,service}.py` | Peanut Web 聊天 `/at*` 拦截、REST 接口与管理台后端 |
| **Peanut 入口** | `/vol1/1000/program/peanut/frontend/src/pages/OrchestraDashboard.vue` & `useAtCommands.ts` | Peanut 前端无人值守监控面板与 `/at*` 快捷指令解析 |

---

## 7. 分期落地计划

- **Phase 0（本轮同步完成）**：
  - 形成本需求与架构说明书文件；
  - 在 `omp-orchestrator` 彻底移除 MaxKB `:8081` 依赖，引入 `omp_llm.py`（直连 `:8317` 多模型容错链），升级 `omp_dispatch.py`、`omp_ga.py`、`omp_plan.py` 并修复 `omp_alert` 导入与 HMAC 签名闭环；
  - 消除 `prompt-header.txt` 中的 `peanut` 仓库名硬编码。
- **Phase 1（执行引擎增强 — `run-phases.sh` 已升级）**：
  - **说明书交付 ≠ backlog 跑完**：`omp_backlog.py` 在每张卡 `.done` 后只报 `done:true`（`BACKLOG-DRAINED`），不再自行写 `.complete`；runner 转 `NEXT_CMD` 续建规划器，并按 `COV_CMD` 确定性账本 + `omp_coverage_gate.py` 逐条验证；账本对不上当前说明书就拒绝收工。
  - **覆盖审计口径**：说明书条目（≥40 字的正文段）算"已覆盖"仅当某张 **done** 卡的**完成证据**点名了它的路径/路由，或正面点名该章节；「须 0 命中/为空/无差异」这类负向断言与 `允许改动` 列表一律不算——否则搬迁卡会把"副本已删"记成"能力已交付"（tianjige R1 就是这样假绿过一次）。
  - **规划器护栏在 python 里而不在提示词里**：`允许改动` 不得含 `tests/`、`run_tests.py`、`control/`、`report/`、`docs/`、`.gitignore`；id 不得与已有卡冲突（被拆父卡预留的 `NN[a-z]` 兄弟除外）；`depends` 必须闭合到 done∪本批；被拒的卡记进 `docs/omp-backlog.json#_rejected` 供下一轮避坑。
  - **无人值守守护 `omp_watchdog.py`**：见 6.1 的 `omp-watchdog-<project>.timer`。
  - 在 `run-phases.sh` 支持动态 `${PROJECT_ID}` 上下文、消费 `RETRY_WITH_HINT` 与 `SPLIT_CARD` 动作、增加阶段完成主动汇报钩子。
- **Phase 2（`omp_factory.py` + Peanut 多项目控制面落地）**：
  - 开发 `omp_factory.py` 实现「说明书路径 + 新仓库位置」全自动建仓/建库/写门禁/拆卡/配 user-level systemd；
  - 升级 Peanut `orchestra/` 支持 `/atfactory` 入口、多项目状态看板与受控工厂调度。
