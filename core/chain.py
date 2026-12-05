from astrbot.api import logger
from astrbot.core.message.components import At, Plain, Video, File

from ..domain.constants import _QQ_TARGET_PLATFORMS


def _sanitize_chain_for_forward(chain):
    """转发前清洗 @ 提及组件（事件级无损清洗，不决定转发时的 At 策略）。

    处理顺序（逐组件）：
      1. @全体（qq="all"）与纯数字目标 → 保留 At 组件（供后续按策略透传/反查）；
      2. 非数字但非空的目标（如 openid / uid / "qq_official"）→ 同样保留 At 组件
         与 qq 与 name；
      3. 空目标（qq 为空、None 或 "0"）→ 无任何可解析信息，且透传会让目标平台
         （如 OneBot/NapCat）用空 uid 查询群成员，内核调用超时导致整个转发失败
         （retcode=1200 invoke timeout），故丢弃；有昵称则降级为纯文本 @昵称。

    注意：转发时的 @ 策略（默认文本化 / 高级 @ 透传+反查）由 _textify_at_chain 与
    _sanitize_at_chain_for_target / _resolve_at_mentions 在目标级执行，本函数只做清洗。"""
    if not chain:
        return chain
    cleaned = []
    for comp in chain:
        if not isinstance(comp, At):
            cleaned.append(comp)
            continue
        qq = getattr(comp, "qq", None)
        qq_str = str(qq).strip() if qq is not None else ""
        name = (getattr(comp, "name", "") or "").strip()
        # 纯数字是 OneBot 标准 @ 目标；本项目历史配置中 "0" 表示无效值，一并按空目标处理
        if qq_str == "all" or (qq_str.isdigit() and qq_str != "0"):
            cleaned.append(comp)
            continue
        if qq_str and qq_str != "0":
            # 非数字但非空：保留 qq 与 name 原样透传，由目标协议端按 qq 解析
            if name:
                logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 转发时 @ 目标({qq_str!r})非数字，已原样透传（昵称 {name!r} 作为兜底）")
            else:
                logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 转发时 @ 目标({qq_str!r})非数字，已原样透传交由目标协议端解析")
            cleaned.append(comp)
            continue
        # 空目标：无语义，原样透传会触发目标平台空 uid 查询超时，丢弃
        if name:
            cleaned.append(Plain(text=f"@{name}"))
            logger.info(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发时 @ 目标为空，已降级为文本 @{name}")
        else:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发时丢弃无效的 @ 目标: {qq_str!r}")
    return cleaned


def _parse_platform_set(raw) -> set:
    """把配置里的平台列表（list 或按行/逗号分隔的字符串）解析为小写集合。"""
    if not raw:
        return set()
    if isinstance(raw, str):
        items = [x for line in raw.splitlines() for x in line.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = [raw]
    return {str(x).strip().lower() for x in items if str(x).strip()}


_SCHEMA_DEFAULTS_CACHE: dict[str, object] | None = None


def _schema_default(group: str, key: str, fallback=None):
    """取某个配置项的 schema 默认值（用于判断配置是否被用户改过）。

    迁移旧分组时不能只看「新分组里有没有这个键」——AstrBot 在插件初始化前
    就会按 schema 把新分组填成默认值，那个键永远存在。只能对比默认值本身。"""
    global _SCHEMA_DEFAULTS_CACHE
    if _SCHEMA_DEFAULTS_CACHE is None:
        try:
            import json as _json
            from pathlib import Path as _Path

            schema_path = _Path(__file__).resolve().parent.parent / "_conf_schema.json"
            raw = schema_path.read_text("utf-8")
            schema = _json.loads(raw)
            cache: dict[str, object] = {}

            def _walk(items: dict, prefix: str) -> None:
                # 递归收集嵌套 object 子组的默认值，键形如 queue.digest_settings.digest_enabled
                for k, v in items.items():
                    if not isinstance(v, dict):
                        continue
                    if "default" in v:
                        cache[prefix + k] = v["default"]
                    sub = v.get("items")
                    if isinstance(sub, dict):
                        _walk(sub, prefix + k + ".")

            for gname, gnode in schema.items():
                items = (gnode or {}).get("items") if isinstance(gnode, dict) else None
                if isinstance(items, dict):
                    _walk(items, f"{gname}.")
            _SCHEMA_DEFAULTS_CACHE = cache
        except Exception:
            _SCHEMA_DEFAULTS_CACHE = {}
    return _SCHEMA_DEFAULTS_CACHE.get(f"{group}.{key}", fallback)


def _at_passthrough_platforms(extra_platforms=None) -> set:
    """返回允许 At 透传（按 qq 解析）的目标平台集合。

    内置 QQ 系平台默认透传；配置 at_passthrough_extra_platforms 可追加
    （如自建适配器平台名）。追加项只增不减，无法用于关闭内置平台。

    入参是**已解析的追加项**（由调用方按分组结构读取）：配置改为分组存放后，
    若在此直读扁平键会永远取不到值，追加平台就静默失效。"""
    platforms = set(_QQ_TARGET_PLATFORMS)
    platforms |= _parse_platform_set(extra_platforms)
    return platforms


def _sanitize_at_chain_for_target(chain, target: str, passthrough_platforms: set | None = None):
    """高级 @ 模式下的目标级 At 处理：仅在「目标端无法按 qq 解析」时降级为文本 @昵称。

    （仅在 at_nickname_lookup 开启时被调用；默认关闭时 At 一律由 _textify_at_chain 转文本。）
    目标平台属于 QQ 系（见 _QQ_TARGET_PLATFORMS）时，At 原样透传（高级 @ 主路径）：
    qq 数字命中即可精确 @，协议端解析不到时自己按 At.name 降级显示。
    目标平台为跨平台（微信 / Telegram / Discord 等）时，「@ + 源 qq」在该平台
    没有任何可解析含义，透传可能因空/非法目标查询成员而超时或报错，
    故降级为文本 @昵称，保证信息不丢失。

    与旧版（v0.4.7）的区别：旧版对所有目标一律按「非数字即降级」处理，
    本版把非数字目标的判断下沉到目标平台粒度，从而做到「优先 qq 精确匹配」。"""
    if not chain:
        return chain
    platform = ""
    parts = str(target).split(":")
    if len(parts) == 3:
        platform = parts[0].strip().lower()
    allowed = _QQ_TARGET_PLATFORMS if passthrough_platforms is None else passthrough_platforms
    if platform in allowed:
        return chain
    cleaned = []
    for comp in chain:
        if not isinstance(comp, At):
            cleaned.append(comp)
            continue
        qq_str = str(getattr(comp, "qq", "") or "").strip()
        # @全体成员与纯数字目标在各平台均有意义（数字目标交给目标端尽力解析）
        if qq_str == "all" or (qq_str.isdigit() and qq_str != "0"):
            cleaned.append(comp)
            continue
        name = (getattr(comp, "name", "") or "").strip()
        if name:
            cleaned.append(Plain(text=f"@{name}"))
            logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 目标平台 {platform or '未知'} 无法解析 @({qq_str!r})，已降级为文本 @{name}")
        else:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 目标平台 {platform or '未知'} 无法解析且无昵称的 @ 目标已丢弃: {qq_str!r}")
    return cleaned


def _textify_at_chain(chain):
    """把链中所有 At 组件一律转为纯文本 @昵称（默认 At 转发策略）。

    默认不发送真实 At 组件：彻底规避目标协议端按 qq 解析、查询群成员时的
    内核调用超时（retcod=-1200）与跨平台无法解析问题，信息以 @昵称 文本保留。
      - @全体（qq="all"）→ "@全体成员"（name 非 "all" 时优先用 name）；
      - 普通 At → "@昵称"（name 为空时用 qq 兜底；两者皆无则丢弃）。
    开启高级 @（at_nickname_lookup）后不再走本函数，由
    _sanitize_at_chain_for_target + _resolve_at_mentions 处理真实 At。"""
    if not chain:
        return chain
    cleaned = []
    for comp in chain:
        if not isinstance(comp, At):
            cleaned.append(comp)
            continue
        qq = str(getattr(comp, "qq", "") or "").strip()
        name = (getattr(comp, "name", "") or "").strip()
        if qq == "all":
            label = name if name and name != "all" else "全体成员"
            cleaned.append(Plain(text=f"@{label}"))
            logger.info("ℹ️ [astrbot_plugin_msg_forward_cc] @全体成员已按默认策略转为文本 @全体成员")
            continue
        if name:
            cleaned.append(Plain(text=f"@{name}"))
            continue
        if qq and qq != "0":
            cleaned.append(Plain(text=f"@{qq}"))
            continue
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 丢弃无昵称且无有效目标的 @ 组件（qq={qq!r}）")
    return cleaned


def _sanitize_file_chain_for_forward(chain):
    """清洗 File/Video 组件的本地路径引用，只保留 URL。

    OneBot/NapCat 的 File/Video 组件 `file_`/`file` 常是源端容器内本地路径
    （如 `/app/llbot/data/temp/...`），透传给目标端后 NapCat 读不到该路径，
    报 retcode=1200 'rich media transfer failed'；仅保留 `url` 字段让 NapCat 走 URL 下载。
    无 URL 的本地文件（如 base64/纯路径）原样保留。"""
    if not chain:
        return chain
    cleaned = []
    for comp in chain:
        if isinstance(comp, File):
            url = getattr(comp, "url", None) or ""
            if url and url.startswith(("http://", "https://")):
                name = getattr(comp, "name", None) or ""
                cleaned.append(File(name=name, url=url))
                continue
            if not url:
                name = getattr(comp, "name", None) or ""
                file_ = getattr(comp, "file_", None) or ""
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 群文件 {name!r} 无远程 URL（file_={file_!r}），尝试 API 获取")
        elif isinstance(comp, Video):
            url = getattr(comp, "url", None) or ""
            if url and url.startswith(("http://", "https://")):
                # 保留 URL，清空本地路径（file 字段设为 url）
                cleaned.append(Video(file=url, url=url))
                continue
            if not url:
                logger.info(f"ℹ️ [astrbot_plugin_msg_forward_cc] 视频无远程 URL（file={getattr(comp, 'file', '')!r}），NapCat 将尝试读取本地路径")
        cleaned.append(comp)
    return cleaned
