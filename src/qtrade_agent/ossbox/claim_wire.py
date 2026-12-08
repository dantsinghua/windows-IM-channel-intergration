"""Address selection replies to the requesting consumer on the existing file gateway."""
import base64
import hashlib

def claim_reply_path(institution_id, workbench, channel, uid, consumer_id):
    from relay.protocol import canonical

    identity = ["qtrade-account-claim-result-v1", institution_id, workbench, channel, uid, consumer_id]
    suffix = base64.b32encode(hashlib.sha256(canonical(identity)).digest()).decode("ascii")
    return "xc" + suffix[:18].lower()


def publish_claim_result(publisher, *, channel, uid, payload):
    path = claim_reply_path(publisher.keys.institution_id, publisher.workbench, channel, uid, payload["consumer_id"])
    return publisher.publish("manifest", uid, "account_claim_result", path, payload, channel=channel)
