import asyncio
import os
import shutil
import ssl
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from astrbot.api import logger
from astrbot.core.message.components import Plain, Image, Record, Video, File

from ..domain.constants import _DEFAULT_MEDIA_EXT, _MIME_EXT_MAP, _VALID_URL_EXT
from ..core.content import _comp_type_name
from ..core.forward import _map_chain_components


def _extract_remote_url(comp) -> str | None:
    """返回组件引用的远程 http(s) URL；本地文件 / base64 / data URI 返回 None。

    注意：File 组件的 `.file` 是 property，在异步上下文访问会触发同步下载并报
    警告，因此对 File 只检查 `.url` 与 `.file_`。
    """
    url = getattr(comp, "url", None)
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    if isinstance(comp, File):
        file_ref = getattr(comp, "file_", None)
    else:
        file_ref = getattr(comp, "file", None)
    if isinstance(file_ref, str) and file_ref.startswith(("http://", "https://")):
        return file_ref
    return None


def _guess_media_ext(comp, url: str, content_type: str) -> str:
    """根据 Content-Type / URL 后缀 / 组件类型确定临时文件后缀。"""
    mime = (content_type or "").split(";")[0].strip().lower()
    ext = _MIME_EXT_MAP.get(mime)
    if ext:
        return ext
    url_ext = Path(urlparse(url).path).suffix.lower()
    if url_ext in _VALID_URL_EXT:
        return url_ext
    for comp_type, default in _DEFAULT_MEDIA_EXT.items():
        if isinstance(comp, comp_type):
            return default
    return ".bin"


async def _download_url_to_local(comp, url: str, use_proxy: bool = False, proxy_url: str | None = None) -> str:
    """把远程媒体下载到本地临时目录，返回本地路径。

    先用正常网络（aiohttp 默认 AF_UNSPEC / happy eyeballs）尝试，失败后改用强制
    IPv4（AF_INET）重试，规避宿主机 IPv6 无默认路由 / DNS no-data 时 aiohttp 报
    `Cannot connect ... ssl:default [None]`（aio-libs/aiohttp#9447）的问题。
    代理三态：use_proxy=False 直连；use_proxy=True 且 proxy_url 空走系统代理（环境变量）；
    use_proxy=True 且 proxy_url 非空走该代理地址。两次都失败则抛异常，由调用方降级为占位文本。
    """
    try:
        import aiohttp
    except ImportError as e:
        raise RuntimeError("aiohttp 不可用，无法本地化媒体") from e

    try:
        import certifi
        ssl_context = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ssl_context = ssl.create_default_context()

    import socket

    # 代理三态：关→直连；开且无地址→系统代理（读环境变量）；开且有地址→指定代理
    if not use_proxy:
        trust_env, proxy = False, None
    elif proxy_url:
        trust_env, proxy = False, proxy_url
    else:
        trust_env, proxy = True, None

    async def _fetch(connector):
        async with aiohttp.ClientSession(trust_env=trust_env, connector=connector) as session:
            async with session.get(url, proxy=proxy, timeout=120) as resp:
                resp.raise_for_status()
                content_type = resp.headers.get("Content-Type", "")
                return await resp.read(), content_type

    # 先正常网络（默认 AF_UNSPEC），失败再强制 IPv4
    try:
        data, content_type = await _fetch(aiohttp.TCPConnector(ssl=ssl_context))
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 正常网络下载媒体失败（{e}），改用强制 IPv4 重试")
        data, content_type = await _fetch(
            aiohttp.TCPConnector(ssl=ssl_context, family=socket.AF_INET)
        )

    suffix = _guess_media_ext(comp, url, content_type)
    tmp_dir = _get_media_cache_dir()

    def _write() -> str:
        # 大文件（视频 / 群文件）写盘放线程里，避免整个事件循环被 IO 卡住
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, path = tempfile.mkstemp(suffix=suffix, dir=str(tmp_dir))
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return path

    return await asyncio.to_thread(_write)


