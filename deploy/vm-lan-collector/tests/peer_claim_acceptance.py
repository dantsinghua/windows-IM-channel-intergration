"""Run the consumer's actual account_claims and InstitutionCodec in a distinct interpreter."""
import base64
import json
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import UUID

sys.path.insert(0, sys.argv[1])
from relay.file_gateway import GatewayAuth
from relay.gateway_paths import InstitutionKeys
from relay.institution_codec import InstitutionCodec
from server import account_claims

v = json.load(sys.stdin)
req, wb, uid = v["claim"], v["workbench"], v["uid"]
owner, consumer = req["holder_id"], req["consumer_id"]
keys = InstitutionKeys.from_auth(GatewayAuth(v["isolated_key"], v["isolated_sm4"].encode()))
codec = InstitutionCodec(keys.binding(wb, uid, owner), keys.owner_id)

def payload(key):
    data = codec.unpack(base64.b64decode(v[key]))
    assert data["kind"] == "manifest" and data["workbench_id"] == wb and data["account_uid"] == uid
    return data["payload"]

prefs = dict(context_id=req["context_id"], context_version=req["context_version"], context_ready=False)
with patch.object(account_claims.uuid, "uuid4", side_effect=[UUID(req["request_id"]), UUID(req["renewal_challenge"])]):
    pending, actual = account_claims.begin_claim(prefs, consumer, owner, wb, uid, {"state":"free", "generation":0})
assert actual == req
def apply(state, p):
    return account_claims.accept_claim(state, consumer, owner, wb, uid, p)
held = apply(pending, payload("first"))
assert held["account_claim"]["state"] == "held" and held["context_ready"] is False
replayed = apply(held, payload("second"))
if v["baseline"]:
    assert replayed["account_claim"]["state"] == "conflict" and replayed["account_claim"]["reason"] == "ACCOUNT_OFFLINE"
    assert apply(replayed, payload("first")) == replayed
else:
    assert replayed == held and replayed["context_ready"] is False
    assert apply(pending, payload("second")) == held
    invalid = dict(payload("second"), renewal_challenge="f" * 32)
    assert apply(pending, invalid) == pending
print(json.dumps({"consumer":"account_claims.accept_claim", "state":replayed["account_claim"]["state"],
                  "context_ready":replayed["context_ready"], "module":str(Path(account_claims.__file__).resolve())}))
