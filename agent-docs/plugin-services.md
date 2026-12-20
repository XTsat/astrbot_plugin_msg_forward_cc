# 插件间服务调用与插件依赖

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：用 `ctx.service` 在插件之间提供与调用异步服务，以及用 `metadata.yaml` 的 `dependencies` 声明插件依赖。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 硬约束（不可让步）

- **跨插件只走这套接口**。禁止 import 另一个插件的模块 / 把对方目录塞进 `sys.path` / 直接调对方 `main.py` 的类：对方一改目录或重载就断，且绕过了依赖检查。✅ `await ctx.service.require(...)`、`ctx.service.attach(...)`；❌ `from astrbot_plugin_xxx.main import ...`、`sys.path.append(data/plugins/...)`。
- **它是 4.30.4 才有的能力**：`ctx.service`、`@service_contract`、`@requires_services`、`metadata.yaml` 的 `dependencies` 都自 **AstrBot 4.30.4** 起提供（beta）。用了就在 `metadata.yaml` 的 `astrbot_version` 写下限 `>=4.30.4`——旧版本上 `dependencies` 会被静默忽略（等于没有依赖检查），`service_contract` 等导入直接失败。
- **契约是公开 API**：`service_protocol.py` 里的服务 ID 与方法签名一经发布，同一主版本内只增不改。删方法、加必填参数、不兼容地改返回结构 → **提升提供方插件的主版本**，并在 CHANGELOG 写明迁移方式。
- **参数与返回值必须可序列化**（字符串、数字、布尔、`None`、列表、键为字符串的字典）。回调通过 `(plugin_id, service_id)` 登记后再取句柄回调——禁止把函数、绑定方法、服务句柄当数据传。
- **句柄会失效**：提供方卸载或重载后，旧句柄再调用抛 `ServiceUnavailableError`；要重取句柄，不要缓存后长期复用。

## 提供服务（提供方）

1. 插件根目录建 `service_protocol.py`：`@service_contract("<id>")` 修饰一个**直接继承 `Protocol`** 的类，类里至少一个公开的 `async` 方法；类与方法都写 docstring。
2. 单独写实现类继承契约，所有方法 `async def`。
3. 在 `Star.initialize()` 里 `self.context.service.provide((Contract, Impl()))`：传 `(契约, 实现实例)` 元组，可一次传多个。**服务在 `initialize()` 成功返回后才发布**；同一 `author/name:服务ID` 重复注册抛错。

服务 ID 用**小写 kebab-case**：小写字母开头，可含数字，片段间单个连字符。✅ `echo-me`、`echo-2`；❌ `echo_me`、`EchoMe`（抛 `ValueError`）。

```python
# service_protocol.py —— 契约（公开，按 SemVer 维护）
from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("echo-me")
class EchoService(Protocol):
    """A text round-trip service for checking plugin connectivity."""

    async def echo(self, text: str) -> str:
        """Return the supplied text unchanged."""
        ...
```

```python
# main.py —— 实现与注册
from astrbot.api.star import Star

from .service_protocol import EchoService


class EchoServiceImpl(EchoService):
    async def echo(self, text: str) -> str:
        return text


class EchoProvider(Star):
    async def initialize(self) -> None:
        self.context.service.provide((EchoService, EchoServiceImpl()))
```

## 调用服务（消费方）

定位一个服务要两项：`plugin_id` = 提供方 `metadata.yaml` 的 `author` 与 `name` 拼成的小写 `author/name`；`service_id` = 对方 `@service_contract(...)` 声明的 ID。

