# Agent Skills

我的 AI Agent 技能集合，分享日常工作中使用和改进的协作方法。每个技能独立放在 `skills/` 下，按需安装。

## 技能列表

| 技能 | 用途 |
| --- | --- |
| [agent-team](skills/agent-team/SKILL.md) | 由主 Agent 规划和验收，按任务难度选择子 Agent，分配完整任务，减少重复阅读、轮询和返工。 |

## 安装

在 Codex 中输入：

```text
请使用 skill-installer 安装这个技能：
https://github.com/sunsetyyun/agent-skills/tree/main/skills/agent-team
```

也可以下载本仓库，将 `skills/agent-team/` 整个目录复制到 `~/.codex/skills/agent-team/`。如果配置了 `CODEX_HOME`，则放到该目录下的 `skills/agent-team/`。

安装后，在下一轮对话中调用技能。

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

## 目录

```text
skills/
└── agent-team/
    └── SKILL.md
```

后续技能会继续按独立目录加入。
