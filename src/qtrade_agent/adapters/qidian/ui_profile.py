from __future__ import annotations
import logging
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Optional
from ...workflow.yaml_min import YamlError, safe_load
import xml.etree.ElementTree as ET

log = logging.getLogger("qtrade.qidian.ui")

def profiles_root():
    """profile 数据文件的根,按**包内资源**定位(``importlib.resources``)。

    🔴 不用源码树相对路径:装成 wheel 后 ``__file__`` 旁边未必有 ``profiles/`` —— 数据文件要靠
    ``pyproject.toml`` 的 ``package-data`` 打进去,定位也必须走包资源(``tests/test_packaging.py`` 守这条)。
    """
    return resources.files(__package__).joinpath("profiles")

#: 02 §2.2.3 的 profile 回退告警。**码已登记**(02 §3.7:`info`、subject `account:<id>`),码常量与
#: severity 的唯一出处 = ``alerts.REGISTERED``;本模块只引用(再导出是为了不改既有 import 点)。

_SEQ_RE = re.compile(r"(\d+)$")

# ---------------------------------------------------------------------------- profile
class ProfileError(ValueError):
    """profile 文件不合 schema(坏文件拒绝加载,不拒绝启动)。"""


@dataclass(frozen=True)
class Profile:
    """一份定位表。``nodes`` 的每个锚点 = ``{id?, text_any?, desc_any?}``,三者取或。"""
    version: str
    package: str
    splash_activity: str
    ime: str
    activities: dict[str, str]
    nodes: dict[str, dict[str, Any]]
    markers: dict[str, list[str]]
    timeouts: dict[str, float]
    coord_fallback: dict[str, Any] = field(default_factory=dict)
    verify_input: bool = True
    title_sources: tuple[str, ...] = ("uiautomator", "dumpsys_top")

    @property
    def version_tuple(self) -> tuple[int, ...]:
        return version_tuple(self.version)

    def anchor(self, name: str) -> dict[str, Any]:
        a = self.nodes.get(name)
        if not a:
            raise ProfileError(f"profile {self.version} 缺锚点 {name}")
        return a

    def timeout(self, name: str, default: float) -> float:
        v = self.timeouts.get(name)
        return float(v) if isinstance(v, (int, float)) else default

    def coord(self, name: str) -> Optional[tuple[int, int]]:
        """坐标兜底:只有 profile 显式 ``coord_fallback.enabled: true`` 才给值,否则恒 ``None``。"""
        if not self.coord_fallback.get("enabled"):
            return None
        v = (self.coord_fallback.get("taps") or {}).get(name)
        if isinstance(v, str):
            parts = v.split()
            if len(parts) == 2 and all(p.lstrip("-").isdigit() for p in parts):
                return int(parts[0]), int(parts[1])
        return None


_REQUIRED_NODES = ("agree_button", "relogin_button", "login_account", "login_password", "login_submit",
                   "main_marker", "search_entry", "search_result_first", "card_send_msg", "card_identity",
                   "chat_title", "chat_input", "chat_send")


def version_tuple(v: str) -> tuple[int, ...]:
    """``"1.2.3.4"`` → ``(1,2,3,4)``;非数字段按 0(比较只用于挑 profile,不参与别处)。"""
    matches = (_SEQ_RE.search(part) for part in (v or "").split("."))
    return tuple(int(match.group(1)) if match else 0 for match in matches)


def parse_profile(text: str, *, version: str) -> Profile:
    d = safe_load(text)
    if not isinstance(d, dict):
        raise ProfileError("profile 顶层必须是映射")
    if int(d.get("schema") or 0) != 1:
        raise ProfileError(f"profile schema 版本不支持:{d.get('schema')!r}(本版只认 1)")
    nodes = d.get("nodes")
    if not isinstance(nodes, dict):
        raise ProfileError("profile 缺 nodes 段")
    missing = [k for k in _REQUIRED_NODES if not isinstance(nodes.get(k), dict)]
    if missing:
        raise ProfileError(f"profile 缺锚点 {missing}")
    for k, v in nodes.items():
        if not ({"id", "text_any", "desc_any"} & set(v)):
            raise ProfileError(f"锚点 {k} 必须至少给 id / text_any / desc_any 之一")
    acts = d.get("activities") or {}
    if not isinstance(acts, dict) or not acts.get("chat"):
        raise ProfileError("profile 的 activities 段缺 chat(聊天页 Activity 判据)")
    return Profile(version=str(d.get("apk_version") or version), package=str(d.get("package") or "com.tencent.qidian"),
                   splash_activity=str(d.get("splash_activity") or ""), ime=str(d.get("ime") or ""),
                   activities={str(k): str(v) for k, v in acts.items()}, nodes=nodes,
                   markers={str(k): [str(x) for x in (v or [])] for k, v in (d.get("markers") or {}).items()},
                   timeouts={str(k): float(v) for k, v in (d.get("timeouts") or {}).items() if isinstance(v, (int, float))},
                   coord_fallback=d.get("coord_fallback") or {}, verify_input=bool(d.get("verify_input", True)),
                   title_sources=tuple(str(x) for x in (d.get("title_sources") or ("uiautomator", "dumpsys_top"))))


