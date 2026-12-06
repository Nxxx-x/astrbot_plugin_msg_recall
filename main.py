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
import inspect
import os
import re
import time
from collections import OrderedDict
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

try:  # 官机适配器依赖 botpy，理论上必装；缺失时插件仍可加载
    from botpy.http import Route
except Exception:  # pragma: no cover
    Route = None  # type: ignore[assignment]

try:  # 插件可视化视图的后端 API，AstrBot 4.24.2 起提供
    from astrbot.api.web import error_response, json_response, request
except Exception:  # pragma: no cover
    error_response = None  # type: ignore[assignment]
    json_response = None  # type: ignore[assignment]
    request = None  # type: ignore[assignment]

PLUGIN_NAME = "astrbot_plugin_msg_recall"

QQ_OFFICIAL_TYPES = (
    filter.PlatformAdapterType.QQOFFICIAL
    | filter.PlatformAdapterType.QQOFFICIAL_WEBHOOK
)

PLUGIN_VERSION = "1.3.0"


MAX_KEYWORDS = 200
MAX_KEYWORD_LEN = 50
MAX_REPLY_LEN = 200
# 「不撤回的成员」名单：够用即可，避免配置页填上千行拖慢加载
MAX_SKIP_IDS = 200
MAX_ID_LEN = 64

# 本地记录的群成员：官方成员列表接口是内邀能力，多数机器人拿不到，
# 所以把群里发过言的人记下来，给「免撤名单」页面兜底。
MAX_SEEN_PER_GROUP = 500
MAX_SEEN_GROUPS = 20
SEEN_FLUSH_INTERVAL = 60.0
SEEN_KV_KEY = "member_cache"
MEMBER_PAGE_LIMIT = 30
MEMBER_MAX_PAGES = 10
OFFICIAL_FORBIDDEN = "11253"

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

# QQ 官机的原生表情（含超级表情、收藏的表情包）不以 Unicode 字符下发，
# 适配器会把 <faceType=4,...> 转成 [表情:描述] 或 [表情]。这类属于 QQ 自带
# 表情，不纳入 emoji 撤回；匹配前统一剥掉，免得标签里的描述文字干扰违禁词。
FACE_TAG_RE = re.compile(r"\[表情(?::[^\]]*)?\]")

# 官机的 @ 同样以标签形式留在文本里（适配器只会提前剥掉 @ 机器人自己的标记）：
#   <qqbot-at-user id="openid" />   <@!openid>   <@openid>
# openid 常带一长串数字，不剥掉会被号码规则误判成号码；里面的字母也会误命中违禁词。
AT_TAG_RE = re.compile(r"<qqbot-at-user\b[^>]*>|<@!?[^>]*>", re.IGNORECASE)


def _strip_markup(text: str) -> str:
    """剥掉官机的 @ 与表情标签，只留用户真正打的文字。

    两个标签都以 `[` 或 `<` 开头，正文里没有这两个字符时直接返回，
    省掉两次正则扫描——群里绝大多数消息都走这条快路。
    """
    if "[" not in text and "<" not in text:
        return text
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
# 图片下载并发上限：群里突发送图时把带宽 / 磁盘占用压平，判定结果不变，只是排队
IMAGE_DOWNLOAD_CONCURRENCY = 4
QR_DECODE_TIMEOUT = 10
# 同一张图（同一 URL / 文件名）只解码一次，群里反复转发的表情包不再重复算
QR_CACHE_SIZE = 256
QR_CONCURRENCY = 2

# 官机撤回的两类"预期内"失败：消息已超 2 分钟（40064004）、机器人没有群管理
# 权限（40062003）。这类不刷 warning，否则群里一条漏撤就报一次，日志会被冲爆。
RECALL_EXPIRED = "40064004"
RECALL_FORBIDDEN = "40062003"


def _has_emoji(text: str, stripped: bool = False) -> bool:
    """判断文本里有没有 Unicode emoji（😀 ❤️ 👍 这类），有一个就算命中。

    规则只关心"有没有"，找到第一个就返回，不做全量计数——群里大部分消息
    不含表情，短路判断比逐簇统计省一大截。
    QQ 原生表情 / 超级表情（适配器转成的 [表情:捂脸]、[表情]）不算 emoji，
    这些标签和 @ 标签在判断前统一剥掉，避免标签里的描述文字干扰。

    调用方已经剥过标签时传 stripped=True，避免重复两次正则替换。
    """
    rest = text if stripped else _strip_markup(text)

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


