import re

from astrbot.core.message.components import Image, Record, Video, File


_MIME_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "audio/amr": ".amr",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/silk": ".silk",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/mpeg": ".mpg",
    "video/quicktime": ".mov",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
}


_DEFAULT_MEDIA_EXT = {
    Image: ".jpg",
    Record: ".amr",
    Video: ".mp4",
    File: ".bin",
}


_VALID_URL_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
    ".amr", ".mp3", ".wav", ".silk", ".ogg", ".flac", ".m4a",
    ".mp4", ".mov", ".mpg", ".mpeg", ".pdf", ".zip", ".bin",
}


CONTENT_TYPES = {
    "plain": "文字",
    "command": "指令",
    "image": "图片",
    "face": "表情",
    "record": "语音",
    "video": "视频",
    "file": "文件",
    "at": "@提及",
    "forward": "聊天记录",
    "other": "其他",
}


_DEFAULT_ALLOWED_TYPES = set(CONTENT_TYPES) - {"command"}


_CONTENT_TYPE_ALIASES = {
    "plain": "plain", "text": "plain", "文字": "plain",
    "command": "command", "cmd": "command", "指令": "command",
    "image": "image", "img": "image", "图片": "image",
    "face": "face", "sticker": "face", "emoji": "face", "表情": "face",
    "record": "record", "voice": "record", "语音": "record",
    "video": "video", "视频": "video",
    "file": "file", "文件": "file",
    "at": "at", "mention": "at", "@提及": "at", "艾特": "at",
    "forward": "forward", "chatrecord": "forward", "record_forward": "forward",
    "聊天记录": "forward", "合并转发": "forward", "转发记录": "forward",
    "other": "other", "其他": "other",
}


_SENDER_FILTER_MODES = ("off", "blacklist", "whitelist")


_SENDER_FILTER_MODE_TEXT = {"off": "不过滤", "blacklist": "黑名单", "whitelist": "白名单"}


_SENDER_FILTER_MODE_ALIASES = {
    "off": "off", "none": "off", "关闭": "off", "不过滤": "off",
    "blacklist": "blacklist", "black": "blacklist", "黑名单": "blacklist", "黑": "blacklist",
    "whitelist": "whitelist", "white": "whitelist", "白名单": "whitelist", "白": "whitelist",
    "inherit": "inherit", "继承": "inherit", "继承全局": "inherit",
}


_DEFAULT_COMMAND_PREFIX = "/"


_FORWARD_PLACEHOLDER = "[聊天记录]"


_NODES_TARGET_PLATFORMS = {"aiocqhttp", "satori"}


_FORWARD_SEND_MODES = {"auto", "native", "rebuild"}


_NATIVE_FORWARD_PLATFORMS = {"aiocqhttp"}


_FORWARD_LAYER_LIMIT = 3


_FORWARD_TOTAL_DEPTH = 3


_FORWARD_TOTAL_DEPTH_MIN = 1


_FORWARD_TOTAL_DEPTH_LIMIT = 10


_FORWARD_MAX_DEPTH = _FORWARD_TOTAL_DEPTH - 1


_FORWARD_PREVIEW_MAX_LINES = 4


_FORWARD_PREVIEW_MAX_CHARS = 40


_FORWARD_NUMERIC_UIN_RE = re.compile(r"[1-9]\d{4,11}")


_FORWARD_CARD_RESID_RE = re.compile(r'm_resid="([^"]*)"')


_FORWARD_CARD_FILE_RE = re.compile(r'm_fileName="([^"]*)"')


_FORWARD_CARD_COUNT_RE = re.compile(r'tSum="(\d+)"')


_FORWARD_CARD_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)


_FORWARD_CARD_TAG_RE = re.compile(r"<[^>]+>")


_FORWARD_CARD_PREVIEW_MAX_LINES = 4


_FORWARD_CARD_PREVIEW_MAX_CHARS = 80


