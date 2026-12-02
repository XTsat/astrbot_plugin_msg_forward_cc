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


_QQ_TARGET_PLATFORMS = {
    "aiocqhttp", "qq_official", "qq_official_webhook",
    "onebot", "napcat", "llonebot", "lagrange",
}