def _parse_ids(raw: Any) -> frozenset[str]:
    """把配置里的多行文本解析成 ID 集合（统一小写，便于比对）。

    兼容三种写法：多行文本、逗号/空格混排、以及配置框架可能给到的列表。
    openid 大小写在不同版本里并不统一，统一转小写后比对最稳。
    """
    if isinstance(raw, (list, tuple)):
        lines = [str(item) for item in raw]
    else:
        lines = re.split(r"[\s,，、;；]+", str(raw or ""))

    ids: set[str] = set()
    for line in lines:
        value = line.strip().strip("\"'")[:MAX_ID_LEN].lower()
        if value:
            ids.add(value)
        if len(ids) >= MAX_SKIP_IDS:
            break
    return frozenset(ids)


class MessageRecall(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        # AstrBotConfig 继承自 dict；缺失时退化为空字典，靠代码里的默认值兜底
        self.config = config if isinstance(config, dict) else {}
        self._qr_detector = None
        self._qr_missing_warned = False
        # OpenCV / NumPy 模块引用：detector 就绪时一并缓存，供解码线程复用，
        # 避免每条带图消息在线程里重复 import
        self._cv2: Any = None
        self._np: Any = None
        # 解码是 CPU 密集操作，用信号量限制并发；同时避免把事件循环线程池占满
        self._qr_sem = asyncio.Semaphore(QR_CONCURRENCY)
        # 图片下载同样限流：官方图片走网络，洪峰时不设上限会把带宽 / 临时文件打满
        self._dl_sem = asyncio.Semaphore(IMAGE_DOWNLOAD_CONCURRENCY)
        self._qr_cache: OrderedDict[str, str] = OrderedDict()
        # 词表解析结果缓存：配置对象每被保存一次，原始文本才变，届时自动重算
        self._kw_raw: Any = None
        self._kw_pairs: list[tuple[str, str]] = []
        # 免撤名单同样缓存，命中率低但每条消息都要查，没必要反复解析文本
        self._skip_raw: Any = None
        self._skip_set: frozenset[str] = frozenset()
        # 本地记录的群成员：官方成员列表是内邀接口，拿不到时用这份兜底。
        # 存 AstrBot 的 KV 里，插件目录保持干净；首次用到时异步加载。
        self._seen: dict[str, dict[str, Any]] = {}
        self._seen_loaded = False
        self._seen_dirty = False
        self._seen_flushed = time.monotonic()
        self._last_bot: Any = None
        self._register_web_api(context)
        # 老版本有独立的「提示艾特人」开关，现在并入「全局提示」：提示开着就艾特。
        # 这里只清内存里的残留键，不主动写盘，等下次保存时自然从文件里消失。
        if "notify_at" in self.config:
            self.config.pop("notify_at", None)
            logger.info("[kw_recall] 旧配置 notify_at 已并入「全局提示」")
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

    def _skip_ids(self) -> frozenset[str]:
        """手动填写的免撤成员 ID；留空即不启用，配置变了才重新解析。"""
        raw = self.config.get("skip_ids", "")
        if raw == self._skip_raw:
            return self._skip_set
        self._skip_raw = raw
        self._skip_set = _parse_ids(raw)
        return self._skip_set

    def _on(self, key: str) -> bool:
        raw = self._group(key).get("enabled", DEFAULT_ENABLED.get(key, True))
        return bool(raw)

    def _reply(self, key: str) -> str:
        raw = self._group(key).get("reply", DEFAULT_REPLIES[key])
        if raw is None:
            raw = DEFAULT_REPLIES[key]
        return str(raw).strip()[:MAX_REPLY_LEN]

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
    # 免撤名单：本地成员记录 + 可视化视图
    # ------------------------------------------------------------------

    def _register_web_api(self, context: Context) -> None:
        """注册「免撤名单」页面的后端接口；旧版 AstrBot 没有该能力时静默跳过。"""
        register = getattr(context, "register_web_api", None)
        if not callable(register) or json_response is None or request is None:
            return
        routes = (
            (f"/{PLUGIN_NAME}/members", self.api_members, ["GET"], "群成员列表"),
            (
                f"/{PLUGIN_NAME}/members/save",
                self.api_save_members,
                ["POST"],
                "保存免撤名单",
            ),
        )
        for route, handler, methods, desc in routes:
            try:
                register(route, handler, methods, desc)
            except Exception as exc:  # pragma: no cover - 取决于宿主版本
                logger.debug(f"[kw_recall] 注册视图接口失败（{route}）：{exc}")

    async def _ensure_seen(self) -> None:
        """首次用到时把上次记录的成员从 KV 读回来；失败就当作空。"""
        if self._seen_loaded:
            return
        self._seen_loaded = True
        try:
            data = await self.get_kv_data(SEEN_KV_KEY, {})
        except Exception as exc:
            logger.debug(f"[kw_recall] 成员记录读取失败：{exc}")
            return
        if not isinstance(data, dict):
            return
        for gid, item in data.items():
            if not isinstance(item, dict):
                continue
            members = item.get("members")
            if not isinstance(members, dict):
                continue
            self._seen[str(gid)] = {
                "name": str(item.get("name") or ""),
                "members": {
                    str(oid): {
                        "name": str(val.get("name") or "")
                        if isinstance(val, dict)
                        else "",
                        "role": str(val.get("role") or "")
                        if isinstance(val, dict)
                        else "",
                        "ts": float(val.get("ts") or 0)
                        if isinstance(val, dict)
                        else 0.0,
                    }
                    for oid, val in members.items()
                },
            }
        self._seen_dirty = False

    def _remember_member(self, event: AstrMessageEvent) -> None:
        """把发言者记进本地成员表，官方接口不可用时用这份名单兜底。"""
        try:
            gid = str(event.get_group_id() or "")
        except Exception:
            return
        if not gid:
            return
        sender_ids = self._sender_ids(event)
        if not sender_ids:
            return
        openid = sender_ids[0]

        group = self._seen.get(gid)
        if group is None:
            if len(self._seen) >= MAX_SEEN_GROUPS:
                # 群太多时丢掉最久没动静的那个，避免文件无限膨胀
                oldest = min(
                    self._seen,
                    key=lambda key: max(
                        (m["ts"] for m in self._seen[key]["members"].values()),
                        default=0.0,
                    ),
                )
                self._seen.pop(oldest, None)
            group = {"name": "", "members": {}}
            self._seen[gid] = group

        members = group["members"]
        if openid not in members and len(members) >= MAX_SEEN_PER_GROUP:
            return

        name = ""
        getter = getattr(event, "get_sender_name", None)
        if callable(getter):
            try:
                name = str(getter() or "")[:32]
            except Exception:
                name = ""
        role = ""
        raw = getattr(event.message_obj, "raw_message", None)
        author = getattr(raw, "author", None)
        if author is not None:
            role = str(getattr(author, "member_role", "") or "")

        members[openid] = {"name": name, "role": role, "ts": time.time()}
        self._seen_dirty = True
        if time.monotonic() - self._seen_flushed >= SEEN_FLUSH_INTERVAL:
            self._seen_flushed = time.monotonic()
            try:
                asyncio.get_running_loop().create_task(self._flush_seen())
            except RuntimeError:  # pragma: no cover - 无事件循环时直接跳过
                pass

    async def _flush_seen(self) -> None:
        if not self._seen_dirty:
            return
        self._seen_dirty = False
        try:
            await self.put_kv_data(SEEN_KV_KEY, self._seen)
        except Exception as exc:
            self._seen_dirty = True
            logger.debug(f"[kw_recall] 成员记录写入失败：{exc}")

    async def terminate(self) -> None:
        """插件卸载 / 重载时把成员记录存回 KV。"""
        if not self._seen:
            return
        self._seen_dirty = True
        try:
            await self._flush_seen()
        except Exception:  # pragma: no cover - 退出路径不抛错
            pass

    async def _fetch_remote_members(self, gid: str) -> tuple[list[dict[str, Any]], str]:
        """调用官方群成员列表接口，返回 (成员, 失败原因)。"""
        if Route is None:
            return [], "当前环境缺少 botpy，无法调用官方接口"
        bot = self._last_bot
        api = getattr(bot, "api", None) if bot is not None else None
        # botpy 各版本挂载位置略有差异：新版在 api._http，旧版在 api.http
        http = getattr(api, "_http", None) or getattr(api, "http", None)
        if http is None:
            return [], "还没有收到过群消息，暂时拿不到机器人连接"

        members: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(MEMBER_MAX_PAGES):
            route = Route("GET", "/v2/groups/{group_openid}/members", group_openid=gid)
            params = {"cursor": cursor} if cursor else {}
            try:
                data = await http.request(route, params=params)
            except Exception as exc:
                message = str(exc)
                if OFFICIAL_FORBIDDEN in message:
                    return (
                        [],
                        "官方成员列表是内邀能力（11253 无权限），先用群里出现过的人",
                    )
                return [], f"官方接口调用失败：{message[:80]}"
            if not isinstance(data, dict):
                return [], "官方接口没有返回数据"
            for item in data.get("members") or []:
                if isinstance(item, dict) and item.get("member_openid"):
                    members.append(item)
            cursor = str(data.get("next_cursor") or "")
            if not cursor:
                break
        return members, ""

    def _group_summaries(self) -> list[dict[str, Any]]:
        groups = [
            {
                "id": gid,
                "name": str(info.get("name") or f"群 {gid[-6:]}"),
                "count": len(info.get("members") or {}),
            }
            for gid, info in self._seen.items()
        ]
        groups.sort(key=lambda item: -item["count"])
        return groups

    async def _members_payload(self, gid: str, remote: bool) -> dict[str, Any]:
        """组装页面数据：不带 group 时返回群列表，带了就返回该群成员。"""
        await self._ensure_seen()
        selected = sorted(self._skip_ids())
        if not gid:
            return {
                "groups": self._group_summaries(),
                "selected": selected,
                "version": PLUGIN_VERSION,
            }

        local = (self._seen.get(gid) or {}).get("members") or {}
        merged: dict[str, dict[str, Any]] = {
            oid.lower(): {
                "openid": oid,
                "name": str(info.get("name") or ""),
                "role": str(info.get("role") or ""),
                "source": "local",
                "seen": True,
            }
            for oid, info in local.items()
        }

        source = "local"
        notice = ""
        if remote:
            remote_members, reason = await self._fetch_remote_members(gid)
            if remote_members:
                source = "remote"
                for item in remote_members:
                    openid = str(item.get("member_openid") or "")
                    if not openid:
                        continue
                    entry = merged.get(openid.lower())
                    if entry is None:
                        entry = {
                            "openid": openid,
                            "name": "",
                            "role": "",
                            "source": "remote",
                            "seen": False,
                        }
                        merged[openid.lower()] = entry
                    entry["name"] = str(item.get("username") or entry["name"])
                    entry["role"] = str(item.get("member_role") or entry["role"])
                    entry["source"] = "remote"
            else:
                notice = reason

        def sort_key(item: dict[str, Any]) -> tuple[int, str]:
            role = item.get("role") or ""
            rank = 0 if role == "owner" else 1 if role == "admin" else 2
            return rank, (item.get("name") or item.get("openid") or "").lower()

        members = sorted(merged.values(), key=sort_key)
        for item in members:
            item["selected"] = str(item["openid"]).lower() in selected

        return {
            "group": gid,
            "group_name": str((self._seen.get(gid) or {}).get("name") or ""),
            "members": members,
            "selected": selected,
            "source": source,
            "notice": notice,
        }

    async def api_members(self):
        """GET：群列表或某个群的成员（remote=1 时顺带调官方接口）。"""
        gid = str(request.query.get("group", "") or "")[:128]
        remote = str(request.query.get("remote", "") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        return json_response(await self._members_payload(gid, remote))

    async def api_save_members(self):
        """POST：把页面勾选结果写回配置项 skip_ids。"""
        payload = await request.json(default={})
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list):
            return error_response("ids 必须是数组", status_code=400)
        saved = self._apply_skip_ids(ids)
        return json_response({"saved": True, "count": len(saved), "ids": sorted(saved)})

    def _apply_skip_ids(self, ids: list[Any]) -> frozenset[str]:
        clean = _parse_ids([str(item) for item in ids])
        self.config["skip_ids"] = "\n".join(sorted(clean))
        saver = getattr(self.config, "save_config", None)
        if callable(saver):
            try:
                saver()
            except Exception as exc:
                logger.warning(f"[kw_recall] 免撤名单保存失败：{exc}")
        return clean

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

        if self._on("emoji") and _has_emoji(text, stripped=True):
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
        # 适配器实现不一：多数是协程，也有直接返回路径字符串的同步版本。
        # 两种都接住，免得同步实现被 wait_for 判成不可等待对象直接报错。
        async with self._dl_sem:
            try:
                result = convert()
                if inspect.isawaitable(result):
                    path = await asyncio.wait_for(
                        result, timeout=IMAGE_DOWNLOAD_TIMEOUT
                    )
                else:
                    path = result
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

    def _get_qr_detector(self) -> Any:
        """懒加载 OpenCV 检测器；缺库或初始化失败只警告一次，之后直接降级。

        不重复尝试 import：缺库时每条带图消息都抛一次 ImportError 纯属浪费，
        装完依赖重启插件即可恢复（日志里也是这么提示的）。
        成功后把 cv2 / numpy 模块也缓存到 self，解码线程直接复用。
        """
        if self._qr_detector is not None:
            return self._qr_detector
        if self._qr_missing_warned:
            return None
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            self._cv2 = cv2
            self._np = np
            self._qr_detector = cv2.QRCodeDetector()
        except Exception as exc:
            self._qr_missing_warned = True
            if isinstance(exc, ImportError):
                logger.warning(
                    "[kw_recall] 未安装 opencv-python-headless，二维码撤回不可用；"
                    "请 pip install opencv-python-headless 后重启"
                )
            else:
                logger.warning(f"[kw_recall] 二维码检测器初始化失败，已跳过：{exc}")
            return None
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
                    asyncio.to_thread(
                        self._decode_qr_sync, self._cv2, self._np, detector, path
                    ),
                    timeout=QR_DECODE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.debug("[kw_recall] 二维码解码超时，跳过")
                return ""
            except Exception as exc:
                logger.debug(f"[kw_recall] 二维码解码异常：{exc}")
                return ""

    @staticmethod
    def _decode_qr_sync(cv2, np, detector, path: str) -> str:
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
    def _sender_ids(event: AstrMessageEvent) -> tuple[str, ...]:
        """收集可用于比对的身份标识：适配器给的发送者 ID + 原始报文里的 openid。

        QQ 官机只下发 openid（拿不到 QQ 号），不同适配器把它放在不同字段里，
        这里把常见的几个都收集起来，配置里填其中任意一个都能命中。
        """
        values: list[str] = []
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            try:
                values.append(str(getter() or ""))
            except Exception:
                pass
        raw = getattr(event.message_obj, "raw_message", None)
        author = getattr(raw, "author", None)
        for attr in ("member_openid", "user_openid", "id"):
            value = getattr(author, attr, None)
            if value:
                values.append(str(value))
        cleaned = [value.strip() for value in values if value and value.strip()]
        # 去重但保持顺序，日志里看得清楚
        return tuple(dict.fromkeys(cleaned))

    def _is_skipped(self, event: AstrMessageEvent) -> bool:
        """发送者是否在手动填写的免撤名单里；名单为空时不启用。"""
        ids = self._skip_ids()
        if not ids:
            return False
        sender_ids = self._sender_ids(event)
        if any(value.lower() in ids for value in sender_ids):
            return True
        if sender_ids:
            # 名单开着但没命中：把 ID 写进 debug 日志，方便复制到配置里
            logger.debug(f"[kw_recall] 免撤名单未命中，可填：{sender_ids[0]}")
        return False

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

    # ------------------------------------------------------------------
    # 消息监听
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.platform_adapter_type(QQ_OFFICIAL_TYPES)
    async def on_group_message(self, event: AstrMessageEvent):
        """群消息入口：五类规则命中就撤回。"""
        # 记录发言者，供「免撤名单」页面展示；顺手留住 bot 供页面调成员接口
        self._last_bot = getattr(event, "bot", None)
        await self._ensure_seen()
        self._remember_member(event)

        # 群主与管理员的消息本来就撤不了，也不该撤。放在最前面直接跳过：
        # 否则管理员发一张图，仍会下载并解码一遍二维码，纯属白烧 CPU。
        if self._is_group_admin(event):
            return

        # 手动填写的免撤名单：命中就整体跳过，连规则都不走
        if self._is_skipped(event):
            return

        text = event.message_str or ""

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