_CARD_PROMPT_BRACKETS = (("[", "]"), ("【", "】"))


_CARD_PREVIEW_TITLE = "title"


_CARD_PREVIEW_SOURCE = "source"


_CARD_PREVIEW_OFF = "off"


_FORWARD_CARD_MARKERS = ("viewMultiMsg", "聊天记录")


_SEND_TIMEOUT_RETRY_DELAY = 3.0


_SEND_TIMEOUT_MAX_RETRIES = 2


# 发送队列「立即排空」二次发送确认的有效窗口（秒）：第一次只提示，
# 该窗口内再次发送同一命令（或再次调用工具）才真正排空，避免与「发汇总池」混淆后一次刷爆
_QUEUE_FLUSH_CONFIRM_WINDOW = 60.0


_QQ_TARGET_PLATFORMS = {
    "aiocqhttp", "qq_official", "qq_official_webhook",
    "onebot", "napcat", "llonebot", "lagrange",
}


# ----- 定时队列池（定时汇总）：攒一批消息，按周期合并成一条聊天记录发出 -----

# 汇总周期下限 / 上限（分钟）：1 分钟起，最长 24 小时
_DIGEST_MIN_MINUTES = 1

_DIGEST_MAX_MINUTES = 1440

# 「少于多少条就不合并、逐条单独发」的默认门槛（条）：1 = 永远合并
_DIGEST_MERGE_MIN_COUNT_DEFAULT = 2

# 单个汇总池的硬上限（条）：超过后丢弃新消息，避免无人值守时无限膨胀
_DIGEST_MAX_POOL_ITEMS = 500

# 一条合并转发的节点数上限（超出拆成多条记录依次发，协议端对单条记录的条数有限制）
_DIGEST_MAX_NODES = 100

# 汇总池落盘的最小间隔（秒）：每条消息都写一遍整池是 O(n²)，高峰期只会自己拖慢事件循环；
# 攒一小段再写，崩溃最多丢这几秒的入池记录（发送状态本身仍在内存里）
_DIGEST_SAVE_MIN_INTERVAL = 2.0

# 汇总池发送失败后的短间隔重试：最多重试几轮、每轮间隔多少秒。
# 不短重试的话，每日定点池一次失败就要等到第二天同一时刻才补发。
_DIGEST_RETRY_MAX = 3

_DIGEST_RETRY_DELAY = 300.0


# ----- WebUI 转发面板：转发记录追踪 -----

# 内存里的最近转发记录条数上限（环形缓冲，超出丢弃最旧的记录）
_TRACK_MAX_RECORDS = 500

# 单条记录摘要（消息内容预览）的最大字符数
_TRACK_SUMMARY_LIMIT = 80

# 转发记录接口一次最多返回的条数（与内存/落盘保留条数一致）
_PANEL_RECORDS_MAX = 500

# 转发记录落盘的最小间隔（秒）：连续转发时不必每条都写一遍整个记录文件；
# 超时用 call_later 兜底补写，插件终止时强制落盘
_TRACK_SAVE_MIN_INTERVAL = 2.0

# 面板媒体预览允许内联（base64 data URL）返回的最大文件体积（字节）
_PANEL_MEDIA_INLINE_MAX_BYTES = 6 * 1024 * 1024

# 视频单独放宽（常见的短视频 10~15 MB；点击播放时才请求，不会每 4 秒轮询拉一遍）
_PANEL_VIDEO_INLINE_MAX_BYTES = 32 * 1024 * 1024

# 队列 / 汇总池待发条目的预览上限（每条消息都要提取摘要，别一次拼太多）
_PANEL_PENDING_PREVIEW = 200

# 转发面板解析 UMO 群名称（AstrBot 会话别名）的缓存时长（秒）：别名表变化不快，
# 4 秒轮询每次都查库没有必要
_PANEL_UMO_ALIAS_TTL = 30.0
