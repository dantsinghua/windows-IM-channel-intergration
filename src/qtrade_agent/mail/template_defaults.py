from __future__ import annotations
from typing import Any
from .config import PROFILE_COLLECTOR, PROFILE_IBQUOTE, PROFILE_QTRADE, OutboundTemplateConfig

# ---------------------------------------------------------------- §2.14.3:三份内置默认模板(代码常量,不入 mail_templates 表)
def _f(key: str, value: str, segment: str, required: bool, empty: str) -> dict[str, Any]:
    return {"key": key, "value": value, "segment": segment, "required": required, "empty": empty}


def _info_fields(*fields: tuple[str, str]) -> list[dict[str, Any]]:
    return [_f(key, value, "info", True, "dash") for key, value in fields]


#: ``ibquote-163-v1`` 的 ``body_fields``(§2.14.3 那张表逐字);``segment='info'`` 全部项锁定
IBQUOTE_BODY_FIELDS: list[dict[str, Any]] = [
    _f("来源账号", "{account_id}", "ext", True, "dash"),
    _f("通道", "{channel}", "ext", True, "dash"),
    _f("会话ID", "{session_id}", "ext", True, "dash"),
    _f("会话类型", "{sender_kind:group|private}", "ext", False, "dash"),
    _f("方向", "{dir}", "ext", True, "dash"),
    _f("消息内部ID", "{message_id}", "ext", True, "dash"),
    _f("发送方ID", "{sender_id}", "ext", False, "dash"),
    _f("媒体引用", "{media_ref}", "ext", False, "omit"),
    _f("附件超限", "{oversize}", "ext", False, "omit"),
    _f("正文留痕", "{capture_text}", "ext", False, "omit"),
    # ── 以下信息段:ibquote-163-v1 锁定(键名/顺序/取值格式一个字不能动)──
    *_info_fields(
        ("群聊", "{session_name}"), ("消息序号", "{seq}/{seq_total}"), ("昵称", "{sender_name}"),
        ("消息时间", "{ts}"), ("每日序号", "#{day_seq}"), ("消息ID", "{ext_msg_id}"),
        ("消息类型", "{msg_type}"), ("文本消息内容", "{text}"), ("图片/文件附件", "{attachments}"),
    ),
    _f("图片类型", "{image_kind}", "info", False, "omit"),
    _f("是否撤回", "{revoked}", "info", True, "dash"),
]

#: ``collector-v1``:信息段同上但 ``图片/文件附件`` 写 ``见附件``、``消息序号`` 值带「(本轮)」;**无扩展块**、仅 ``text/html``
_COLLECTOR_VALUES = {"消息序号": "{seq}/{seq_total}（本轮）", "图片/文件附件": "见附件"}
COLLECTOR_BODY_FIELDS: list[dict[str, Any]] = [
    {**item, "value": _COLLECTOR_VALUES.get(item["key"], item["value"])}
    for item in IBQUOTE_BODY_FIELDS if item["segment"] == "info"
]

#: ``qtrade-v1``:无扩展/信息之分,字段顺序照 §2.14.3 表的第三行
QTRADE_BODY_FIELDS: list[dict[str, Any]] = [
    *_info_fields(
        ("来源账号", "{account_id}"), ("通道", "{channel}"), ("会话ID", "{session_id}"),
        ("会话名", "{session_name}"), ("会话类型", "{sender_kind:群|个人}"), ("方向", "{dir}"),
        ("发送方", "{sender_name}"), ("发送方ID", "{sender_id}"), ("消息ID", "{ext_msg_id}"),
        ("消息内部ID", "{message_id}"), ("消息类型", "{msg_type}"), ("消息时间", "{ts}"),
        ("每日序号", "#{day_seq}"), ("正文", "{text}"), ("附件", "{attachments}"),
    ),
    _f("媒体引用", "{media_ref}", "info", False, "omit"),
    _f("是否撤回", "{revoked}", "info", True, "dash"),
    _f("正文留痕", "{capture_text}", "info", False, "omit"),
]

DEFAULT_TEMPLATES: dict[str, dict[str, Any]] = {
    PROFILE_IBQUOTE: {
        "subject_pattern": "转发：微信消息 [{session_name}] {summary} {ts_cn} - {seq}",
        "info_title": "微信群聊消息通知",
        "mime": "alternative+mixed",
        "body_fields": IBQUOTE_BODY_FIELDS,
    },
    PROFILE_COLLECTOR: {
        "subject_pattern": "微信群聊消息通知 - {session_name} - {sender_name} - {ext_msg_id}",
        "info_title": "微信群聊消息通知",
        "mime": "html_only",
        "body_fields": COLLECTOR_BODY_FIELDS,
    },
    PROFILE_QTRADE: {
        "subject_pattern": ("QTrade消息 {template_version} [{channel_cn}·{sender_kind:群|个人}] [{account_id}] "
                            "{session_name} {msg_type_cn} {ts_cn} #{seq}"),
        "info_title": "QTrade 消息通知 v1",
        "mime": "alternative+mixed",
        "body_fields": QTRADE_BODY_FIELDS,
    },
}

#: §2.14.3「兼容 profile 的锁定范围」
LOCKED_INFO_PROFILES = frozenset({PROFILE_IBQUOTE, PROFILE_COLLECTOR})