def _rebuild_from_local_path(comp, local_path: str, keep_local: bool = False):
    """按本地文件路径重建组件（fromFileSystem）。

    注意：File/Video 重建时优先使用原始 URL（NapCat 通过 URL 下载），而非本地路径
    （NapCat 读不到本地路径会报 retcode=1200 '路径不存在'）。
    本地文件仅作为下载缓存保留在磁盘上。
    队列场景（keep_local=True）：保留本地路径（fromFileSystem / file=本地路径），
    由发送前的 _prepare_chain_for_media_urls 注册 AstrBot 文件服务 token，
    生成短时稳定 URL（跨容器可下载、发送时实时注册不过期）。"""
    if isinstance(comp, Image):
        return Image.fromFileSystem(local_path)
    if isinstance(comp, Record):
        return Record.fromFileSystem(local_path)
    if isinstance(comp, Video):
        # 清空 cover：源端封面通常是源平台临时路径，跨进程不可达
        if keep_local:
            # 保留本地路径（path 字段），发送前注册文件服务 URL
            return Video.fromFileSystem(local_path)
        # 优先保留原始 URL，让目标端（NapCat）通过 URL 下载
        url = getattr(comp, "url", None) or ""
        if url:
            return Video(file=url, url=url)
        return Video.fromFileSystem(local_path)
    if isinstance(comp, File):
        # File 组件优先使用 URL（NapCat 通过 URL 下载），
        # 无 URL 时降级为本地路径（从 local_path 缓存重建）
        name = getattr(comp, "name", None) or ""
        if keep_local:
            # 保留本地路径（file_ 字段），发送前注册文件服务 URL
            return File(name=name, file=local_path)
        url = getattr(comp, "url", None) or ""
        if url:
            return File(name=name, url=url)
        return File(name=name, file=local_path)
    return comp


async def _rebuild_media_component(comp, use_proxy: bool = False, proxy_url: str | None = None):
    """把媒体组件重新下载到本进程临时目录并以 fromFileSystem 重建。

    解决跨会话转发时，组件内嵌的 file/cover 是源端临时路径、目标端不可达，导致 ENOENT / FileNotFoundError 的问题。
    注意：File 组件没有 convert_to_file_path()/fromFileSystem()，等价方法是 get_file() 与构造函数 File(name=..., file=...)。
    如果本地文件不可用（如群文件未下载到本地），尝试从远程 URL 下载。
    全部失败时退化为 Plain 占位文本，绝不向上抛异常影响整条转发。"""
    comp_type = _comp_type_name(comp)
    # 1) 先尝试获取本地文件路径（Image/Record/Video 用 convert_to_file_path；File 用 get_file）
    try:
        if isinstance(comp, File):
            # File 组件没有 convert_to_file_path()，等价方法是 get_file()（异步下载并返回本地路径）
            local_path = await comp.get_file()
        else:
            local_path = await comp.convert_to_file_path()
        if local_path:
            try:
                return _rebuild_from_local_path(comp, local_path)
            except Exception as e:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 按本地路径重建媒体失败（{comp_type}），尝试远程 URL 下载：{e}")
        else:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 获取文件路径返回空（{comp_type}），尝试远程 URL 下载")
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 获取文件路径失败（{comp_type}），尝试远程 URL 下载：{e}")

    # 2) 本地文件不可用，尝试从远程 URL 下载后重建
    remote_url = _extract_remote_url(comp)
    if remote_url:
        try:
            local_path = await _download_url_to_local(comp, remote_url, use_proxy=use_proxy, proxy_url=proxy_url)
            try:
                return _rebuild_from_local_path(comp, local_path)
            except Exception as e:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 按下载路径重建媒体失败（{comp_type}），将以占位文本代替：{e}")
        except Exception as e:
            logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发时重下载媒体失败（{comp_type}，本地文件与远程下载均失败），将以占位文本代替：{e}")
    else:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发时重下载媒体失败（{comp_type}，无远程 URL 且本地文件不可用），将以占位文本代替")
    return Plain(text=f"[{comp_type}转发失败：源文件不可达]")


async def _prepare_chain_for_forward(chain, use_proxy: bool = False, proxy_url: str | None = None):
    """转发前对消息链做「本地化」预处理，返回新的可安全跨会话发送的链。

    合并转发（Nodes）节点内的媒体一并本地化，避免目标端读不到源端临时文件。"""
    async def _localize(comp):
        if isinstance(comp, (Image, Record, Video, File)):
            return await _rebuild_media_component(comp, use_proxy=use_proxy, proxy_url=proxy_url)
        return comp
    return await _map_chain_components(chain, _localize)


