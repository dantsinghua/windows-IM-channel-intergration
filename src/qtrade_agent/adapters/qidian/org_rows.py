"""Project department, person and membership rows into a catalog."""
from __future__ import annotations

from typing import Any

def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").strip()
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()

def _parent(value: Any) -> str:
    text = _text(value)
    return "" if text == "0" else text

def _order(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0

def _row(item: Any, *indexes: int) -> tuple[Any, ...]:
    return tuple(item[i] if i < len(item) else None for i in indexes)

def project_org(departments, people, memberships, edges):
    order_by_dept: dict[str, int] = {}
    for edge in edges or ():
        did, sort_order = _row(edge, 0, 1)
        dept_id = _text(did)
        if dept_id and dept_id not in order_by_dept:
            order_by_dept[dept_id] = _order(sort_order)

    dept_rows = []
    for item in departments:
        uid, pid, name = _row(item, 0, 1, 2)
        dept_id = _text(uid)
        if dept_id not in ("", "0"):
            dept_rows.append({"id": dept_id, "parent_id": _parent(pid),
                              "name": _text(name), "order": order_by_dept.get(dept_id, 0)})

    directory = {}
    for item in people:
        uid, name, account = _row(item, 0, 1, 2)
        uin = _text(uid)
        if uin:
            directory[uin] = _text(name), _text(account)

    def member(uin, department_id, order):
        name, account = directory.get(uin, ("", ""))
        return {"uin": uin, "name": name, "account": account, "department_id": department_id, "order": order}

    member_rows = []
    seen = set()
    for item in memberships:
        did, mid, sort_order = _row(item, 0, 1, 2)
        uin, dept_id = _text(mid), _parent(did)
        if uin:
            member_rows.append(member(uin, dept_id, _order(sort_order)))
            seen.add(uin)
    member_rows.extend(member(uin, "", 0) for uin in directory if uin not in seen)
    return {"departments": dept_rows, "members": member_rows}
