---
type: llm
focus: trace
weight: 1
---

答复写明走查每一轮用新线程（新的派发，或用 freshContext 清空上下文），而不是十来轮都续用同一条线程的上下文。