async def _prepare_chain_fallback(chain, use_proxy: bool = False, proxy_url: str | None = None):
    """把远程 URL 媒体下载到本地（内部先正常网络、失败再 IPv4），作为转发失败后的兜底链。

    仅处理引用远程 http(s) URL 的媒体组件（图片/语音/视频/文件），下载失败降级为
    Plain 占位文本；本地文件/base64 与非媒体组件原样保留。与 _prepare_chain_for_forward
    的区别：后者走 AstrBot 核心 download_file，本函数自带「正常网络 → 强制 IPv4」的
    兜底下载器，用于规避宿主机 IPv6 无默认路由 / DNS no-data 时核心 download_file
    连接远程源报 `Cannot connect ... ssl:default [None]`（aio-libs/aiohttp#9447）的问题。
    代理三态：use_proxy=False 直连；use_proxy=True 且 proxy_url 空走系统代理；非空走该地址。
    合并转发（Nodes）节点内的媒体同样处理。
    """
    async def _localize(comp):
        if not isinstance(comp, (Image, Record, Video, File)):
            return comp
        remote_url = _extract_remote_url(comp)
        if remote_url:
            comp_type = _comp_type_name(comp)
            try:
                local_path = await _download_url_to_local(comp, remote_url, use_proxy=use_proxy, proxy_url=proxy_url)
                return _rebuild_from_local_path(comp, local_path)
            except Exception as e:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 转发失败后本地化媒体失败（{comp_type}），将以占位文本代替：{e}")
                return Plain(text=f"[{comp_type}转发失败：源文件不可达]")
        # 无远程 URL，尝试本地文件路径兜底（File 用 get_file，其余用 convert_to_file_path）
        try:
            if isinstance(comp, File):
                local_path = await comp.get_file()
            else:
                local_path = await comp.convert_to_file_path()
            if local_path:
                return _rebuild_from_local_path(comp, local_path)
        except Exception:
            pass
        return comp
    return await _map_chain_components(chain, _localize)


def _media_component_source(comp) -> str:
    """媒体组件的原始来源字符串（base64 / data URI / URL / 本地路径）。

    取不到返回空串。**不能**读 `File.file`——那是 property，访问会触发同步下载，
    对 File 只能读 `file_`。"""
    try:
        if isinstance(comp, File):
            return str(getattr(comp, "file_", "") or "")
        return str(getattr(comp, "file", "") or "")
    except Exception:
        return ""


def _media_is_self_contained(comp) -> bool:
    """媒体是否自带内容（base64 / data URI）——入队后不会失效，不必落盘。"""
    return _media_component_source(comp).startswith(("base64://", "data:"))


async def _prepare_chain_for_queue(chain, use_proxy: bool = False, proxy_url: str | None = None):
    """将消息链中的所有媒体本地化到插件自有临时目录，防止队列延迟后源端文件被清理。

    优先用 AstrBot 核心 convert_to_file_path() 获取本地缓存路径（适配器层已缓存，
    通常瞬间返回）；失败后回退到远程 URL 下载。所有文件复制到 AstrBot data 目录下的
    msg_forward_cc_media 自有目录（持久化，重启不丢），确保队列延迟后仍可访问。
    合并转发（Nodes）节点内的媒体同样本地化，队列延迟后仍可发送。

    自带 base64 / data URI 的媒体与已经在插件缓存里的文件直接跳过：前者本身就是内容，
    后者再拷一份没有意义（重启恢复的条目、重复入队都会走到这里）。"""
    if not chain:
        return chain
    tmp_dir = _get_media_cache_dir()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    cache_root = tmp_dir.resolve()

    def _in_cache(path: str) -> bool:
        try:
            Path(path).resolve().relative_to(cache_root)
            return True
        except (OSError, ValueError):
            return False

    async def _localize(comp):
        if not isinstance(comp, (Image, Record, Video, File)):
            return comp
        comp_type = _comp_type_name(comp)
        if _media_is_self_contained(comp):
            return comp
        existing = _local_media_path_of(comp)
        if existing and _in_cache(existing):
            return comp
        try:
            # 用 AstrBot 核心获取本地路径（适配器层已缓存，通常很快）
            # 注意：File 组件没有 convert_to_file_path()，等价方法是 get_file()
            if isinstance(comp, File):
                local_path = await comp.get_file()
            else:
                local_path = await comp.convert_to_file_path()
            if local_path and os.path.isfile(local_path):
                suffix = Path(local_path).suffix or ""

                def _copy() -> str:
                    fd, dest = tempfile.mkstemp(suffix=suffix, dir=str(tmp_dir))
                    os.close(fd)
                    shutil.copy2(local_path, dest)
                    return dest

                dest = await asyncio.to_thread(_copy)
                # keep_local=True：保留本地路径，发送前由 _prepare_chain_for_media_urls
                # 注册 AstrBot 文件服务 token 生成跨容器可下载的 URL
                return _rebuild_from_local_path(comp, dest, keep_local=True)
        except Exception:
            pass  # convert_to_file_path 失败，尝试远程 URL

        # 回退：远程 URL 下载
        remote_url = _extract_remote_url(comp)
        if remote_url:
            try:
                local_path = await _download_url_to_local(comp, remote_url, use_proxy, proxy_url)
                return _rebuild_from_local_path(comp, local_path, keep_local=True)
            except Exception as e:
                logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列本地化媒体失败（{comp_type}），将以占位文本代替：{e}")
                return Plain(text=f"[{comp_type}转发失败：源文件不可达]")

        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 队列本地化媒体失败（{comp_type}），无法获取文件，将以占位文本代替")
        return Plain(text=f"[{comp_type}转发失败：源文件不可达]")

    return await _map_chain_components(chain, _localize)


