from astrbot.core.message.components import At, Plain, Image, Record, Video, File, Face

from ..domain.constants import _CONTENT_TYPE_ALIASES, _DEFAULT_ALLOWED_TYPES


def _comp_type_name(comp) -> str:
    """返回组件的可读类型名，用于日志与占位文本。"""
    return getattr(getattr(comp, "type", None), "value", None) or type(comp).__name__


def _comp_content_type(comp) -> str:
    """返回单个消息组件对应的内容类型键（CONTENT_TYPES 之一）。

    用于内容类型筛选：判断该组件是否属于规则选中的转发类型。
    AtAll 继承自 At，一并归入 at。其余未显式分类的组件归入 other。
    注意：「表情」仅指 QQ 内置表情（Face 组件）；收藏的表情/表情包以图片形式
    到达，归入「图片」类型（不同协议端上报形态不一致，无法稳定区分，不重分类）。
    「指令」是消息级类型（以唤醒词开头的整条消息），由 `_filter_chain_by_types`
    统一改写判定，不在此按组件分类。"""
    if isinstance(comp, Plain):
        return "plain"
    if isinstance(comp, Image):
        return "image"
    if isinstance(comp, Face):
        return "face"
    if isinstance(comp, Record):
        return "record"
    if isinstance(comp, Video):
        return "video"
    if isinstance(comp, File):
        return "file"
    if isinstance(comp, At):
        return "at"
    return "other"


def _content_types_for(rule: dict, config) -> set:
    """解析某条规则生效的内容类型集合。

    规则级 content_types 非空时用它；为空/缺失时继承全局 default_content_types。
    两者都为空时退回「全部类型但排除指令」（与旧版行为一致，指令仍默认不转发）。
    返回 set（去重、忽略非法键）。"""
    allowed = rule.get("content_types")
    if not allowed:
        allowed = config.get("default_content_types")
    if not allowed:
        return set(_DEFAULT_ALLOWED_TYPES)
    if isinstance(allowed, str):
        allowed = [x.strip() for x in allowed.split(",") if x.strip()]
    result = set()
    for item in allowed:
        key = _CONTENT_TYPE_ALIASES.get(str(item).strip().lower())
        if key:
            result.add(key)
    return result or set(_DEFAULT_ALLOWED_TYPES)


def _filter_chain_by_types(chain, allowed: set, is_command: bool = False) -> list:
    """按内容类型集合过滤消息链，仅保留类型命中的组件。

    `is_command` 为 True 时整条消息按「指令」类型判定：勾选了「指令」才整体保留，
    否则整条过滤为空（默认不勾选→指令消息不转发）。
    返回新链；若全部组件都被过滤则返回空列表（调用方据此跳过转发）。"""
    if not chain:
        return chain
    if is_command:
        return list(chain) if "command" in allowed else []
    return [comp for comp in chain if _comp_content_type(comp) in allowed]


def _should_attach_header(rule: dict, allowed: set) -> bool:
    """判断是否前置文字形式的来源信息头。

    规则 hide_header 为 true 时不前置；否则仅当「文字」在选中类型中才前置——
    只转发图片/视频等纯媒体时，消息里不含任何文字，来源头也不附带。"""
    if rule.get("hide_header", False):
        return False
    return "plain" in allowed
