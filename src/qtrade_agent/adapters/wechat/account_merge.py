from __future__ import annotations
from typing import Any, Optional

class WechatAccountMerge:
    def _backfill_or_merge(self, aid: str, wxid: str, nickname: Optional[Any]) -> str:
        """05 §2.4.2.1 第 3 步:按 wxid 命中判定 —— a) 新 wxid ⇒ 回填;b) 命中老档案 ⇒ 合并到老 id(临时行软删、永不复用)。

        幂等:先查 `wxid` 再回填/合并,重复进入不产生第二条墓碑。"""
        now = self._clock()
        row = self._store.get_account_full(aid) or {}
        if row.get("merged_into"):
            return str(row["merged_into"])
        if row.get("wxid") == wxid:
            return aid
        old = self._store.con.execute(
            "SELECT id FROM accounts WHERE wxid=? AND deleted_ms IS NULL AND merged_into IS NULL AND id<>?", (wxid, aid)).fetchone()
        if old is None:
            with self._store._tx() as c:              # handoff:建议收进 store.wechat_backfill_wxid()(与 02 §2.6 规范 SQL 同形)
                c.execute("UPDATE accounts SET wxid=?, self_uid=?, updated_ms=? WHERE id=?", (wxid, wxid, now, aid))
            if nickname:
                self._store.con.execute("UPDATE accounts SET self_nick=?, updated_ms=? WHERE id=?", (str(nickname), now, aid))
            return aid
        return self._merge_into(aid, str(old["id"]), wxid, now)

    def _adopt_winagent_id(self, aid: str, wxid: str, winagent_id: str) -> str:
        """bind 409 分支:`accounts` 无此 id 时按该 id **重建**一行(`state='created'`、`wxid` 已填),再把临时行合并过去。"""
        now = self._clock()
        template = None
        if self._store.get_account_full(winagent_id) is None:
            row = self._store.get_account_full(aid) or {}
            template = {"label": row.get("label") or winagent_id, "quota_mb": row.get("quota_mb") or 1536}
        return self._merge_into(aid, winagent_id, wxid, now, create_template=template)

    def _merge_into(self, temp_id: str, old_id: str, wxid: str, now: int,
                    create_template: Optional[dict[str, Any]] = None) -> str:
        """合并墓碑:临时行 `merged_into=<老 id>` + `deleted_ms`(软删、`account_id` 永不复用),槽位 `pending` 改指老 id。

        ⚠️ 语句顺序不可调,被两条库约束夹住:① ``ux_accounts_wxid`` 是「未软删且未合并」的部分唯一索引 ⇒
        **必须先给临时行落 `deleted_ms`** 才能把同一个 `wxid` 落到老行/重建行上;② ``merged_into REFERENCES accounts(id)``
        ⇒ **老行必须已经存在** 才能写 `merged_into`。故顺序 = 软删临时行 → 重建老行(如缺)→ 写墓碑指针 → 回填老行 → 槽位改指。
        该事务已收进 ``store.wechat_merge_account``(语句顺序同上),本处只转调并补审计。"""
        self._store.wechat_merge_account(temp_id, old_id, wxid, create_template=create_template, now_ms=now)
        self._store.insert_audit(kind="system", transport="system", actor="system:wechat_login", action="account.wechat_merge",
                                 account_id=old_id, result_code="OK", detail={"merged_from": temp_id, "wxid": wxid}, now_ms=now)
        return old_id
