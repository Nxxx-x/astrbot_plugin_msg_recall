"""消息撤回 · 面向 QQ 官方机器人适配器（qq_official / qq_official_webhook）。

支持五类命中：违禁词、链接、5 位及以上连续数字、二维码图片、Emoji，五类默认全部
开启，命中后调用官方 DELETE 接口撤回。

配置全部在 _conf_schema.json，到 AstrBot 管理面板 → 插件 → 本插件 → 配置里改，
保存即生效（插件读的就是同一份 config 对象）。插件不注册任何聊天指令，群里发
「菜单」或 /撤回xx 之类都不会被响应，只在后台按规则默默干活。

官机撤回的三个前提，写死在 README 里，代码这边只做兜底：
1. 只能撤回 2 分钟内发送的消息，超时返回 40064004；
2. 机器人必须是群管理员才能撤回群成员的消息，否则 40062003；
3. 群主需在群设置里放开「接收全量消息」，否则机器人只看得到 @ 它的消息。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

try:  # 官机适配器依赖 botpy，理论上必装；缺失时插件仍可加载
    from botpy.http import Route
except Exception:  # pragma: no cover
    Route = None  # type: ignore[assignment]

QQ_OFFICIAL_TYPES = (
    filter.PlatformAdapterType.QQOFFICIAL
    | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK
)

PLUGIN_VERSION = "1.15.0"


MAX_KEYWORDS = 200
MAX_KEYWORD_LEN = 50
MAX_REPLY_LEN = 200

# 5 位及以上连续数字。中间被空格、标点断开的（如 "123 45"）不算，
# 因为 \d{5,} 要求这几位数字彼此紧邻。
NUMBER_RE = re.compile(r"\d{5,}")

# 链接：带协议头的、www 开头的、常见域名后缀的，以及裸 IP。
# 域名部分用负向断言避开 "3.14"、"main.py" 这类不含常见后缀的内容。
LINK_RE = re.compile(
    r"(?:https?://|www\.)\S+"
    r"|(?<![\w.])(?:[\w-]+\.)+"
    r"(?:com|cn|net|org|top|xyz|vip|cc|io|me|tv|info|shop|site|club|link|app|"
    r"dev|fun|online|store|tech|pro|live|biz|mobi|ws|tk|ml|ga|gq|co|so|pw|"
    r"lu|in|us|uk|de|jp|kr|ru)(?![\w])"
    r"|(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![\w.])",
    re.IGNORECASE,
)

# 五类规则，也是配置里的分组顺序。
# 注意这只是展示顺序，文本匹配的先后在 _match_text 里另有一套。
TYPE_KEYS = ("keyword", "link", "number", "qrcode", "emoji")
DEFAULT_REPLIES = {
    "keyword": "消息含有违禁词，已撤回",
    "number": "请勿发送号码，已撤回",
    "link": "请勿发送链接，已撤回",
    "qrcode": "请勿发送二维码，已撤回",
    "emoji": "请勿发送emoji，已撤回",
}
# 五类规则默认全部开启，装完即生效；不想要哪一类就去配置里单独关掉
DEFAULT_ENABLED = {
    "keyword": True,
    "number": True,
    "link": True,
    "qrcode": True,
    "emoji": True,
}
# 刷屏检测：同一成员 1 秒内发言达到 threshold 条就禁言 duration 秒。
# threshold=0 视为关闭（滑块拖到最左边），与开关关掉等价。
FLOOD_DEFAULT_THRESHOLD = 3
FLOOD_MAX_THRESHOLD = 10
FLOOD_DEFAULT_DURATION = 60
FLOOD_MAX_DURATION = 30 * 24 * 3600  # 官方上限 30 天
FLOOD_DEFAULT_REPLY = "刷屏太快，已禁言 {duration}"
FLOOD_WINDOW = 1.0  # 秒：统计窗口
FLOOD_WINDOW_MAX_KEYS = 1024  # 窗口字典超过这个数就清理一遍空条目
FLOOD_FAIL_COOLDOWN = 10.0  # 禁言失败后这段时间内不再试，免得刷接口

# QQ 官机的原生表情（含超级表情、收藏的表情包）不以 Unicode 字符下发，
# 适配器会把 <faceType=4,...> 转成 [表情:描述] 或 [表情]。这类属于 QQ 自带
# 表情，不纳入 emoji 撤回；匹配前统一剥掉，免得标签里的描述文字干扰违禁词。
FACE_TAG_RE = re.compile(r"\[表情(?::[^\]]*)?\]")

# 官机的 @ 同样以标签形式留在文本里（适配器只会提前剥掉 @ 机器人自己的标记）：
#   <qqbot-at-user id="openid" />   <@!openid>   <@openid>
# openid 常带一长串数字，不剥掉会被号码规则误判成号码；里面的字母也会误命中违禁词。
AT_TAG_RE = re.compile(r"<qqbot-at-user\b[^>]*>|<@!?[^>]*>", re.IGNORECASE)


def _strip_markup(text: str) -> str:
    """剥掉官机的 @ 与表情标签，只留用户真正打的文字。"""
    return AT_TAG_RE.sub("", FACE_TAG_RE.sub("", text))


# 标准库 re 没有 Unicode 属性，只能按区段兜底；装了 regex 就用
# Extended_Pictographic / Regional_Indicator 精确判断，标签描述里的汉字不会被误判。
try:  # pragma: no cover - 取决于环境
    import regex as _regex

    _PICTO_RE: Any = _regex.compile(
        r"\p{Extended_Pictographic}|\p{Regional_Indicator}|\u20E3"
    )
except Exception:  # pragma: no cover
    _PICTO_RE = None

FALLBACK_EMOJI_RE = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\U0001f1e6-\U0001f1ff"
    "\u2600-\u27bf"
    "\u2b00-\u2bff"
    "\u2194-\u2199\u21a9-\u21aa"
    "\u2300-\u23ff"
    "\u25aa-\u25ab\u25b6\u25c0\u25fb-\u25fe"
    "\u00a9\u00ae\u203c\u2049\u2122\u2139\u24c2"
    "\u3030\u303d\u3297\u3299\u20e3"
    "]"
)

# 1️⃣ #️⃣ 这类键帽表情在降级模式下要整段匹配，否则会漏掉或把数字当正文
KEYCAP_RE = re.compile(r"[0-9#*]\ufe0f?\u20e3")

# 单条消息最多解析几张图，避免一条九宫格把事件循环拖住
MAX_IMAGES_PER_MESSAGE = 4
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# 单张图的下载与解码上限，防止一张超大图长期占着线程
IMAGE_DOWNLOAD_TIMEOUT = 8
QR_DECODE_TIMEOUT = 10
# 同一张图（同一 URL / 文件名）只解码一次，群里反复转发的表情包不再重复算
QR_CACHE_SIZE = 256
QR_CONCURRENCY = 2

# 官机撤回的两类"预期内"失败：消息已超 2 分钟（40064004）、机器人没有群管理
# 权限（40062003）。这类不刷 warning，否则群里一条漏撤就报一次，日志会被冲爆。
RECALL_EXPIRED = "40064004"
RECALL_FORBIDDEN = "40062003"
# 禁言走的是另一个接口，但权限错误码相同：机器人不是管理员
MUTE_FORBIDDEN = RECALL_FORBIDDEN


def _has_emoji(text: str) -> bool:
    """判断文本里有没有 Unicode emoji（😀 ❤️ 👍 这类），有一个就算命中。

    规则只关心"有没有"，找到第一个就返回，不做全量计数——群里大部分消息
    不含表情，短路判断比逐簇统计省一大截。
    QQ 原生表情 / 超级表情（适配器转成的 [表情:捂脸]、[表情]）不算 emoji，
    这些标签和 @ 标签在判断前统一剥掉，避免标签里的描述文字干扰。
    """
    rest = _strip_markup(text)

    if _PICTO_RE is not None:
        return _PICTO_RE.search(rest) is not None

    return bool(FALLBACK_EMOJI_RE.search(rest) or KEYCAP_RE.search(rest))


def _parse_keywords(raw: Any) -> list[str]:
    """把配置里的多行文本解析成词表：去空行、去重、限长限量。"""
    if isinstance(raw, (list, tuple)):
        lines = [str(item) for item in raw]
    else:
        lines = str(raw or "").splitlines()

    words: list[str] = []
    for line in lines:
        word = line.strip()[:MAX_KEYWORD_LEN]
        if word and word not in words:
            words.append(word)
        if len(words) >= MAX_KEYWORDS:
            break
    return words


class MessageRecall(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        # AstrBotConfig 继承自 dict；缺失时退化为空字典，靠代码里的默认值兜底
        self.config = config if isinstance(config, dict) else {}
        self._qr_detector = None
        self._qr_missing_warned = False
        # 解码是 CPU 密集操作，用信号量限制并发；同时避免把事件循环线程池占满
        self._qr_sem = asyncio.Semaphore(QR_CONCURRENCY)
        self._qr_cache: OrderedDict[str, str] = OrderedDict()
        # 词表解析结果缓存：配置对象每被保存一次，原始文本才变，届时自动重算
        self._kw_raw: Any = None
        self._kw_pairs: list[tuple[str, str]] = []
        # 刷屏检测的滑动窗口：(群, 成员) -> 最近 1 秒内每条消息的时间戳
        self._flood_windows: dict[tuple[str, str], deque[float]] = {}
        # 已禁言到什么时候（含失败后的短冷却）：冷却期内不再重复调用禁言接口
        self._mute_until: dict[tuple[str, str], float] = {}
        # 老版本有独立的「提示艾特人」开关，现在并入「撤回提示」：提示开着就艾特。
        # 这里只清内存里的残留键，不主动写盘，等下次保存时自然从文件里消失。
        if "notify_at" in self.config:
            self.config.pop("notify_at", None)
            logger.info("[kw_recall] 旧配置 notify_at 已并入「撤回提示」")
        logger.info(
            f"[kw_recall] v{PLUGIN_VERSION} 已加载，配置全在插件设置页，无群内指令"
        )

    # ------------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------------

    def _group(self, key: str) -> dict[str, Any]:
        raw = self.config.get(key)
        return raw if isinstance(raw, dict) else {}

    def _notify(self) -> bool:
        return bool(self.config.get("notify", True))

    def _on(self, key: str) -> bool:
        raw = self._group(key).get("enabled", DEFAULT_ENABLED.get(key, True))
        return bool(raw)

    def _reply(self, key: str) -> str:
        raw = self._group(key).get("reply", DEFAULT_REPLIES[key])
        if raw is None:
            raw = DEFAULT_REPLIES[key]
        return str(raw).strip()[:MAX_REPLY_LEN]

    def _flood_threshold(self) -> int:
        """每秒消息条数阈值，0~10；超出范围按边界裁剪，脏数据回退默认值。"""
        raw = self._group("flood").get("threshold", FLOOD_DEFAULT_THRESHOLD)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return FLOOD_DEFAULT_THRESHOLD
        return max(0, min(FLOOD_MAX_THRESHOLD, value))

    def _flood_duration(self) -> int:
        """禁言时长（秒），1~30 天；脏数据回退 60 秒。"""
        raw = self._group("flood").get("duration", FLOOD_DEFAULT_DURATION)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return FLOOD_DEFAULT_DURATION
        return max(1, min(FLOOD_MAX_DURATION, value))

    def _flood_reply(self) -> str:
        raw = self._group("flood").get("reply", FLOOD_DEFAULT_REPLY)
        if raw is None:
            raw = FLOOD_DEFAULT_REPLY
        return str(raw).strip()[:MAX_REPLY_LEN]

    def _flood_on(self) -> bool:
        """刷屏检测是否生效：开关开着且阈值大于 0（滑块拖到 0 等于关）。"""
        enabled = bool(self._group("flood").get("enabled", True))
        return enabled and self._flood_threshold() > 0

    @staticmethod
    def _human_duration(seconds: int) -> str:
        """把秒数写成「30 秒 / 1 分钟 / 1 分 30 秒」，用在提示文案里。"""
        if seconds < 60:
            return f"{seconds} 秒"
        minutes, rest = divmod(seconds, 60)
        if not rest:
            return f"{minutes} 分钟"
        return f"{minutes} 分 {rest} 秒"

    def _keyword_pairs(self) -> list[tuple[str, str]]:
        """返回 (原词, 小写词)；配置没改时直接复用缓存，避免每条消息重解析+重 lower。"""
        raw = self._group("keyword").get("list", "")
        if raw == self._kw_raw:
            return self._kw_pairs
        self._kw_raw = raw
        self._kw_pairs = [(word, word.lower()) for word in _parse_keywords(raw)]
        return self._kw_pairs

    def _active_types(self) -> list[str]:
        return [key for key in TYPE_KEYS if self._on(key)]

    # ------------------------------------------------------------------
    # 匹配
    # ------------------------------------------------------------------

    def _match_text(self, text: str) -> tuple[str, str] | None:
        """按 违禁词 → 链接 → 号码 → emoji 的顺序匹配，返回 (类型, 命中说明)。"""
        # QQ 原生表情是 [表情:描述] 标签、@ 是 <qqbot-at-user id="…"/> 标签，
        # 两者都不是用户打的字：标签里的描述文字和 openid 不能当正文参与匹配，
        # 否则「[表情:笑哭]」会被「笑」误命中、@ 别人的 openid 会被当成号码。
        text = _strip_markup(text)

        if self._on("keyword"):
            lowered = text.lower()
            for word, lowered_word in self._keyword_pairs():
                if lowered_word in lowered:
                    return "keyword", f"违禁词「{word}」"

        if self._on("link"):
            found = LINK_RE.search(text)
            if found:
                return "link", f"链接 {found.group(0)[:40]}"

        if self._on("number"):
            found = NUMBER_RE.search(text)
            if found:
                return "number", f"号码 {found.group(0)}"

        if self._on("emoji") and _has_emoji(text):
            return "emoji", "含 emoji"

        return None

    async def _match_qrcode(self, event: AstrMessageEvent) -> tuple[str, str] | None:
        """下载消息里的图片并解码，识别到二维码就命中。"""
        getter = getattr(event, "get_messages", None)
        if not callable(getter):
            return None
        try:
            components = getter() or []
        except Exception:
            return None

        images = [c for c in components if isinstance(c, Comp.Image)]
        for image in images[:MAX_IMAGES_PER_MESSAGE]:
            key = self._image_key(image)
            if key and key in self._qr_cache:
                content = self._qr_cache[key]
                if content:
                    return "qrcode", f"二维码（{content[:30]}）"
                continue

            path = await self._image_path(image)
            if not path:
                continue
            content = await self._decode_qr(path)
            if key:
                self._remember_qr(key, content)
            if content:
                return "qrcode", f"二维码（{content[:30]}）"
        return None

    @staticmethod
    def _image_key(image: Any) -> str:
        """给图片取一个稳定标识，用来命中解码缓存。

        官机图片的 url 带时效签名，同一张图重新转发时 url 会变，所以优先用
        框架落盘路径与文件名（AstrBot 按内容命名），url 只作兜底。
        """
        for attr in ("path", "file", "url"):
            value = getattr(image, attr, "")
            if isinstance(value, str) and value:
                return f"{len(value)}:{value[:180]}"
        return ""

    def _remember_qr(self, key: str, content: str) -> None:
        """记下"这张图有没有二维码"，超出容量按最久未用淘汰。"""
        self._qr_cache[key] = content
        self._qr_cache.move_to_end(key)
        while len(self._qr_cache) > QR_CACHE_SIZE:
            self._qr_cache.popitem(last=False)

    async def _image_path(self, image: Any) -> str:
        convert = getattr(image, "convert_to_file_path", None)
        if not callable(convert):
            return ""
        try:
            path = await asyncio.wait_for(convert(), timeout=IMAGE_DOWNLOAD_TIMEOUT)
        except Exception as exc:
            logger.debug(f"[kw_recall] 图片下载失败：{exc}")
            return ""

        try:
            if not path or not os.path.isfile(path):
                return ""
            if os.path.getsize(path) > MAX_IMAGE_BYTES:
                logger.debug("[kw_recall] 图片过大，跳过二维码识别")
                return ""
        except OSError:
            return ""
        return str(path)

    def _get_qr_detector(self):
        if self._qr_detector is not None:
            return self._qr_detector
        try:
            import cv2  # type: ignore
        except Exception:
            if not self._qr_missing_warned:
                self._qr_missing_warned = True
                logger.warning(
                    "[kw_recall] 未安装 opencv-python-headless，二维码撤回不可用；"
                    "请 pip install opencv-python-headless 后重启"
                )
            return None
        self._qr_detector = cv2.QRCodeDetector()
        return self._qr_detector

    @staticmethod
    def _qr_candidates(image, cv2):
        """原图、灰度、缩放各试一遍，兼顾大图和过小的二维码。"""
        yield image
        try:
            yield cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        except Exception:
            pass

        height, width = image.shape[:2]
        long_side = max(height, width)
        if long_side > 1280:
            scale = 1280 / long_side
            small = cv2.resize(
                image,
                (max(1, int(width * scale)), max(1, int(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
            yield small
            yield cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        elif long_side < 600:
            big = cv2.resize(
                image,
                (width * 2, height * 2),
                interpolation=cv2.INTER_CUBIC,
            )
            yield big

    async def _decode_qr(self, path: str) -> str:
        detector = self._get_qr_detector()
        if detector is None:
            return ""
        # 解码是 CPU 密集操作，放线程池并限并发；超时直接放弃，别拖住消息处理
        async with self._qr_sem:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self._decode_qr_sync, detector, path),
                    timeout=QR_DECODE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.debug("[kw_recall] 二维码解码超时，跳过")
                return ""
            except Exception as exc:
                logger.debug(f"[kw_recall] 二维码解码异常：{exc}")
                return ""

    @staticmethod
    def _decode_qr_sync(detector, path: str) -> str:
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
        except Exception:
            return ""
        try:
            buffer = np.fromfile(path, dtype=np.uint8)
            if buffer.size == 0:
                return ""
            image = cv2.imdecode(buffer, cv2.IMREAD_COLOR)
        except Exception as exc:
            logger.debug(f"[kw_recall] 图片读取失败：{exc}")
            return ""
        if image is None:
            return ""

        # 只判定"有没有码 + 码里是什么"，取第一个即可，不需要 multi 解码
        for candidate in MessageRecall._qr_candidates(image, cv2):
            try:
                text, _points, _ = detector.detectAndDecode(candidate)
            except Exception:
                continue
            if text:
                return text
        return ""

    # ------------------------------------------------------------------
    # 官机相关
    # ------------------------------------------------------------------

    @staticmethod
    def _is_group_admin(event: AstrMessageEvent) -> bool:
        """群主 / 管理员发的消息不撤，避免得罪人和无权限报错。"""
        raw = getattr(event.message_obj, "raw_message", None)
        author = getattr(raw, "author", None)
        role = getattr(author, "member_role", "") or ""
        return role.lower() in ("owner", "admin", "administrator")

    async def _recall_group_message(
        self, event: AstrMessageEvent, message_id: str
    ) -> None:
        """调用官机撤回接口。AstrBot 没有封装群消息撤回，只能自己发 DELETE。"""
        if Route is None:
            raise RuntimeError("未找到 botpy，当前环境无法撤回")
        bot = getattr(event, "bot", None)
        if bot is None:
            raise RuntimeError("当前适配器不支持撤回")

        # botpy 各版本挂载位置略有差异：新版在 api._http，旧版在 api.http
        api = getattr(bot, "api", None)
        http = getattr(api, "_http", None) or getattr(api, "http", None)
        if http is None:
            raise RuntimeError("当前 botpy 版本不支持该撤回接口")

        route = Route(
            "DELETE",
            "/v2/groups/{group_openid}/messages/{message_id}",
            group_openid=str(event.get_group_id()),
            message_id=str(message_id),
        )
        await http.request(route)

    @staticmethod
    def _bot_http(event: AstrMessageEvent) -> Any:
        """取 botpy 的 http 客户端；新版挂在 api._http，旧版在 api.http。"""
        api = getattr(getattr(event, "bot", None), "api", None)
        return getattr(api, "_http", None) or getattr(api, "http", None)

    async def _group_request(
        self,
        event: AstrMessageEvent,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        **params: str,
    ) -> Any:
        """调群管理接口。GET 直接请求，POST 带 JSON 体。"""
        if Route is None:
            raise RuntimeError("未找到 botpy，当前环境无法调用群管理接口")
        http = self._bot_http(event)
        if http is None:
            raise RuntimeError("当前 botpy 版本不支持该群管理接口")
        route = Route(method, path, **params)
        if payload is None:
            return await http.request(route)
        try:
            return await http.request(route, json=payload)
        except TypeError:
            # 个别老版本 request 没有 json 关键字，退回自己序列化
            return await http.request(route, data=json.dumps(payload))

    async def _mute_member(
        self, event: AstrMessageEvent, member_openid: str, seconds: int
    ) -> None:
        """禁言一个成员：op=add，到期时间用 RFC3339（官方要求）。"""
        expire_at = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
            timespec="seconds"
        )
        await self._group_request(
            event,
            "POST",
            "/v2/groups/{group_openid}/restrict_chat_setting",
            {
                "members": [
                    {
                        "op": "add",
                        "member_openid": member_openid,
                        "mute_expire_at": expire_at,
                    }
                ]
            },
            group_openid=str(event.get_group_id()),
        )

    # ------------------------------------------------------------------
    # 刷屏检测（1 秒窗口 + 禁言）
    # ------------------------------------------------------------------

    def _prune_flood(self, now: float) -> None:
        """字典太大时清掉过期条目，长期运行不会越攒越多。"""
        if len(self._mute_until) > FLOOD_WINDOW_MAX_KEYS:
            for key, until in list(self._mute_until.items()):
                if until <= now:
                    self._mute_until.pop(key, None)
        if len(self._flood_windows) > FLOOD_WINDOW_MAX_KEYS:
            for key, window in list(self._flood_windows.items()):
                if not window:
                    self._flood_windows.pop(key, None)

    async def _check_flood(self, event: AstrMessageEvent) -> str:
        """记一条消息；1 秒内达到阈值就禁言，返回要发的提示（空串表示不发言）。

        阈值按「条/秒」算：窗口固定 1 秒，拖到 3 就是 1 秒 3 条触发。禁言成功后
        按禁言时长做冷却，冷却期内的消息不再计数，也不会重复调接口。
        """
        if not self._flood_on():
            return ""
        # 管理员与群主禁不了，也不该禁；机器人自己更不会走到这里
        if self._is_group_admin(event):
            return ""

        group_id = str(event.get_group_id() or "")
        sender_id = str(event.get_sender_id() or "")
        if not group_id or not sender_id:
            return ""

        now = time.monotonic()
        self._prune_flood(now)
        key = (group_id, sender_id)
        if self._mute_until.get(key, 0.0) > now:
            return ""

        window = self._flood_windows.setdefault(key, deque())
        window.append(now)
        while window and now - window[0] > FLOOD_WINDOW:
            window.popleft()

        threshold = self._flood_threshold()
        if len(window) < threshold:
            return ""

        count = len(window)
        window.clear()
        seconds = self._flood_duration()
        try:
            await self._mute_member(event, sender_id, seconds)
        except Exception as exc:
            detail = str(exc)
            # 失败也压一段冷却，否则一个人刷屏会连着打接口、刷满日志
            self._mute_until[key] = now + FLOOD_FAIL_COOLDOWN
            if MUTE_FORBIDDEN in detail:
                logger.debug(f"[kw_recall] 禁言失败（无管理权限）：{detail[:120]}")
            else:
                logger.warning(f"[kw_recall] 禁言失败：{detail[:200]}")
            return ""

        self._mute_until[key] = now + seconds
        logger.info(
            f"[kw_recall] 刷屏禁言 {sender_id} {seconds}s（1 秒 {count} 条，"
            f"阈值 {threshold}）"
        )

        if not self._notify():
            return ""
        text = self._flood_reply()
        if not text:
            return ""
        return text.replace("{duration}", self._human_duration(seconds))

    # ------------------------------------------------------------------
    # 消息监听
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.platform_adapter_type(QQ_OFFICIAL_TYPES)
    async def on_group_message(self, event: AstrMessageEvent):
        """群消息入口：刷屏检测、五类规则。"""
        text = event.message_str or ""

        # 1. 刷屏检测：与五类规则互相独立，禁言后本条仍可能继续命中撤回规则
        flood_reply = await self._check_flood(event)
        if flood_reply:
            sender_id = event.get_sender_id()
            if sender_id:
                yield event.chain_result(
                    [Comp.At(qq=sender_id), Comp.Plain(f" {flood_reply}")]
                )
            else:
                yield event.plain_result(flood_reply)

        # 2. 五类规则
        active = self._active_types()
        if not active:
            return
        if active == ["keyword"] and not self._keyword_pairs():
            # 只剩违禁词但词表是空的，没什么可匹配
            return

        hit = self._match_text(text) if text.strip() else None
        if hit is None and self._on("qrcode"):
            hit = await self._match_qrcode(event)
        if hit is None:
            return

        hit_type, reason = hit

        if self._is_group_admin(event):
            return

        message_id = getattr(event.message_obj, "message_id", "")
        if not message_id:
            return

        try:
            await self._recall_group_message(event, message_id)
        except Exception as exc:  # 撤回失败不影响后续消息处理
            detail = str(exc)
            if RECALL_EXPIRED in detail or RECALL_FORBIDDEN in detail:
                logger.debug(f"[kw_recall] 未能撤回（{reason}）：{detail[:120]}")
            else:
                logger.warning(f"[kw_recall] 撤回失败（{reason}）：{detail[:200]}")
            return

        logger.info(f"[kw_recall] 已撤回消息，原因：{reason}")

        reply_text = self._reply(hit_type)
        if self._notify() and reply_text:
            sender_id = event.get_sender_id()
            # 提示开着就一定艾特；真拿不到发送者 ID 时才退回纯文本。
            if sender_id:
                # 官机会把 At 转成 <qqbot-at-user id="openid" /> 内联进文本，
                # openid 正好就是发送者 ID。
                yield event.chain_result(
                    [Comp.At(qq=sender_id), Comp.Plain(f" {reply_text}")]
                )
            else:
                yield event.plain_result(reply_text)
