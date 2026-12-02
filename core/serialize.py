from astrbot.core.message.components import At, Plain, Image, Record, Video, File, Face, Json, Node, Nodes

from ..domain.constants import _CARD_PREVIEW_SOURCE
from .forward import _ForwardNodes, _RawXmlCard, _forward_node_time


def _serialize_node(node) -> dict:
    """把单个合并转发节点序列化为可 JSON 存储的 dict（含节点内组件）。"""
    return {
        "uin": str(getattr(node, "uin", "") or ""),
        "name": str(getattr(node, "name", "") or ""),
        "time": int(getattr(node, "time", 0) or 0),
        "content": _serialize_chain(getattr(node, "content", None) or []),
    }


def _deserialize_node(data, *, card_preview_mode: str = _CARD_PREVIEW_SOURCE) -> Node | None:
    """把序列化的合并转发节点还原为 Node；内容为空时返回 None。"""
    if not isinstance(data, dict):
        return None
    content = _deserialize_chain(data.get("content") or [], card_preview_mode=card_preview_mode)
    if not content:
        return None
    return Node(
        content=content,
        uin=str(data.get("uin") or "0"),
        name=str(data.get("name") or ""),
        time=_forward_node_time(data.get("time")),
    )


def _serialize_chain(chain) -> list:
    """把消息链组件序列化为可 JSON 存储的 dict 列表（供队列持久化）。

    覆盖队列转发涉及的组件类型（Plain/Image/Record/Video/File/At/Face/Json/Nodes/Node）；
    合并转发（Nodes）递归序列化节点内容，保证队列延迟后仍能重新上传聊天记录。
    其余组件类型跳过（队列持久化不覆盖）。"""
    out = []
    for comp in chain:
        try:
            if isinstance(comp, Plain):
                out.append({"t": "plain", "text": comp.text})
            elif isinstance(comp, Image):
                out.append({"t": "image", "file": comp.file, "url": comp.url or ""})
            elif isinstance(comp, Record):
                out.append({"t": "record", "file": comp.file, "url": comp.url or ""})
            elif isinstance(comp, Video):
                out.append({"t": "video", "file": comp.file, "url": comp.url or "", "cover": getattr(comp, "cover", None) or ""})
            elif isinstance(comp, File):
                out.append({"t": "file", "name": comp.name or "", "file_": comp.file_ or "", "url": comp.url or ""})
            elif isinstance(comp, At):
                out.append({"t": "at", "qq": str(comp.qq), "name": comp.name or ""})
            elif isinstance(comp, Face):
                out.append({"t": "face", "id": int(comp.id)})
            elif isinstance(comp, Json):
                out.append({"t": "json", "data": comp.data})
            elif isinstance(comp, _RawXmlCard):
                # 原样 XML 卡片是「内容取不回」时的最终降级，队列持久化必须带上它，
                # 否则重启后内层记录会直接消失（比文字占位更糟）
                out.append({"t": "raw_xml", "raw": comp.raw})
            elif isinstance(comp, Nodes):
                out.append({"t": "nodes", "nodes": [_serialize_node(n) for n in comp.nodes]})
            elif isinstance(comp, Node):
                out.append({"t": "node", "node": _serialize_node(comp)})
            else:
                # 无法序列化的组件类型：跳过（队列持久化不覆盖）
                continue
        except Exception:
            continue
    return out


def _deserialize_chain(data: list, *, card_preview_mode: str = _CARD_PREVIEW_SOURCE) -> list:
    """把序列化的 dict 列表还原为消息链组件列表。

    card_preview_mode 透传给合并转发节点：队列恢复时按当前配置决定卡片预览
    是否显示真实标题。"""
    chain = []
    for item in data or []:
        try:
            t = item.get("t")
            if t == "plain":
                chain.append(Plain(text=item.get("text", "")))
            elif t == "image":
                chain.append(Image(file=item.get("file", ""), url=item.get("url", "")))
            elif t == "record":
                chain.append(Record(file=item.get("file", ""), url=item.get("url", "")))
            elif t == "video":
                chain.append(Video(file=item.get("file", ""), url=item.get("url", ""), cover=item.get("cover", "")))
            elif t == "file":
                chain.append(File(name=item.get("name", ""), file=item.get("file_", ""), url=item.get("url", "")))
            elif t == "at":
                chain.append(At(qq=item.get("qq", ""), name=item.get("name", "")))
            elif t == "face":
                chain.append(Face(id=int(item.get("id", 0))))
            elif t == "json":
                chain.append(Json(data=item.get("data") or {}))
            elif t == "raw_xml":
                raw = str(item.get("raw") or "")
                if raw:
                    chain.append(_RawXmlCard(raw))
            elif t == "nodes":
                nodes = [
                    n
                    for n in (
                        _deserialize_node(x, card_preview_mode=card_preview_mode)
                        for x in item.get("nodes") or []
                    )
                    if n
                ]
                if nodes:
                    chain.append(_ForwardNodes(nodes, card_preview_mode=card_preview_mode))
            elif t == "node":
                node = _deserialize_node(item.get("node"), card_preview_mode=card_preview_mode)
                if node:
                    chain.append(_ForwardNodes([node], card_preview_mode=card_preview_mode))
        except Exception:
            continue
    return chain
