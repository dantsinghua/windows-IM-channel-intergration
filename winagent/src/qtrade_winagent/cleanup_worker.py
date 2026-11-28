class CleanupWorker:
    def start(self):
        from . import cleanup
        if self._worker is None or self._worker.done():
            self._closing = False
            def recover(tickets):
                for ticket in tickets.values():
                    if ticket["state"] == "RUNNING":
                        ticket.update(state="PENDING", last_error="restart_outcome_unknown",
                                      revision=ticket["revision"] + 1)
            self._change(recover)
            self._worker = cleanup.asyncio.create_task(self._run(), name="wechat-cleanup-worker")

    async def close(self):
        from . import cleanup
        self._closing = True
        self._wake.set()
        if self._worker is not None:
            await cleanup.asyncio.shield(self._worker)

    async def _run(self):
        from . import cleanup
        while not self._closing:
            self._wake.clear()
            try:
                ticket = self._change(self._claim)
                if ticket is None:
                    try:
                        await cleanup.asyncio.wait_for(self._wake.wait(), .25)
                    except cleanup.asyncio.TimeoutError:
                        pass
                    continue
                work = cleanup.asyncio.create_task(cleanup.asyncio.to_thread(self._execute, ticket))
                while not work.done():
                    try:
                        await cleanup.asyncio.shield(work)
                    except cleanup.asyncio.CancelledError:
                        self._closing = True
                    except Exception:
                        break
                try:
                    done, reason = work.result()
                except Exception as exc:
                    done, reason = False, type(exc).__name__
                def finish(tickets):
                    current = tickets[ticket["ticket_id"]]
                    if current["revision"] != ticket["revision"] or current["state"] != "RUNNING":
                        raise cleanup.reject("cleanup_result_conflict")
                    now = self.clock()
                    state = "DONE" if done else "PENDING"
                    if not done and (reason == "identity_conflict" or current["attempts"] >= 6 or now >= current["expires_ms"]):
                        state = "NEEDS_REVIEW"
                    current.update(state=state, last_error=reason, revision=current["revision"] + 1,
                                   exit_observed_ms=now if done else None)
                    current["receipt_revision"] = current["revision"]
                    if state == "PENDING":
                        current["next_attempt_ms"] = current["cancel_requested_ms"] + cleanup.RETRY_MS[current["attempts"]]
                self._change(finish)
            except Exception:
                # No durable transition means no new native action. Retain the
                # ledger (including RUNNING if result commit failed) for review.
                await cleanup.asyncio.sleep(.25)

    def _claim(self, tickets):
        now = self.clock()
        for ticket in tickets.values():
            if ticket["state"] != "PENDING":
                continue
            if now >= ticket["expires_ms"] or ticket["attempts"] >= 6:
                ticket.update(state="NEEDS_REVIEW", last_error="authorization_exhausted",
                              revision=ticket["revision"] + 1)
                continue
            if now < ticket["next_attempt_ms"]:
                continue
            ticket.update(state="RUNNING", attempts=ticket["attempts"] + 1,
                          revision=ticket["revision"] + 1)
            return dict(ticket)
        return None