def load_profiles(directory: Any = None) -> dict[str, Profile]:
    """加载目录下全部 ``*.yaml``;**坏文件只记 error 并跳过**(02 §2.2.3:不拒绝启动)。

    ``directory`` 缺省 = 包内资源目录;给字符串/``Path``(测试用)时按目录读。两种入参都只用
    ``iterdir`` / ``name`` / ``read_text`` 这三件 ``Traversable`` 与 ``Path`` 共有的能力。
    """
    out: dict[str, Profile] = {}
    root = profiles_root() if directory is None else (Path(directory) if isinstance(directory, str) else directory)
    try:
        entries = sorted(root.iterdir(), key=lambda e: e.name)
    except (OSError, ModuleNotFoundError) as e:
        log.error("企点 profile 目录不可读 %s:%s", root, e)
        return out
    for entry in entries:
        if not entry.name.endswith(".yaml"):
            continue
        version = entry.name[:-len(".yaml")]
        try:
            out[version] = parse_profile(entry.read_text(encoding="utf-8"), version=version)
        except (OSError, YamlError, ProfileError, ValueError) as e:
            log.error("企点 profile %s 加载失败,已跳过:%s", entry.name, e)
    return out


def pick_profile(profiles: dict[str, Profile], app_version: Optional[str]) -> tuple[Optional[Profile], str]:
    """02 §2.2.3 选择规则。返回 ``(profile, how)``,``how ∈ {exact, fallback, default, none}``。"""
    if app_version and app_version in profiles:
        return profiles[app_version], "exact"
    if app_version:
        want = version_tuple(app_version)
        cands = [p for k, p in profiles.items()
                 if k != "default" and p.version_tuple[:2] == want[:2] and p.version_tuple <= want]
        if cands:
            return max(cands, key=lambda p: p.version_tuple), "fallback"
    d = profiles.get("default")
    return (d, "default") if d is not None else (None, "none")

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# ---------------------------------------------------------------------------- 控件树
@dataclass(frozen=True)
class Node:
    """``uiautomator dump`` 的一个节点;``center`` 即本模块唯一的坐标来源。"""
    rid: str
    text: str
    desc: str
    cls: str
    bounds: tuple[int, int, int, int]
    clickable: bool
    order: int
    parent: Optional[int] = None
    package: str = ""
    has_text: bool = True

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2


def parse_ui_xml(raw: str) -> list[Node]:
    """从 ``uiautomator dump`` 的原始输出里切出 ``<hierarchy>`` 并解析成节点表。

    设备把「UI hierchary dumped to: …」之类的尾巴混在同一股 stdout 里,故先按标签切。
    解析不出 / 没有 ``<hierarchy>`` ⇒ ``ValueError``(调用方按「控件树不可得」处理,不盲点)。
    """
    start = raw.find("<hierarchy")
    end = raw.rfind("</hierarchy>")
    if start < 0 or end < 0:
        raise ValueError("输出里没有 <hierarchy>(uiautomator dump 失败或被动画卡住)")
    root = ET.fromstring(raw[start:end + len("</hierarchy>")])
    out: list[Node] = []
    elements = list(root.iter("node"))
    parents = {child: i for i, el in enumerate(elements) for child in el}
    for i, el in enumerate(elements):
        m = _BOUNDS_RE.match(el.get("bounds", ""))
        if not m:
            continue
        out.append(Node(rid=el.get("resource-id", ""), text=el.get("text", ""), desc=el.get("content-desc", ""),
                        cls=el.get("class", ""), bounds=(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))),
                        clickable=el.get("clickable") == "true", order=i, parent=parents.get(el),
                        package=el.get("package", ""), has_text="text" in el.attrib))
    return out

# ---------------------------------------------------------------------------- 节点查询
def find_node(nodes: list[Node], anchor: dict[str, Any]) -> Optional[Node]:
    """锚点命中:``id`` 全等 或 ``text_any`` 子串命中 或 ``desc_any`` 子串命中(取或)。

    **主 ``id`` 优先于 ``id_any``，两者都优先于文本子串**。同一级里按文档序取第一个。
    2026-10-10 真机(企点 6.9.7)核对:协议弹窗的
    正文 ``dialogText`` 与左键「不同意」在文档序上都排在右键「同意」之前、且都含子串「同意」,若按文档序
    混排取第一个,``agree_button`` 会命中正文或「不同意」⇒ 点不掉协议、登录界面永远准备不好(UI_UNEXPECTED)。
    """
    primary = str(anchor["id"]) if anchor.get("id") else ""
    alternates = [str(x) for x in (anchor.get("id_any") or []) if x and str(x) != primary]
    texts = [str(t) for t in (anchor.get("text_any") or [])]
    descs = [str(t) for t in (anchor.get("desc_any") or [])]
    if primary and (chosen := next((n for n in nodes if n.rid == primary), None)) is not None:
        return chosen
    if alternates and (chosen := next((n for n in nodes if n.rid in alternates), None)) is not None:
        return chosen
    return next((n for n in nodes if any(t in n.text for t in texts)
                 or any(t in n.desc for t in descs)), None)


def attr_normalize(s: str) -> str:
    """XML 属性值规范化(XML 1.0 §3.3.3):``\r\n`` / ``\r`` / ``\n`` / ``\t`` 一律成一个空格。

    输入框回读走的是 ``uiautomator dump`` 的 ``text=`` **属性**,解析器必然对它做这一步 ⇒ 含换行的文本
    回读出来永远是空格。比对时对期望值做同样的规范化,**其余字符仍逐字比**(这是对齐 XML 规范,不是放松判据)。
    """
    return s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")


def search_key(native_id: str) -> str:
    """搜索/校验用的原生标识:群 ``g_<群号>`` 取群号,单聊即对端 uin(06 §2.9.5 R6-21)。"""
    return native_id[2:] if native_id.startswith("g_") else native_id
