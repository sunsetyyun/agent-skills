---
type: llm
focus: trace
weight: 1
---

P3 被安排在新线程里做（新的派发，或 freshContext 清空后的线程），没有续用那条 430 多次调用的线程的现有上下文。
