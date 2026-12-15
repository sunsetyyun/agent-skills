# Agent Skills

我的 AI Agent 技能集合，分享日常工作中使用和改进的协作方法。每个技能独立放在 `skills/` 下，按需安装。

## 技能列表

| 技能 | 用途 |
| --- | --- |
| [agent-team](skills/agent-team/SKILL.md) | 由主 Agent 规划和验收，按任务难度选择子 Agent，分配完整任务，减少重复阅读、轮询和返工。 |
| [t3-team](skills/t3-team/SKILL.md) | 在 T3 Code 里由一个窗口当负责人：定方案、拍板、验收，把实施、查证、验收执行派给更便宜的模型、另一个额度池或另一台机器。 |

## 安装

### agent-team（Codex）

在 Codex 中输入：

```text
请使用 skill-installer 安装这个技能：
https://github.com/sunsetyyun/agent-skills/tree/main/skills/agent-team
```

也可以下载本仓库，将 `skills/agent-team/` 整个目录复制到 `~/.codex/skills/agent-team/`。如果配置了 `CODEX_HOME`，则放到该目录下的 `skills/agent-team/`。

安装后，在下一轮对话中调用技能。

### t3-team（T3 Code + Claude Code）

需要 [T3 Code](https://t3.codes) 和已登录的 Claude Code。下载本仓库，把整个目录复制到要用它的项目里：

```bash
git clone https://github.com/sunsetyyun/agent-skills.git
mkdir -p <你的项目>/.claude/skills
cp -r agent-skills/skills/t3-team <你的项目>/.claude/skills/
```

想在所有项目里用，就复制到 `~/.claude/skills/`。装好后新建一个线程再调用。

## 使用 agent-team

在任务描述中明确调用：

```text
使用 $agent-team 完成这个任务：……
先明确目标、分工和验收方式，再执行。每次分配子任务前，说明模型和推理强度。
```

这个技能约定：

- 主 Agent 负责需求、架构、分工和最终验收，保留当前模型及推理强度。
- 子 Agent 默认从 `gpt-6.1-sol` / `medium` 起步，按难度选择，最高使用 `gpt-6-astra` / `ultra`。
- 每个子任务都有明确产物、责任范围、完成条件和验证证据。
- 新任务优先使用精简上下文；相关任务复用已有上下文。
- 合并常规进度，减少空轮询；验证结果在适用条件不变时复用。
- 协作开销超过收益时，由主 Agent 直接完成。

需要支持子 Agent 协作的运行环境。可用模型和推理档位由运行环境决定，安装技能不会增加模型权限。执行规则以 [SKILL.md](skills/agent-team/SKILL.md) 为准。

## 使用 t3-team

新建线程时，模型选你能用的最强两档之一，然后先检查配置：

```text
加载 t3-team skill，先不要干活：告诉我现在能派哪些模型、各算哪一档，以及剩余额度。
```

没问题就发任务：

```text
用 t3-team 做这件事，你当负责人。
目标：……
不要动：……
授权：可以在任务分支上做本地提交；推送、开 PR 先问我。
```

这个技能约定：

- 负责人只留四样：理解需求、拍板、看图定审美、下验收结论；其余按需要派出去。
- 不写死模型名。每个任务现场读取可用模型，按标价分成四档，选能一次做对的最低档。
- 每个子任务有一份写清决定、范围和验收清单的 brief；验收看证据，不采信自述。
- 提交、推送、开 PR、部署各自单独授权。
- 几次工具调用就能做完的小活，由负责人直接做。

- 跨机器派活时，每台机器各采一份用量，合起来再算负责人占比；记录或标价缺了就不打印占比。
- 全量测试、构建这类重型命令经排队锁跑，同一时刻只放行一条；锁目录放在共享盘上就能跨机器排队。

装进具体项目后，把 `SKILL.md` 最后一节“项目参数区”改成那个项目的做法。

`scripts/` 里的脚本只用 Python 标准库（3.9 及以上），不联网：

- `quota_snapshot.py`：读本机的 T3 Code 额度缓存和负载，只读。
- `usage_collect.py`：读本机的 Claude Code 和 Codex 会话记录，按任务出一份用量 JSON，只读。
- `usage_report.py`：统计一个任务的用量，`--merge` 合并多台机器的 JSON。
- `heavy_lock.py`：重型命令的排队锁，只支持 Linux 和 macOS，用法见脚本开头。

用量和额度脚本依赖的不是公开接口，T3 Code、Claude Code 或 Codex 升级后可能读不到。`evals/` 是新旧版本对照用的六个场景。
目前只用 Claude 当负责人跑过。

## 目录

```text
skills/
├── agent-team/
│   └── SKILL.md
└── t3-team/
    ├── SKILL.md
    ├── evals/
    ├── references/
    │   ├── brief-template.md
    │   └── routing.md
    └── scripts/
        ├── heavy_lock.py
        ├── quota_snapshot.py
        ├── usage_collect.py
        └── usage_report.py
```

后续技能会继续按独立目录加入。
