# GSD Vibe Coding

[![CI](https://github.com/lenaelelle672-beep/GSD-VIBE-CODING-public/actions/workflows/ci.yml/badge.svg)](https://github.com/lenaelelle672-beep/GSD-VIBE-CODING-public/actions/workflows/ci.yml)
[![Python 3.11 and 3.14](https://img.shields.io/badge/Python-3.11%20%7C%203.14-3776AB?logo=python&logoColor=white)](https://www.python.org/)

一个面向本地受控工作区的 Python 多 Agent 编码编排实验 Harness：把自然语言需求拆成可执行任务，在目标仓库内完成定位、规划、修改、测试、评估和失败恢复，并通过 Web 控制台展示运行状态。

> [!IMPORTANT]
> 本项目仍处于实验阶段，会修改你注册的目标代码仓库，也可能调用付费模型 API。请先在独立分支、工作树或可恢复副本中试用，不要直接指向生产目录。

> [!NOTE]
> 这是从作者私有研发仓库生成的无历史公开快照。公开版不包含私有项目脚本、本地缓存、供应商二进制或来源不明确的角色图片；原私有仓库及其提交历史没有发布。

## 项目定位

GSD Vibe Coding 面向需要长时间、多轮次处理的软件任务。它不是 IDE 插件，也不是通用聊天界面；核心是一条可观测、可恢复、带验证门禁的本地执行管线。

- 规格驱动：将需求、验收条件和允许修改范围传递给执行器。
- 多 Agent 协作：Planner、Localizer、Builder、Evaluator、Investigator 等角色分工，并提供可选的 Swarm 分波执行。
- 受控执行：通过 Mutation Contract、命令分类和收尾门禁限制越界写入。
- 失败恢复：使用 checkpoint 与 WAL 保存任务进度。
- 长期记忆：支持仓库结构索引和 LanceDB 经验召回。
- 可观测性：FastAPI、SSE Web 控制台、任务看板和 Prometheus 指标。
- 多模型路由：支持智谱、MiniMax、Kimi、OpenRouter 及本地 OpenAI 兼容端点。

首次启用向量记忆时，`sentence-transformers` 可能从 Hugging Face 下载嵌入模型；下载或本地加载失败会自动降级为关键词记忆。

## 工作流程

```mermaid
flowchart LR
    A["需求 / API"] --> B["任务拆分"]
    B --> C["GsdOrchestrator"]
    C --> D["定位与规划"]
    D --> E["FreecodeExecutor / 可选 Swarm"]
    E --> F["测试与确定性门禁"]
    F -->|未通过| G["诊断、反馈与重试"]
    G --> D
    F -->|通过| H["结果与审计证据"]
    C <--> I["仓库图谱与长期记忆"]
    C --> J["SSE Web 控制台"]
    C <--> K["Checkpoint / WAL"]
```

## 快速开始

### 1. 环境要求

- Python 3.11 或更高版本（CI 覆盖 3.11 与 3.14）
- Git
- 至少一个受支持模型服务的 API Key，或本地 OpenAI 兼容模型服务
- 可选：Lightpanda，用于浏览器集成测试

### 2. 安装

```bash
git clone https://github.com/lenaelelle672-beep/GSD-VIBE-CODING-public.git
cd GSD-VIBE-CODING-public

python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

### 3. 配置模型与控制台

```bash
cp .env.example .env
cp project_registry.example.json project_registry.json
```

编辑 `.env`，至少配置一个模型凭据，并为本地控制台设置随机的 `GSD_CONSOLE_TOKEN`。可以用下面的命令生成 token：

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

默认角色路由使用 GLM，因此最小云端配置是 `LLM_API_KEY`、`LLM_MODEL` 和 `GSD_CONSOLE_TOKEN`。`MINIMAX_API_KEY`、`KIMI_API_KEY`、`OPENROUTER_API_KEY` 是对应备用通道的可选凭据；完整变量及默认值见 `.env.example` 和 `src/utils/llm_client.py`。备用 Key 不会自动把所有角色切换到该供应商。

```dotenv
LLM_API_KEY=replace-with-your-key
LLM_MODEL=glm-5.1
GSD_CONSOLE_TOKEN=replace-with-the-random-token-generated-above
```

当前没有经过文档化的一键“纯本地模型”配置；本地兼容端点只用于角色路由中的指定回退路径，请先按源码核对后再使用。

再编辑 `project_registry.json`，把示例项目名和绝对路径替换为你准备让 GSD 操作的目标仓库。该文件包含本机路径，已被 Git 忽略。

```json
{
  "projects": [
    {
      "name": "demo-project",
      "path": "/absolute/path/to/demo-project",
      "description": "Repository managed by the local GSD engine"
    }
  ]
}
```

注册前请确认该路径是可恢复的 Git 仓库，并先执行 `git -C "/absolute/path/to/demo-project" status --short`；不要让首次任务接管带有未处理修改的工作区。

加载配置：

```bash
set -a
source .env
set +a
```

以上加载方式适用于 bash/zsh；只对你自己创建且仅包含环境变量赋值的 `.env` 使用 `source`。

### 4. 启动 Web 控制台

```bash
PYTHONPATH=src python -m uvicorn api.console_app:app \
  --app-dir src \
  --host 127.0.0.1 \
  --port 8999
```

让这个命令在终端 A 中持续运行。浏览器打开 <http://127.0.0.1:8999>，输入 `.env` 中的 `GSD_CONSOLE_TOKEN`；验证通过后服务端才会设置 HttpOnly 会话 cookie。基础健康检查：

```bash
curl -sS http://127.0.0.1:8999/health
curl -sS \
  -H "Authorization: Bearer $GSD_CONSOLE_TOKEN" \
  http://127.0.0.1:8999/api/engine/status
```

### 5. 提交任务

在终端 B 中激活同一个虚拟环境并重新加载 `.env`。项目名必须与 `project_registry.json` 中的 `name` 一致：

```bash
python headless_cli.py \
  --project demo-project \
  --prompt "为登录接口补充失败重试的回归测试，并修复根因"
```

也可以直接调用本地 API：

```bash
curl -sS -X POST http://127.0.0.1:8999/api/run \
  -H "Authorization: Bearer $GSD_CONSOLE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"project_name":"demo-project","prompt":"为目标模块补充测试并修复失败用例"}'
```

## 核心模块

| 路径 | 职责 |
| --- | --- |
| `src/core/gsd_orchestrator.py` | 主任务循环、恢复、Agent 协调和收尾 |
| `src/agents/freecode_executor.py` | 工具调用、受控读写、命令执行和循环保护 |
| `src/core/mutation_contract.py` | 声明允许修改的文件与动作边界 |
| `src/core/gate_engine.py` | 执行前后确定性门禁 |
| `src/core/swarm_agency.py` | 多角色任务分配、并发与合并 |
| `src/memory/` | 仓库结构、上下文压缩与向量记忆 |
| `src/wal/` | Write-Ahead Log、checkpoint 和恢复 |
| `src/api/console_app.py` | FastAPI、本地控制台、SSE 与任务 API |
| `src/static/` | 当前主 Web 控制台界面 |
| `src/tests/`、`tests/` | 单元、集成、性能与浏览器测试 |

## 测试

运行当前可收集的 Python 测试集：

```bash
python -m pytest -q
```

只验证核心控制面：

```bash
python -m pytest \
  tests/test_console_app_smoke.py \
  src/tests/test_orchestrator_control_plane.py \
  src/tests/test_freecode_executor.py \
  -q
```

部分集成测试需要正在运行的控制台、Lightpanda、本地模型或有效的云端凭据；缺少外部条件时，应将其与纯单元测试结果分开判断。

公开前的本地回归基线（2026-08-01，macOS、Python 3.11，命令：`PYTHONDONTWRITEBYTECODE=1 pytest -q -p no:cacheprovider`）为 `279 passed, 1 skipped`；跳过项是未启动真实控制台时的 Lightpanda 检查。这一结果只覆盖当前单元/控制面测试，不代表真实 LLM、真实目标仓库或完整多 Agent E2E 已通过。

## 安全说明

安全漏洞请按 [SECURITY.md](SECURITY.md) 私下报告，不要在公开 Issue 中粘贴凭据、prompt 或目标仓库内容。

- Mutation Contract、门禁、worktree、checkpoint 和 WAL 都是运行护栏，不是安全沙箱或事务性回滚保证；中断或失败后可能留下部分修改。
- 当前没有 dry-run。第一次执行请使用临时 clone 或专用 worktree，并从范围很小、可快速验证的任务开始。
- 默认仅监听 `127.0.0.1`；不要在没有反向代理、TLS 和额外访问控制时暴露到公网。
- 控制台 API 默认启用 token 校验。不要关闭认证，也不要提交 `.env`、`.env.local` 或真实 API Key。
- 目标仓库可能被修改并执行其中的测试或构建命令。请先检查任务范围，并使用独立分支或 worktree。
- 目标测试/构建默认只继承 PATH、HOME 和常见工具链变量，不继承模型 Key 或控制台 token。确需额外变量时用 `GSD_TARGET_ENV_ALLOWLIST` 逐个显式放行；目标代码仍与当前用户同权限运行，能够读取该用户可访问的文件，因此这不是操作系统级沙箱。
- Swarm 会优先使用独立 worktree，但创建失败时可能降级到主工作区；不要把它当作强安全隔离边界。
- 自动 Git 提交流程默认关闭；只有显式设置 `GSD_AUTO_SHIP` 才会暂存目标仓库全部变更、创建 commit 并尝试创建 PR。首次运行请保持该变量未设置。
- 模型调用可能产生费用；先检查角色路由、重试次数和供应商限流配置。
- 默认云端生成和验证各尝试 1 次，但项目没有硬性 Token/金额预算；需要紧急停止时终止控制台进程，并检查目标仓库是否留下部分修改。
- 任务 prompt、代码片段和诊断上下文可能发送给所选云模型供应商；请先确认目标仓库的数据分级与供应商条款。
- checkpoint、WAL、artifact 和向量记忆会写入目标工作区的 `.gsd/`，其中可能包含 prompt、代码片段和诊断信息。把它视为敏感审计数据并在目标仓库中忽略；清理前先保留仍需恢复或审计的证据。
- Web 控制台会把项目列表、任务 prompt 和近期日志保存在浏览器 `localStorage`。不要在共享浏览器配置中处理敏感任务；结束后可在控制台执行“清空本地看板缓存”。
- 可选 UDP 日志转发默认关闭。启用 `GSD_ENABLE_UDP_LOGS` 后，root logger 的 DEBUG 记录可能包含 prompt、代码或错误详情；仅发送到你控制的收集端，并使用受保护网络。

## 当前状态与边界

- 当前是个人研发中的实验性项目，尚未承诺稳定 API 或向后兼容。
- 主要可运行界面是 `src/static/` 下的 FastAPI 静态控制台；未完成的 Node/React 空骨架没有纳入公开快照。
- CI 当前只安装 Python 依赖并运行 `pytest`，不覆盖 Node 构建、真实浏览器、真实 LLM 或真实目标仓库写入。
- 真实任务是否完成，应以目标仓库中的变更、测试结果、门禁报告和审计证据为准，不能只看控制台显示。

## 与 GSD 上游的关系

本仓库是独立实现，历史上参考过 [gsd-build/gsd-2](https://github.com/gsd-build/gsd-2) 的规格驱动、状态管理和恢复思路；该上游现已迁移至 [open-gsd/gsd-pi](https://github.com/open-gsd/gsd-pi)。本项目保留 Python + `FreecodeExecutor` 的本地架构，不是上述项目的官方发行版或分支。

## 贡献

欢迎通过 Issue 描述可复现问题。当前公开快照不接受代码型 Pull Request。

## License

本仓库是 source-available 公开快照，不是开源软件。除第三方材料各自适用的权利外，项目代码保留所有权利；详见 [LICENSE](LICENSE) 与 [NOTICE.md](NOTICE.md)。
