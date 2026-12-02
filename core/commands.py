import unicodedata

from astrbot.api import logger
from astrbot.core.message.components import At, Plain

from ..domain.constants import _DEFAULT_COMMAND_PREFIX
from .content import _comp_type_name


def _parse_wake_prefixes(raw) -> list[str]:
    """解析 AstrBot 全局唤醒词（text / list 均可），返回去重后按长度倒序的列表。

    长唤醒词排在前面，保证「/mf」这类长唤醒词优先于「/」匹配，指令名不会被拆错。"""
    if not raw:
        return []
    if isinstance(raw, str):
        items = raw.splitlines()
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = [str(raw)]
    out: list[str] = []
    for item in items:
        for piece in str(item).splitlines():
            prefix = piece.strip()
            if prefix and prefix not in out:
                out.append(prefix)
    return sorted(out, key=len, reverse=True)


def _global_wake_prefixes() -> list[str]:
    """读取 AstrBot 全局唤醒词（wake_prefix，通常为 ["/"]）。

    唤醒词只跟随框架配置，插件不提供额外前缀设置；每次判定现读，框架改了立即生效。"""
    try:
        from astrbot.core import astrbot_config
        prefixes = _parse_wake_prefixes(astrbot_config.get("wake_prefix"))
    except Exception as exc:  # 全局配置不可用时退回默认唤醒词，不影响转发
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 读取 AstrBot 唤醒词失败，改用默认唤醒词：{exc}")
        prefixes = []
    return prefixes or [_DEFAULT_COMMAND_PREFIX]


def _leading_plain_text(chain) -> str:
    """取消息链开头连续的文字内容（跳过在前的 @ / 引用回复等非文字组件）。

    识别指令必须在原始消息链上做：AstrBot 唤醒阶段会把唤醒词从 message_str 里摘掉，
    消息「/help」到达插件时 message_str 已变成「help」，只有链上还留着完整文本。"""
    parts: list[str] = []
    for comp in chain or []:
        if isinstance(comp, Plain):
            parts.append(comp.text or "")
            continue
        if parts:
            break
        # 群里「@机器人 /help」、私聊「引用某条消息后 /help」同样是指令
        if isinstance(comp, At) or _comp_type_name(comp) == "Reply":
            continue
        break
    return "".join(parts).strip()


def _match_wake_prefix(text: str, prefixes: list[str]) -> tuple[str, str] | None:
    """判断文本是否以唤醒词开头，返回 (唤醒词, 指令名)；不是指令返回 None。

    原文与 NFKC 归一化文本都比对一次，兼容中文输入法打出的全角「／」「！」；
    只有唤醒词、唤醒词后没有指令名的消息（如单独一个「/」）不算指令。"""
    if not text or not prefixes:
        return None
    candidates = [text]
    normalized = unicodedata.normalize("NFKC", text)
    if normalized != text:
        candidates.append(normalized)
    for cand in candidates:
        cand = cand.lstrip()
        for prefix in sorted(prefixes, key=len, reverse=True):
            for wake in {prefix, unicodedata.normalize("NFKC", prefix)}:
                if not wake or not cand.startswith(wake):
                    continue
                rest = cand[len(wake):].strip()
                if not rest:
                    continue
                return wake, rest.split()[0]
    return None


def _command_info_of_chain(chain, prefixes: list[str]) -> tuple[str, str] | None:
    """识别消息链是否为指令消息，返回 (唤醒词, 指令名)；不是指令返回 None。"""
    return _match_wake_prefix(_leading_plain_text(chain), prefixes)
