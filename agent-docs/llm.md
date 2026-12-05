# 模型调用（Provider / text_chat）

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：插件要调用 AstrBot 的大模型 / Provider 时，怎么取模型、怎么发请求、失败怎么办。**方向相反的一页**是 [`llm-tools.md`](llm-tools.md)（把插件功能注册成工具、让模型调用）。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 什么时候读这一页

- 功能里要「让模型生成文本 / 判定 / 看图 / 总结」，或要读取 Provider 的 `api_base` / `api_key` 时。
- 只做连通性探测或余额查询、不生成内容的，读「只读使用 Provider」一节即可。

## 取 Provider

新版有异步取法，旧版只有同步取法——**异步优先、同步回退**，不要只写一种：

```python
from astrbot.api.provider import Provider  # 类型注解用；版本无此导出时改 object 并去掉注解

async def _get_provider(self, umo: str | None = None) -> Provider | None:
    getter = getattr(self.context, "get_using_provider_async", None)
    if callable(getter):
        return await (getter(umo=umo) if umo else getter())
    return self.context.get_using_provider(umo) if umo else self.context.get_using_provider()
```

- 取不到模型就返回 `None`，由**调用方**决定报错还是降级，不要在这一层吞掉。
- 不要依赖模块顶层 `astrbot.core.provider.*` 的具体路径（版本间会挪）；用 `astrbot.api.provider` 暴露的类型，或干脆鸭子类型（`getattr(provider, "text_chat", None)`）。

## 指定用哪个模型（配置项）

配置里让用户选模型，用 `_special: "select_provider"`，**留空 = 当前会话的对话模型**：

```json
"provider_id": {
  "type": "string",
  "description": "用哪个提供商",
  "default": "",
  "_special": "select_provider",
  "hint": "留空 = 用当前会话的对话模型；必须支持图像输入时才填多模态模型"
}
```

按 id 解析时用 `get_all_providers()` 匹配 `provider_config["id"]`（跨版本稳定的公开入口），匹配不到回退当前会话模型并 `logger.warning`：

```python
async def _resolve_provider(self, provider_id: str, umo: str | None = None):
    if provider_id:
        for p in self.context.get_all_providers() or []:
            cfg = getattr(p, "provider_config", None) or {}
            if str(cfg.get("id", "")) == provider_id:
                return p
        logger.warning(f"[{PLUGIN_NAME}] 找不到配置的模型 {provider_id}，改用当前对话模型")
    return await self._get_provider(umo)
```

新增这个配置项同样**三处同步**：`_conf_schema.json` + 代码读取 + README 配置表（见 [`config.md`](config.md)）。

## 发请求

- 文本：`response = await provider.text_chat(prompt=..., system_prompt=..., contexts=[...])`，取 `response.completion_text`。
- 流式：`async for chunk in provider.text_chat_stream(...)`——只有「边生成边推给用户」才用，否则用非流式更省事。
- `contexts` 是历史消息 dict 列表，`system_prompt` 放人格 / 约束。
- **会话隔离：** 独立问答（审查、判重、分类）一律 `contexts=[]` 且不传 `session_id`，绝不能把内部问答写进用户的聊天历史；只有需要多轮连续对话时才传历史，并按配置截断轮数。
- **多模态：** `text_chat` 的图片参数只吃**路径 / URI，不吃 bytes**（先落临时文件再传）；配置 `hint` 要写明「必须支持图像输入」。

## 失败语义（硬规则）

- 超时、取不到模型、模型不支持图像、返回解析不出来——**一律禁止静默当作成功**：
  - 判定类（审核 / 放行 / 拦截）：绝不能把失败当成「通过 / 放行」；要么显式报错，要么按用户配置的 `fail_action` 兜底，且**默认行为必须写进该配置项的 `hint`**。
  - 生成类：可以降级（返回空串），但必须 `logger.error` 带 `[{PLUGIN_NAME}]`，不允许 `except: pass`。
- 统一用 `asyncio.wait_for(..., timeout=float(...))` 收口，超时值来自配置、配 `slider`。
- **计费保护：** 同一输入在 TTL 内命中缓存就别重复请求（按内容哈希，失败结论不缓存）；日志**不打提示词全文、不打图片内容**，模型原文只进 `debug` 且截断。
- 需要成本可见时，从 `response` 的 `usage` / `prompt_tokens` / `completion_tokens` 读数记入统计，不要自己估算。

## 只读使用 Provider（不生成内容）

- 查余额 / 列模型 / 探活：`provider.provider_config` 取 `api_base` / `id`；`get_using_provider(umo=...)` 取当前会话模型；探活可 `provider_manager.get_provider_by_id`。
- 这类用途**不得把 Provider 的 key 打进日志**，要展示时用 `_mask_key` 之类的遮罩。

## 分类与文档

- 用了模型 **不代表** 分类就是 `ai_context`：按**主要用途**选 `category`（见 [`metadata.md`](metadata.md)）；只有「接入新的模型 / 语音 / 向量服务」才算 `provider_adapter`。
- README 要写一句「模型依赖」（需要什么能力的模型、留空用什么），配置表列出模型选择项（中文名（`provider_id`））。
