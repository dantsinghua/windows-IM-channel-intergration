from __future__ import annotations
import email
import hashlib
import re
from dataclasses import dataclass, field
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parsedate_to_datetime, parseaddr
from typing import Any, Optional


# §2.1 附件识别:判定顺序 字节头 → MIME 声明 → 扩展名
_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF8", "image/gif"),
    (b"%PDF", "application/pdf"),
    (b"PK\x03\x04", "application/zip"),
)
_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_EXT_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
    ".webp": "image/webp", ".pdf": "application/pdf", ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def sniff_mime(data: bytes, declared: Optional[str] = None, name: Optional[str] = None) -> str:
    """§2.1「附件识别」:``Content-Type`` 不可信,判定顺序 **字节头 → MIME 声明 → 扩展名**;都判不出记 ``application/octet-stream``。"""
    head = data[:16]
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if declared and declared != "application/octet-stream":
        return declared
    low = (name or "").lower()
    return next((mime for ext, mime in _EXT_MIME.items() if low.endswith(ext)), "application/octet-stream")


@dataclass
class Attachment:
    name: str
    data: bytes
    mime_sniffed: str
    sha256: str

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def is_image(self) -> bool:
        return self.mime_sniffed in _IMAGE_MIMES

    def to_json(self, media_ref: Optional[str] = None) -> dict[str, Any]:
        """``mail_inbox.attach_json`` 的一项(§3.1):``[{name,size,mime_sniffed,sha256,media_ref}]``。"""
        return {"name": self.name, "size": self.size, "mime_sniffed": self.mime_sniffed,
                "sha256": self.sha256, "media_ref": media_ref}


def pick_image_attachment(attachments: list[Attachment], wanted: Optional[str]) -> Optional[Attachment]:
    """§2.3.2「附件」:按 ``相等 / 互为后缀`` 宽松匹配(ibquote ``_pick_primary``);没写文件名取第一个字节头判为图片的附件。"""
    images = [a for a in attachments if a.is_image]
    if wanted:
        low = wanted.lower()
        for a in attachments:
            n = a.name.lower()
            if n == low or n.endswith(low) or low.endswith(n):
                return a
        return None
    return images[0] if images else None


@dataclass
class ParsedMail:
    rfc_message_id: Optional[str]
    from_addr: str
    to_addrs: str
    subject: str
    date_ms: Optional[int]
    body_text: str
    attachments: list[Attachment] = field(default_factory=list)
    body_truncated: bool = False

    @property
    def body_sha256(self) -> str:
        """§2.5 第 3 层:``sha256(规范化正文 ‖ 各附件 sha256)``。"""
        h = hashlib.sha256(re.sub(r"\s+", " ", self.body_text).strip().encode("utf-8"))
        for a in sorted(self.attachments, key=lambda x: x.name):
            h.update(b"|" + a.sha256.encode("ascii"))
        return h.hexdigest()

    def message_id_or_hash(self) -> str:
        """§2.5 第 2 层:``Message-ID`` 缺失时退化为整封原文哈希,落库写 ``sha256-…``(§3.1)。"""
        return self.rfc_message_id or ("sha256-" + self.body_sha256)


def _decode_header_value(raw: Optional[str]) -> str:
    if not raw:
        return ""
    try:
        return str(make_header(decode_header(raw)))
    except Exception:                                        # noqa: BLE001 —— 畸形头不该让整封失败
        return raw


def _html_to_text(html: str) -> str:
    """§2.1 三级解码的第三级:HTML 剥标签(``<br>``/块级闭标签断行、script/style 整段删、实体还原)。

    ibquote 2026-08-14 生产实证:腾讯企业邮件服务程序发信只有 ``text/html``,本系统对端也只发 ``MIMEText(html)``,
    故 HTML 路径**不是兜底而是主路径**。
    """
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", html)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|tr|li|h[1-6]|table)\s*>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    import html as html_mod
    s = html_mod.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    return "\n".join(line.strip() for line in s.splitlines())


def _payload_text(part: Message) -> str:
    data = part.get_payload(decode=True) or b""
    charset = (part.get_content_charset() or "utf-8").lower()
    for enc in (charset, "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def parse_mime(raw: bytes) -> ParsedMail:
    """取信解码(§2.1「取信解码」三级优先):``.txt`` 附件 → ``plain`` 份 → **HTML 剥标签**。"""
    msg = email.message_from_bytes(raw)
    from_addr = parseaddr(_decode_header_value(msg.get("From")))[1].strip().lower()
    to_addrs = _decode_header_value(msg.get("To"))
    subject = _decode_header_value(msg.get("Subject"))
    mid = (msg.get("Message-ID") or "").strip() or None
    date_ms: Optional[int] = None
    if msg.get("Date"):
        try:
            date_ms = int(parsedate_to_datetime(msg["Date"]).timestamp() * 1000)
        except (TypeError, ValueError):
            date_ms = None

    txt_attach: Optional[str] = None
    plain: Optional[str] = None
    html: Optional[str] = None
    attachments: list[Attachment] = []
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        if part.get_content_maintype() == "multipart":
            continue
        filename = _decode_header_value(part.get_filename())
        disp = (part.get_content_disposition() or "").lower()
        ctype = (part.get_content_type() or "").lower()
        if filename and disp != "inline" or (disp == "attachment" and filename):
            data = part.get_payload(decode=True) or b""
            if filename.lower().endswith(".txt") and txt_attach is None:
                txt_attach = data.decode("utf-8", errors="replace")     # ① .txt 附件优先
            attachments.append(Attachment(name=filename, data=data,
                                          mime_sniffed=sniff_mime(data, ctype, filename),
                                          sha256=hashlib.sha256(data).hexdigest()))
            continue
        if ctype == "text/plain" and plain is None:
            plain = _payload_text(part)                                 # ② plain 份(含 alternative 下钻)
        elif ctype == "text/html" and html is None:
            html = _payload_text(part)                                  # ③ HTML 剥标签兜底(实为主路径)

    body = txt_attach if txt_attach is not None else (plain if plain is not None else (_html_to_text(html) if html else ""))
    truncated = False
    from . import parser
    if len(body.encode("utf-8")) > parser.BODY_MAX_BYTES:
        body = body.encode("utf-8")[:parser.BODY_MAX_BYTES].decode("utf-8", errors="ignore")
        truncated = True
    return ParsedMail(rfc_message_id=mid, from_addr=from_addr, to_addrs=to_addrs, subject=subject,
                      date_ms=date_ms, body_text=body, attachments=attachments, body_truncated=truncated)
