from __future__ import annotations


class ContainerChecks:
    # ------------------------------------------------------------------ H04
    async def check_containers(self) -> None:
        from . import healthloop as health
        now = self._clock()
        backoff = list(self.cfg.health.container_restart_backoff_s)
        for row in self._watched():
            aid = row["id"]
            subject = f"account:{aid}"
            if self._accounts.busy(aid) or self._accounts.qq_login_pending(aid):
                continue                                             # 启动/停止/扫码收尾进行中不判，避免拆容器的空档被写成「容器不存在」
            info = await self._runtime.inspect(row, fresh=True)
            self.last["H04"][aid] = {"running": info.running, "checked_ms": now}
            if info.exists and info.running:
                if self._alerts.is_firing(health.H04_CONTAINER_EXITED, subject):
                    self._alerts.resolve(health.H04_CONTAINER_EXITED, subject=subject, account_id=aid)
                continue
            # 本应 running 的容器退出 / 不存在
            st = self.restart.setdefault(aid, health.RestartState(window_start_ms=now))
            if now - st.window_start_ms >= 3600_000:                 # restart_count 每小时清零(02 §5)
                st.count, st.window_start_ms, st.exhausted, st.next_ms = 0, now, False, None
                self._alerts.resolve(health.AUTO_RESTART_EXHAUSTED, subject=subject, account_id=aid)
            if row["state"] != "error":
                self._accounts.transition(aid, "error", state_code="CONTAINER_EXIT",
                                          state_reason=f"容器退出 exit code {info.exit_code}" if info.exists else "容器不存在")
            if info.oom_killed:
                self._alerts.firing(health.CONTAINER_OOM_KILLED, subject=subject, account_id=aid,
                                    evidence={"memory_max_mb": row.get("mem_limit_mb"), "exit_code": info.exit_code}, hint_actions=["open_acct_detail"])
            self._alerts.firing(health.H04_CONTAINER_EXITED, subject=subject, account_id=aid,
                                evidence={"exit_code": info.exit_code, "oom_killed": info.oom_killed, "restart_count": st.count,
                                          "exhausted": st.exhausted, "next_restart_ms": st.next_ms})
            if st.count >= self.cfg.health.container_restart_max:
                if not st.exhausted:
                    st.exhausted = True
                    health.log.error("账号 %s 容器反复退出,已达 %d 次上限,停止自动重启", aid, st.count)
                    self._alerts.firing(health.H04_CONTAINER_EXITED, subject=subject, account_id=aid,
                                        evidence={"exit_code": info.exit_code, "oom_killed": info.oom_killed, "restart_count": st.count, "exhausted": True})
                # 02 §3.7 / §5:超限停止自愈并推独立码 AUTO_RESTART_EXHAUSTED(crit);每小时清零时 resolved(R6-57 ②)
                self._alerts.firing(health.AUTO_RESTART_EXHAUSTED, subject=subject, account_id=aid, hint_actions=["open_acct_detail"],
                                    evidence={"restart_count": st.count, "max": self.cfg.health.container_restart_max,
                                              "window_start_at": health.iso8601(st.window_start_ms), "exit_code": info.exit_code})
                continue                                             # 超限:停止自愈
            if st.next_ms is None:
                st.next_ms = now + backoff[min(st.count, len(backoff) - 1)] * 1000
            if now >= st.next_ms:
                st.count += 1
                st.history.append(now)
                st.next_ms = None
                try:
                    await self._accounts.start(aid, actor="system:health")
                except Exception as e:                                # 预算/状态不满足:下轮再看
                    health.log.warning("H04 自动重拉 %s 未受理: %s", aid, e)

    # ------------------------------------------------------------------ H05(稳态)
    async def check_boot(self) -> None:
        from . import healthloop as health
        now = self._clock()
        for row in self._watched(("running", "degraded")):
            if row["channel"] != "qidian" or self._accounts.busy(row["id"]):
                continue
            aid, subject = row["id"], f"account:{row['id']}"
            v = (await self._runtime._adb.shell(self._serial(row), "getprop sys.boot_completed")).strip()
            self.last["H05"][aid] = {"boot_completed": v, "checked_ms": now}
            if v == "1":
                self._alerts.resolve(health.H05_BOOT_INCOMPLETE, subject=subject, account_id=aid)
            else:
                self._alerts.firing(health.H05_BOOT_INCOMPLETE, subject=subject, account_id=aid, evidence={"boot_completed": v, "phase": "steady"})
