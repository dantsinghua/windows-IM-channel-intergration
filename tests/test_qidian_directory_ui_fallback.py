"""界面定位表降级时，组织同步仍须通过账号与设备核验。"""
from types import SimpleNamespace

import pytest

from qtrade_agent.app import AgentApp
from qtrade_agent.adapters.qidian import org


def _source(rows):
    account = rows[0]
    source = SimpleNamespace(
        adb="adb", serial=account["adb_serial"], server_port=16000,
        path=f"/data/data/com.tencent.qidian/databases/{account['self_uid']}.db",
        _shell=None, exists=lambda: True, list_contact_source_rows=lambda: [],
    )
    app = AgentApp.__new__(AgentApp)
    app.store = SimpleNamespace(
        get_account_full=lambda account_id: account,
        list_accounts=lambda **filters: rows,
    )
    app._maindb_factory = lambda uid, current: source
    app._data_dir = "/isolated"
    return app


def _account():
    return {
        "id": "qd01", "channel": "qidian", "self_uid": "701001", "seq": 1,
        "state": "degraded", "state_code": "UI_UNEXPECTED", "enabled": True,
        "adb_serial": "127.0.0.1:16001", "container_id": "first",
    }


def test_verified_ui_fallback_can_read_without_changing_account_state(monkeypatch):
    account = _account()
    app = _source([account])

    def read(source, uid, config, **kwargs):
        assert source.org_identity_check() == source.org_source_identity
        assert source.org_source_identity[:3] == ("qd01", uid, account["adb_serial"])
        return {"org_state": "ready", "org": {"departments": [], "members": [{"uin": "801"}]}}

    monkeypatch.setattr(org, "read_account_org", read)
    book = app._xunjia_v22_contacts(account)
    assert book["org_state"] == "ready" and len(book["org"]["members"]) == 1
    assert (account["state"], account["state_code"]) == ("degraded", "UI_UNEXPECTED")


@pytest.mark.parametrize("state,code", [("stopped", "UI_UNEXPECTED"), ("degraded", "ACCOUNT_OFFLINE"), ("error", None)])
def test_other_unavailable_states_stay_closed(state, code):
    account = dict(_account(), state=state, state_code=code)
    with pytest.raises(RuntimeError, match="collector_contacts_account_not_running"):
        _source([account])._xunjia_v22_contacts(account)


def test_fallback_does_not_accept_ambiguous_or_disabled_identity():
    account = _account()
    with pytest.raises(org.OrgReadError, match="ORG_ACCOUNT_SOURCE_CONFLICT"):
        _source([account, dict(account, id="qd02")])._xunjia_v22_contacts(account)
    account["enabled"] = False
    with pytest.raises(org.OrgReadError, match="ORG_ACCOUNT_SOURCE_CHANGED"):
        _source([account])._xunjia_v22_contacts(account)