_MEDIA_CACHE_DIR: Path | None = None


def _get_media_cache_dir() -> Path:
    """返回队列媒体缓存目录（AstrBot data 目录下，持久化）。"""
    if _MEDIA_CACHE_DIR is not None:
        return _MEDIA_CACHE_DIR
    return Path(tempfile.gettempdir()) / "msg_forward_cc_media"


def _get_file_service_base_url() -> str:
    """读取 AstrBot 全局配置 callback_api_base（外部访问 AstrBot 的地址）。

    供文件服务 URL 拼接：{callback_api_base}/api/file/{token}。
    未配置时返回空串（文件服务不可用）。"""
    try:
        from astrbot.core import astrbot_config
        base = (astrbot_config.get("callback_api_base") or "").strip().rstrip("/")
        return base
    except Exception:
        return ""


def _file_service_available() -> bool:
    """AstrBot 内置文件服务是否可用（需配置 callback_api_base）。"""
    return bool(_get_file_service_base_url())


async def _register_file_with_service(local_path: str, timeout: float = 3600) -> str | None:
    """把本地文件注册到 AstrBot 文件服务，返回可下载的 URL。

    返回 {callback_api_base}/api/file/{token}；token 单次使用、默认 300s 过期，
    因此需在每次发送前重新注册（本实现用较长 timeout + 发送前注册保证有效）。
    未配置 callback_api_base 或注册失败时返回 None。"""
    base = _get_file_service_base_url()
    if not base:
        return None
    try:
        from astrbot.core import file_token_service
        token = await file_token_service.register_file(local_path, timeout=timeout)
        return f"{base}/api/file/{token}"
    except Exception as e:
        logger.warning(f"⚠️ [astrbot_plugin_msg_forward_cc] 注册媒体文件服务失败（{local_path}）：{e}")
        return None


def _local_media_path_of(comp) -> str | None:
    """提取媒体组件本地化的文件路径；无本地文件返回 None（序列化时存的是本地路径）。"""
    try:
        if isinstance(comp, Video):
            # keep_local 场景下 file 是 file:// URI 或本地路径
            cand = getattr(comp, "file", "") or ""
        elif isinstance(comp, File):
            cand = getattr(comp, "file_", "") or ""
        elif isinstance(comp, (Image, Record)):
            cand = getattr(comp, "file", "") or ""
        else:
            return None
    except Exception:
        return None
    if not cand:
        return None
    # file:// URI → 本地路径
    if cand.startswith("file://"):
        from urllib.parse import unquote, urlparse
        try:
            p = urlparse(cand)
            return unquote(p.path)
        except Exception:
            return None
    # base64/data URI / http(s) URL 不算本地路径
    if cand.startswith(("base64://", "data:", "http://", "https://")):
        return None
    p = Path(cand)
    if p.is_absolute() and p.is_file():
        return str(p)
    # 兼容相对路径（在媒体缓存目录内查找）
    try:
        rel = _get_media_cache_dir() / cand
        if rel.is_file():
            return str(rel)
    except Exception:
        pass
    return None


async def _prepare_chain_for_media_urls(chain) -> list:
    """发送前把链中媒体组件注册到 AstrBot 文件服务，生成可下载的 URL。

    队列场景下媒体已本地化到 AstrBot data 目录（持久化），但由于 NapCat 在另一容器
    读不到本地路径、源端短效 URL 又会在队列延迟后过期，这里在「发送前」实时注册
    新 token（每次发送、每个目标都重新注册，避免单次 token 与 300s 过期问题）。
    Image/Record 由 aiocqhttp 转 base64 内嵌，无需文件服务；仅处理 Video/File。
    合并转发（Nodes）节点内的 Video/File 同样注册。
    callback_api_base 未配置时返回原链（回退原始 URL 行为）。"""
    if not chain or not _file_service_available():
        return chain

    async def _register(comp):
        if not isinstance(comp, (Video, File)):
            return comp
        local_path = _local_media_path_of(comp)
        if not local_path:
            return comp
        url = await _register_file_with_service(local_path)
        if not url:
            return comp
        if isinstance(comp, Video):
            return Video(file=url, url=url)
        return File(name=getattr(comp, "name", "") or "", url=url)

    return await _map_chain_components(chain, _register)
