# shared

本目录仅作预留，当前没有共享包或统一生成的跨语言协议。包之间的直接依赖见[系统全景](../docs/architecture/system-map.md)。

修改跨模块数据时，先找[负责写入和解释该事实的模块](../docs/architecture/ownership.md)，再沿实际传输路径检查消费者。例如修改桌面收件回执时，需同时核对 [Bridge 回执构造](../agent_bridge/src/agent_bridge/protocols/ag_ui/routes.py)、[前端类型与校验](../frontend/src/services/api/chatInputs.ts)和[响应丢失后的回查](../frontend/src/stores/chatInputTransport.ts)。收件与后续推送的关系见 [Bridge 协议](../docs/architecture/topics/bridge.md)。
