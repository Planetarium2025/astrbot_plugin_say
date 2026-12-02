# -*- coding: utf-8 -*-
"""astrbot_plugin_say 指令复述插件。

让机器人把指定内容原样发一遍，不需要 @，也不经过 LLM。

行为约定：
- 不经过 LLM：命中指令后直接发送并 stop_event，不产生 token，不触发拟人化处理；
- 原样复述：只去掉指令前缀与紧随的分隔符，其余一字不改；
- 进信息库但不接着聊：复述内容会补进 chat_context 的上下文缓存，
  但本插件不产生主动发言，也不会因此续聊；
- 权限：默认仅超级管理员可用，配置页可加白名单 QQ，可选放开给普通管理员；
- 自测：授权者发送自测指令即跑一遍体检，输出逐项 PASS/FAIL。

跨插件联动均为软依赖，缺失时自动降级，不影响本插件运行。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star

PLUGIN_NAME = "astrbot_plugin_say"

BUILTIN_SUPER_ADMINS: set = set()

DEFAULT_PREFIX = "#说"

SELFTEST_KEYWORD = "自测"

# 指令与正文之间的分隔符（半角/全角空格、冒号、逗号、制表符）
_BODY_STRIP_CHARS = " \t\r\n\u3000:：,，;；"


# ---------------------------------------------------------------------------
# 基础工具（与 core_auth 保持同一套取值口径，避免跨插件判定不一致）
# ---------------------------------------------------------------------------
def _norm_qq(value: Any) -> str:
    """把各种形态的 QQ 号统一成纯数字字符串。"""
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    return "".join(ch for ch in text if ch.isdigit())


def _uid_of(event: AstrMessageEvent) -> str:
    """提取发送者 QQ（只用官方可靠来源，拿不到就返回空，绝不猜测）。"""
    try:
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            uid = _norm_qq(getter())
            if uid:
                return uid
    except Exception:  # noqa: BLE001
        pass
    try:
        sender = getattr(getattr(event, "message_obj", None), "sender", None)
        if isinstance(sender, dict):
            for key in ("user_id", "qq", "userId", "uid"):
                uid = _norm_qq(sender.get(key, ""))
                if uid:
                    return uid
        elif sender is not None:
            for attr in ("user_id", "qq", "userId", "uid"):
                uid = _norm_qq(getattr(sender, attr, ""))
                if uid:
                    return uid
    except Exception:  # noqa: BLE001
        pass
    return ""


def _self_id_of(event: AstrMessageEvent) -> str:
    """提取机器人自身 QQ（用于过滤自己的消息）。"""
    try:
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            return _norm_qq(getter())
    except Exception:  # noqa: BLE001
        pass
    try:
        return _norm_qq(getattr(event, "self_id", ""))
    except Exception:  # noqa: BLE001
        return ""


def _group_id_of(event: AstrMessageEvent) -> str:
    """群号；私聊返回空。"""
    try:
        getter = getattr(event, "get_group_id", None)
        if callable(getter):
            return str(getter() or "")
    except Exception:  # noqa: BLE001
        pass
    try:
        return str(getattr(event, "group_id", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def parse_prefix_list(raw: Any) -> List[str]:
    """
    解析配置里的指令前缀（纯函数，便于测试）。
    支持 #说、#说,#复述、#说|/说（中英文逗号、竖线、换行都认）；
    去空白、去空项、去重，保持原顺序。末尾的冒号一律去掉（由解析器统一处理）。
    """
    if isinstance(raw, (list, tuple)):
        items: List[str] = [str(x) for x in raw]
    else:
        text = str(raw if raw is not None else "")
        for sep in ("\n", "，", ",", "|", "；", ";"):
            text = text.replace(sep, "\n")
        items = text.split("\n")
    out: List[str] = []
    for item in items:
        prefix = str(item or "").strip()
        if not prefix:
            continue
        prefix = prefix.rstrip(":：")
        if not prefix.strip():
            continue
        prefix = prefix.strip()
        if prefix not in out:
            out.append(prefix)
    return out


def match_say_prefix(text: str, prefixes: List[str]) -> Optional[Tuple[str, str]]:
    """
    判断这条消息是不是复述指令（纯函数，便于测试）。

    命中返回 (命中的前缀, 去掉前缀后的正文)；不命中返回 None。
    正文只剥掉前缀后紧跟的空白与冒号/逗号，内部内容一字不动；
    只有前缀没有正文也会命中，正文为空，由调用方决定怎么提示。
    前缀匹配按长度从长到短，避免短前缀抢走更长的前缀。
    """
    raw = str(text or "")
    if not raw.strip():
        return None
    for prefix in sorted([p for p in prefixes if p], key=len, reverse=True):
        if not raw.startswith(prefix):
            continue
        body = raw[len(prefix):]
        body = body.lstrip(_BODY_STRIP_CHARS)
        return prefix, body.rstrip()
    return None


def clip_text(text: str, max_chars: int) -> Tuple[str, bool]:
    """
    截断到上限（纯函数）。返回 (结果, 是否被截断)。
    max_chars <= 0 表示不限制。
    """
    body = str(text or "")
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0 or len(body) <= limit:
        return body, False
    return body[:limit], True


def _data_dir() -> Path:
    """插件数据目录：优先 ~/.astrbot/data/plugin_data/<plugin>，失败退回插件目录。"""
    candidates = [
        Path(os.path.expanduser("~")) / ".astrbot" / "data" / "plugin_data" / PLUGIN_NAME,
        Path(__file__).resolve().parent / "_data",
    ]
    for path in candidates:
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except Exception:  # noqa: BLE001
            continue
    return Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# 插件主体
# ---------------------------------------------------------------------------
class SayPlugin(Star):
    """指令复述插件。"""

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config

        self._data_dir = _data_dir()
        self._record_path = self._data_dir / "says.jsonl"
        self._linked_prefixes: List[str] = []      # 已向 chat_context 登记过的前缀
        self._last_link_attempt = 0.0
        self._link_state: Dict[str, Any] = {}

        global _ACTIVE_PLUGIN
        _ACTIVE_PLUGIN = self

        logger.info(f"[{PLUGIN_NAME}] 已加载，数据目录：{self._data_dir}")

    # ---------------- 配置 ----------------
    def _conf(self, key: str, default: Any = None) -> Any:
        defaults: Dict[str, Any] = {
            "say_enabled": True,
            "say_prefixes": DEFAULT_PREFIX,
            "say_awake_qqs": [],
            "say_allow_admin": False,
            "say_max_chars": 300,
            "say_group_only": False,
            "say_record_enabled": True,
            "say_into_context_enabled": True,
            "say_reply_on_denied": False,
            "say_selftest_enabled": True,
            "say_audit_enabled": True,
        }
        cfg = self.config if isinstance(self.config, dict) else {}
        if key in cfg:
            value = cfg.get(key)
            if value is not None:
                return value
        return defaults.get(key, default)

    def _prefixes(self) -> List[str]:
        prefixes = parse_prefix_list(self._conf("say_prefixes", DEFAULT_PREFIX))
        return prefixes or [DEFAULT_PREFIX]

    # ---------------- 跨插件联动（软依赖） ----------------
    def _core_fn(self, name: str):
        """取 core_auth 的模块级判定函数；不在线返回 None。"""
        try:
            from astrbot_plugin_core_auth import main as core_main  # type: ignore

            fn = getattr(core_main, name, None)
            if callable(fn):
                return fn
        except Exception:  # noqa: BLE001
            return None
        return None

    def _chat_context(self):
        """取 chat_context 插件实例；不在线返回 None。"""
        try:
            from astrbot_plugin_chat_context.main import get_chat_context_plugin  # type: ignore

            return get_chat_context_plugin()
        except Exception:  # noqa: BLE001
            return None

    def _core_plugin(self):
        """取 core_auth 插件实例；不在线返回 None。"""
        try:
            from astrbot_plugin_core_auth.main import get_core_plugin  # type: ignore

            return get_core_plugin()
        except Exception:  # noqa: BLE001
            return None

    def _human_reply(self):
        try:
            from astrbot_plugin_human_reply.main import get_human_reply_plugin  # type: ignore

            return get_human_reply_plugin()
        except Exception:  # noqa: BLE001
            return None

    def _is_super(self, qq: str) -> bool:
        fn = self._core_fn("is_super_admin")
        if fn is not None:
            try:
                return bool(fn(qq))
            except Exception:  # noqa: BLE001
                pass
        return _norm_qq(qq) in BUILTIN_SUPER_ADMINS

    def _is_admin(self, qq: str) -> bool:
        fn = self._core_fn("is_admin")
        if fn is not None:
            try:
                return bool(fn(qq))
            except Exception:  # noqa: BLE001
                pass
        return _norm_qq(qq) in BUILTIN_SUPER_ADMINS

    def _awake_qqs(self) -> List[str]:
        raw = self._conf("say_awake_qqs", [])
        if isinstance(raw, str):
            raw = [x for x in raw.replace("，", ",").replace("\n", ",").split(",")]
        out: List[str] = []
        for item in raw or []:
            qq = _norm_qq(item)
            if qq and qq not in out:
                out.append(qq)
        return out

    def is_allowed(self, qq: str) -> Tuple[bool, str]:
        """
        判定是否有权使用复述指令（纯函数语义，便于测试）。
        返回 (是否允许, 允许的原因/拒绝的原因)。
        优先级：白名单 > 超级管理员 > 普通管理员（按配置）。
        """
        uid = _norm_qq(qq)
        if not uid:
            return False, "拿不到发送者 QQ"
        if uid in self._awake_qqs():
            return True, "配置白名单"
        if uid in BUILTIN_SUPER_ADMINS or self._is_super(uid):
            return True, "超级管理员"
        if bool(self._conf("say_allow_admin", False)) and self._is_admin(uid):
            return True, "管理员（已放开）"
        return False, "未授权"

    def _ensure_links(self, force: bool = False) -> Dict[str, Any]:
        """
        把"本插件的前缀"登记给 chat_context，让指令原文不进群聊缓存。
        幂等 + 带节流（默认 30 秒重试一次），chat_context 不在线也不会报错。
        """
        now = time.time()
        if not force and (now - self._last_link_attempt) < 30:
            return self._link_state
        self._last_link_attempt = now

        ctx = self._chat_context()
        state: Dict[str, Any] = {"chat_context": bool(ctx)}
        if ctx is None:
            state["registered"] = []
            self._link_state = state
            return state

        add = getattr(ctx, "add_ignore_prefix", None)
        registered: List[str] = []
        # 以 chat_context 当前清单为准，热重载后需要重新登记
        existing = getattr(ctx, "_ignore_text_prefixes", None)
        if callable(add):
            for prefix in self._prefixes():
                already = (
                    prefix in existing
                    if isinstance(existing, (list, tuple, set))
                    else prefix in self._linked_prefixes
                )
                if already:
                    if prefix not in self._linked_prefixes:
                        self._linked_prefixes.append(prefix)
                    registered.append(prefix)
                    continue
                try:
                    add(prefix)
                    if prefix not in self._linked_prefixes:
                        self._linked_prefixes.append(prefix)
                    registered.append(prefix)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[{PLUGIN_NAME}] 登记忽略前缀 {prefix!r} 失败：{exc}")
        state["registered"] = registered
        state["has_add_ignore_prefix"] = callable(add)
        state["has_record_bot_line"] = callable(getattr(ctx, "record_bot_line", None))
        self._link_state = state
        return state

    # ---------------- 记录 ----------------
    def _append_record(self, payload: Dict[str, Any], path: Optional[Path] = None) -> bool:
        try:
            target = path or self._record_path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 写复述记录失败：{exc}")
            return False

    def _record_say(
        self,
        umo: str,
        group_id: str,
        uid: str,
        nickname: str,
        text: str,
        prefix: str,
        clipped: bool,
    ) -> None:
        """登记一次复述：本地 JSONL + chat_context 缓存。"""
        if bool(self._conf("say_record_enabled", True)):
            self._append_record(
                {
                    "ts": round(time.time(), 3),
                    "umo": umo,
                    "group_id": group_id,
                    "uid": uid,
                    "nickname": nickname,
                    "prefix": prefix,
                    "clipped": bool(clipped),
                    "text": text,
                }
            )
        if bool(self._conf("say_into_context_enabled", True)):
            ctx = self._chat_context()
            record = getattr(ctx, "record_bot_line", None) if ctx else None
            if callable(record):
                try:
                    record(umo, text)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[{PLUGIN_NAME}] 写入群聊上下文失败：{exc}")
            elif ctx is not None:
                logger.debug(
                    f"[{PLUGIN_NAME}] chat_context 缺少 record_bot_line 接口，跳过写入"
                )

    # ---------------- 生命周期 ----------------
    @filter.on_astrbot_loaded()
    async def _on_astrbot_loaded(self):
        """全部插件加载完成后先登记一次，避免第一条指令原文被记进缓存。"""
        try:
            state = self._ensure_links(force=True)
            logger.info(
                f"[{PLUGIN_NAME}] 启动登记完成：chat_context={'在线' if state.get('chat_context') else '未加载'}，"
                f"已登记前缀={state.get('registered')}，"
                f"写缓存接口={state.get('has_record_bot_line')}"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 启动登记失败：{exc}")

    # ---------------- 主处理器 ----------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _say_listener(self, event: AstrMessageEvent):
        """识别指令前缀并原样复述，不进入 LLM。"""
        if not bool(self._conf("say_enabled", True)):
            return
        try:
            raw = str(getattr(event, "message_str", "") or "")
            if not raw.strip():
                return
            prefixes = self._prefixes()
            matched = match_say_prefix(raw, prefixes)
            if matched is None:
                return

            umo = str(getattr(event, "unified_msg_origin", "") or "")
            uid = _uid_of(event)
            self_id = _self_id_of(event)
            if not uid or (self_id and uid == self_id):
                return  # 机器人自己的消息不响应，避免自激
            if bool(self._conf("say_group_only", False)) and not _group_id_of(event):
                return

            # 标记该消息已被专用指令处理器接管
            try:
                setter = getattr(event, "set_extra", None)
                if callable(setter):
                    setter("core_auth_cmd_handled", True)
            except Exception:  # noqa: BLE001
                pass

            prefix, body = matched
            allowed, why = self.is_allowed(uid)

            if not allowed:
                logger.warning(
                    f"[{PLUGIN_NAME}] 拒绝未授权复述：uid={uid} umo={umo} 原因={why}"
                )
                if bool(self._conf("say_reply_on_denied", False)):
                    await self._send(umo, "这个指令你没有权限。")
                    event.stop_event()
                else:
                    # 未授权时静默忽略，消息交还正常链路
                    self._strip_cmd_mark(event)
                return

            self._ensure_links()

            # 自测指令
            if body.strip() == SELFTEST_KEYWORD and bool(self._conf("say_selftest_enabled", True)):
                self._strip_cmd_mark(event)
                event.stop_event()
                report = await self.self_test(event=event)
                await self._send(umo, report)
                return

            if not body.strip():
                await self._send(umo, "指令后面要跟内容。")
                event.stop_event()
                return

            clipped_body, clipped = clip_text(body, self._conf("say_max_chars", 300))

            ok = await self._send(umo, clipped_body)
            event.stop_event()

            if ok:
                nickname = ""
                try:
                    nickname = str(event.get_sender_name() or "")
                except Exception:  # noqa: BLE001
                    nickname = ""
                self._record_say(
                    umo=umo,
                    group_id=_group_id_of(event),
                    uid=uid,
                    nickname=nickname,
                    text=clipped_body,
                    prefix=prefix,
                    clipped=clipped,
                )
                if bool(self._conf("say_audit_enabled", True)):
                    self._append_record_audit(
                        {
                            "ts": round(time.time(), 3),
                            "kind": "say",
                            "uid": uid,
                            "nickname": nickname,
                            "umo": umo,
                            "prefix": prefix,
                            "chars": len(clipped_body),
                            "clipped": bool(clipped),
                            "ok": True,
                        }
                    )
                logger.info(
                    f"[{PLUGIN_NAME}] 已复述：uid={uid} umo={umo} 前缀={prefix!r} "
                    f"字数={len(clipped_body)}{'（已截断）' if clipped else ''}，来源={why}"
                )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 复述处理异常：{exc}")

    def _strip_cmd_mark(self, event: AstrMessageEvent) -> None:
        """撤销指令标记（未授权时要把消息还给正常链路）。"""
        try:
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                setter("core_auth_cmd_handled", False)
        except Exception:  # noqa: BLE001
            pass

    async def _send(self, umo: str, text: str) -> bool:
        """直发一条纯文本（绕过 result / on_decorating_result，保持原样）。"""
        if not umo:
            return False
        try:
            await self.context.send_message(umo, MessageChain().message(text))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 发送失败：{exc}")
            return False

    def _append_record_audit(self, payload: Dict[str, Any]) -> None:
        self._append_record(payload, path=self._data_dir / "audit.jsonl")

    # ---------------- 自测 ----------------
    async def self_test(self, event: Optional[AstrMessageEvent] = None) -> str:
        """
        跑一遍自检，返回人类可读的报告（也供外部脚本直接 await 调用）。

        只做只读检查 + 一个临时文件的写入验证，不会改动任何配置，
        也不会真的往群里发内容（真正发送由调用方负责）。
        """
        results: List[Tuple[str, bool, str]] = []

        def check(name: str, ok: bool, detail: str = "") -> None:
            results.append((name, bool(ok), detail))

        # 1. 配置：前缀
        prefixes = self._prefixes()
        check(
            "指令前缀配置",
            bool(prefixes),
            f"{prefixes}" if prefixes else "为空，已回退默认 " + DEFAULT_PREFIX,
        )

        # 2. 解析：普通写法
        m1 = match_say_prefix("#说 你好世界", ["#说"])
        check(
            "解析（空格分隔）",
            m1 == ("#说", "你好世界"),
            f"得到 {m1}",
        )

        # 3. 解析：全角冒号
        m2 = match_say_prefix("#说：你好世界", ["#说"])
        check("解析（全角冒号）", m2 == ("#说", "你好世界"), f"得到 {m2}")

        # 4. 解析：无内容
        m3 = match_say_prefix("#说", ["#说"])
        check("解析（无内容）", m3 == ("#说", ""), f"得到 {m3}")

        # 5. 解析：不该命中的
        m4 = match_say_prefix("今天#说你好", ["#说"])
        check("解析（非开头不命中）", m4 is None, f"得到 {m4}")

        # 6. 长前缀优先
        m5 = match_say_prefix("#说明 这是正文", ["#说", "#说明"])
        check("解析（长前缀优先）", m5 == ("#说明", "这是正文"), f"得到 {m5}")

        # 7. 截断
        clipped, flag = clip_text("啊" * 50, 10)
        check("超长截断", len(clipped) == 10 and flag, f"长度={len(clipped)} 截断={flag}")

        # 8. 超管判定通道：未知号码应返回 False，且调用不报错
        ok_super = self._is_super("10000000001")
        check(
            "超管判定通道",
            ok_super is False,
            "core_auth 判定" if self._core_plugin() is not None else "core_auth 未加载，内置名单为空",
        )

        # 9. 权限：陌生号
        ok_stranger, why_stranger = self.is_allowed("10000000001")
        check("陌生号被拒", not ok_stranger, why_stranger)

        # 10. 权限：白名单
        awake = self._awake_qqs()
        if awake:
            ok_wl, why_wl = self.is_allowed(awake[0])
            check("白名单生效", ok_wl, f"{awake[0]} -> {why_wl}")
        else:
            check("白名单生效", True, "未配置白名单（仅超管可用，属正常）")

        # 11. core_auth 在线
        core_instance = self._core_plugin()
        check(
            "core_auth 联动",
            core_instance is not None,
            "is_super_admin / is_admin 可用" if core_instance is not None else "未加载，权限退回内置超管名单",
        )

        # 12. chat_context 在线 + 接口
        ctx = self._chat_context()
        has_add = bool(ctx is not None and callable(getattr(ctx, "add_ignore_prefix", None)))
        has_rec = bool(ctx is not None and callable(getattr(ctx, "record_bot_line", None)))
        check(
            "chat_context 联动",
            ctx is not None and has_rec,
            (
                f"在线；add_ignore_prefix={has_add} record_bot_line={has_rec}"
                if ctx is not None
                else "未加载，复述不会进群聊缓存"
            ),
        )

        # 13. 前缀登记状态
        link = self._ensure_links(force=True)
        check(
            "指令原文不污染缓存",
            bool(link.get("registered")),
            f"已登记 {link.get('registered')}" if link.get("registered") else "未登记（chat_context 不支持或未加载）",
        )

        # 14. human_reply 在线（仅信息，不参与本链路）
        hr = self._human_reply()
        check(
            "human_reply 旁路确认",
            True,
            "在线，但直发不经过它的发送前清理" if hr is not None else "未加载（不影响）",
        )

        # 15. 记录可写
        probe = self._data_dir / "_selftest.jsonl"
        wrote = self._append_record({"ts": time.time(), "probe": True}, path=probe)
        readable = False
        if wrote:
            try:
                with probe.open("r", encoding="utf-8") as fh:
                    readable = bool(fh.readline().strip())
            except Exception:  # noqa: BLE001
                readable = False
        check("复述库可写", wrote and readable, str(self._data_dir))

        # 16. 阻止 LLM 的 API 可用
        api_ok = True
        detail_api = "stop_event / set_extra 可用"
        if event is not None:
            api_ok = callable(getattr(event, "stop_event", None))
            if not api_ok:
                detail_api = "当前事件对象没有 stop_event"
        check("阻止后续 LLM 处理", api_ok, detail_api)

        passed = sum(1 for _n, ok, _d in results if ok)
        total = len(results)
        lines = [f"【{PLUGIN_NAME} 自测】{passed}/{total} 通过"]
        for name, ok, detail in results:
            lines.append(f"{'PASS' if ok else 'FAIL'} · {name}" + (f"：{detail}" if detail else ""))
        if passed != total:
            lines.append("有失败项，详见上面逐条说明；不影响已通过的路径继续工作。")
        return "\n".join(lines)

    async def terminate(self):
        global _ACTIVE_PLUGIN
        if _ACTIVE_PLUGIN is self:
            _ACTIVE_PLUGIN = None
        logger.info(f"[{PLUGIN_NAME}] 已卸载。")


# ---------------------------------------------------------------------------
# 模块级访问点（供其它插件/脚本探测）
# ---------------------------------------------------------------------------
_ACTIVE_PLUGIN: Optional[SayPlugin] = None


def get_say_plugin() -> Optional[SayPlugin]:
    return _ACTIVE_PLUGIN