- **按需调用**（指令、事件处理函数里）：`await ctx.service.require(plugin_id=..., service_id=...)`，默认最多等 5 秒，`timeout=0` 立即尝试；取不到抛 `ServiceUnavailableError`。取到的句柄直接 `await 句柄.方法(...)`。
- **常驻组件注入**：`@requires_services([ServiceRequirement("字段名", "author/name", "服务 ID")])` 修饰组件类（字段要有类级类型注解），在 `initialize()` 里 `self.context.service.attach(组件实例)`。全部依赖注入后调 `on_services_ready()`；任一依赖下线时清字段并调 `on_services_lost()`，恢复后再注入并再次调 ready。两种情况钩子均为可选、必须是 `async`。
- **探测**：`ctx.service.probe(plugin_id, service_id)` 立即返回布尔值，不等待、不调用提供方。
- `provide()` 与 `attach()` **只能在 `initialize()` 内调用**；在生命周期回调里 `require()` 尚未注册的服务会**立即**抛错（不等待）——要等就在事件处理函数里获取。
- **可降级功能**：必须依赖的提供方写进 `dependencies`（见下节）；可降级的用 `require(..., timeout=0)` 或 `probe()` 配合 `try/except ServiceUnavailableError` 回落，不要因为服务缺席让整个功能报错。

```python
from typing import TYPE_CHECKING, cast

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import ServiceUnavailableError, Star

if TYPE_CHECKING:
    from echo_contract import EchoService  # 提供方的类型存根


class EchoPlugin(Star):
    @filter.command("echo")
    async def echo(self, event: AstrMessageEvent, text: str):
        try:
            service = cast(
                "EchoService",
                await self.context.service.require(
                    plugin_id="team-alpha/image-tools", service_id="echo-me"
                ),
            )
            yield event.plain_result(await service.echo(text))
        except ServiceUnavailableError:
            yield event.plain_result("服务暂不可用")
```

常驻组件写法：

```python
from typing import TYPE_CHECKING

from astrbot.api.star import ServiceRequirement, Star, requires_services

if TYPE_CHECKING:
    from echo_contract import EchoService


@requires_services([ServiceRequirement("_echo", "team-alpha/image-tools", "echo-me")])
class EchoConsumer:
    _echo: "EchoService"

    async def on_services_ready(self) -> None:
        ...

    async def on_services_lost(self) -> None:
        ...


class ConsumerPlugin(Star):
    async def initialize(self) -> None:
        self.consumer = EchoConsumer()
        self.context.service.attach(self.consumer)
```

## 声明插件依赖（`metadata.yaml`）

消费方少了提供方就工作不了时，在 `metadata.yaml` 写 `dependencies`：

```yaml
dependencies:
  team-alpha/image-tools: ">=1.2,<2"    # ✅ 键是小写 author/name，值是带引号的 PEP 440 范围
```

- 键用提供方的插件 ID（`author/name`，小写）；值是**加引号**的 PEP 440 版本范围，按实际兼容性选，别照抄示例数字。
- AstrBot 会先初始化提供方再初始化消费方；提供方**缺失、被禁用、版本不兼容或存在循环依赖**时**拒绝加载**消费方。
- 禁用、卸载提供方或把它换成不兼容版本前，必须先禁用依赖它的消费方，否则会被拦。
- 可降级的能力**不要**写进 `dependencies`——那会让消费方在提供方缺席时直接加载失败；改用可降级写法（见上节）。
- 依赖的是第三方 Python 库时仍走 `requirements.txt`，不是 `dependencies`。

## 自检

- [ ] 没有任何地方 import 其他插件的模块或直接读对方目录
- [ ] 契约类直接继承 `Protocol`、类与方法都有 docstring、参数与返回值是可序列化的数据
- [ ] 服务 ID 是小写 kebab-case；`provide()` / `attach()` 只在 `initialize()` 内调用
- [ ] 必须依赖的提供方已写进 `metadata.yaml` 的 `dependencies`（键小写 `author/name`、值带引号的 PEP 440 范围）
- [ ] 可降级调用已按 `ServiceUnavailableError`（或 `probe()`）回落，没让功能整体报错
- [ ] 用了这套接口的插件，`astrbot_version` 下限已写 `>=4.30.4`
- [ ] 改动了已发布契约的签名 → 已提升提供方插件主版本并在 CHANGELOG 写明迁移方式
