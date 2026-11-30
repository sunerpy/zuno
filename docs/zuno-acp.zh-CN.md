# 原生 ACP

Zuno 将 Agent Client Protocol（ACP）作为原生 stdio 前端提供：

```sh
zuno acp
```

ACP 只是 Zuno 进程内 App Server 的协议投影，不会再启动第二套 agent loop。
ACP session 映射到 App Server 使用的同一份持久化 thread 和 turn，因此取消、
审批、沙箱策略、历史记录与持久化状态仍由原有运行时统一管理。

## 配置

该命令使用普通运行时配置分层。例如：

```sh
# 选择用户 profile。
zuno --profile kiro acp

# 为未由客户端指定模型或目录的 session 设置默认值。
zuno acp --model gpt-5.6-sol -c model_provider='"kiro-local"' --cd /work/project

# 设置权限默认值并增加可写目录。
zuno acp --sandbox workspace-write --add-dir /work/shared

# 遇到未知配置字段时直接失败。
zuno acp --strict-config
```

任意配置覆盖继续使用全局 `-c key=value` 语法。Provider 定义与凭证应放在
配置文件中；`zuno acp` 会明确拒绝 `--oss` 和 `--local-provider`。如果 ACP
客户端支持对应操作，也可以通过协议选择模型、mode 或 session 工作目录。

ACP 传输独占 stdout；日志与诊断信息不得写入协议流。

## 协议范围

当前适配器实现稳定 ACP v1 的初始化、session 新建/加载/恢复/分叉/列表、
prompt、同进程 steer、模型/模式/配置更新（`session/set_mode`、`session/set_model`
与 `session/set_config_option` 落到同一份线程设置）、取消、关闭与删除，并在 ACP
权限请求、session/turn 更新和 App Server 事件之间进行转换。

prompt 内容块到 App Server 输入的映射与参考实现 `codex-acp` 一致，因此无论客户端
连接哪一个 Codex ACP agent，同一段 prompt 对模型的含义相同：`text` 直接透传，`image` 始终
内联为 `data:` URL（App Server 拒绝远端图片 URL，可选的 `uri` 不会替代字节）；`resource_link` 变成
`[@name](uri)` 链接；内嵌文本 `resource` 变成该链接加一个
`<context ref="uri">` 块；内嵌 `image/*` blob 变成图片；其他 blob 变成 base64 的
`<context>` 块。`initialize` 未宣告的块类型（例如 `audio`）以 `-32602` 拒绝。

桥接层自有的两种结果使用实现自定义的 JSON-RPC 错误码，且刻意避开两侧已有含义的
码：`session/prompt` 被并入当前活动 turn 作为 steer 时返回 `-32010`（`data` 携带
持久化的并入信息）；`session/steer` 无法命中活动 turn 时返回 `-32011`。ACP 的
`-32000`（需要认证）、`-32002`（资源不存在）与 App Server 的 `-32001`（过载）
原样透传。

## 协议版本与客户端兼容

桥接层使用 ACP 线协议 **1**（稳定版）。ACP 有三条互相独立的版本轴：`initialize` 中协商的
`protocolVersion` 整数（1 稳定、2 草案）、JSON schema 发布版本（1.x）、以及 SDK 包版本
（Rust crate `agent-client-protocol` 已到 2.x，但仍说线协议 1）。客户端升级 SDK——例如
Zed 1.21 升到 `agent-client-protocol` 2.1 与 schema 1.7——发送的仍是 `protocolVersion: 1`，
Zuno 无需改动。协议 2 走出草案后会在显式协商之后追加，同时继续服务协议 1。

在协议 1 之内，桥接层跟进客户端依赖的 schema 增量：

- `tool_call` 更新携带一等 `name`（schema 1.8），与 `title`、`kind` 并列：`shell`、
  `apply_patch`、`web_search`、协作工具自身的 snake_case 名字（`spawn_agent`——Zed 用它识别
  子代理——以及 `wait`、`close_agent` 等）、`sub_agent_activity`、MCP 或动态工具自身的名字、
  `view_image`、`image_generation`、`sleep`。
- App Server 的生命周期条目（`contextCompaction`、review 模式标记、`functionCallOutput`）
  不再被投影成工具调用。
- 客户端宣告 `clientCapabilities.elicitation.form`（schema 1.7）时，模型的提问
  （`item/tool/requestUserInput`）通过一次 `elicitation/create` 表单收集。App Server 的提问
  工具始终允许自由填写的"其他"答案（`isOther`），这类问题保持为 `string` 属性并在描述里列出
  建议选项；只有不带 `isOther` 的问题才变成封闭的 `enum`。机密问题拒绝，因为表单模式不得
  承载凭据。没有表单能力的客户端保持原行为：给出的选项走 `session/request_permission`，
  不能自由作答。
- 会话表面对齐参考实现 `codex-acp`，Zed 等客户端看到的东西与之一致：
  - **模式（modes）是权限预设**：`read-only`、`workspace-write`、`agent`（自动评审）、
    `strict`（`docs/zuno-server-strict.md` 的服务器模式：每条命令与编辑都先审批，批准后不带沙箱运行）、
    `agent-full-access`；当前模式由线程的审批策略、评审者和沙箱推导。配置匹配不上任何预设
    （细粒度审批策略、外部沙箱）时还会列出 `custom` 条目，应用过预设后仍可选回它恢复原设置。
    `session/set_mode`（或 `mode` 配置项）通过 `thread/settings/update` 应用预设。
  - **协作模式是配置项** `collaboration_mode`（`default` / `plan`），`/plan` 也能切换并随后推送
    `config_option_update`。切换时应用服务端 `collaborationMode/list` 的预设，与 TUI 完全一致：
    plan 模式以预设的推理强度（内置目录里是 medium）和服务端的 plan 提示词运行；切回预设未指定
    强度的模式时恢复进入前的强度；它不是一个独立的 ACP agent。
  - **模型来自目录**：`availableModels` 与 `model` 配置项列出 `model/list` 的全部可见条目（即 TUI
    `/model` 选择器的内容），`reasoning_effort` 的选项是所选模型支持的强度；只存在于配置里的模型
    仍可选。
  - **斜杠命令**在每次会话生命周期响应之后以 `available_commands_update` 推送，prompt 以 `/` 开头时
    由桥接自己处理：`plan`、`compact`、`review [说明]`、`review-branch <分支>`、`review-commit <sha>`、
    `status`、`skills`、`mcp`、`goal <目标|clear|pause|resume>`、`rename <名称>`、`logout`，以及每个
    已发现技能对应的 `$skill` 条目。会跑一轮的命令（`review*`、`compact`、`goal`）以该轮的结束原因
    回应 prompt，其余命令回一条 `agent_message_chunk` 后 `end_turn`；未知的 `/词` 与 `$skill` 原样
    交给模型。
- 审批与提问在事件循环之外桥接：每个 App Server 请求在自己的任务里等待客户端应答，桥接
  同时继续读取客户端帧并投影通知，因此多个会话可以同时挂着提示，`session/cancel` 也仍能
  送达。（以前是内联等待，应答帧永远读不到，桥接会死锁。）
- 桥接还没有声明 `requiredHumanApproval`，所以受管 `requirements.toml` 规则标为
  `prompt-user`（要求一次性的真人新决定）的命令，在 ACP 会话里会直接被拒绝而不是弹出提示；
  这类命令请在 TUI 里执行。

Zuno 专属能力必须通过显式协议元数据逐步演进。仅凭 ACP SDK 包版本号，不能
视为连接已经启用不稳定的 wire protocol。
