from __future__ import annotations
import copy
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

from .routes import MailRoute


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def route_snapshot(route):
    outbound = asdict(route.outbound)
    outbound.pop('secret_ref', None)
    return dict(id=route.id, channel=route.channel, account_id=route.account_id,
                enabled=route.enabled, outbound=outbound, template_id=route.outbound_template_id)


@dataclass(frozen=True)
class DeliveryPlan:
    cfg: Any
    routes: tuple
    targets: tuple
    templates: tuple
    messages_days: int = 30
    media_days: int = 7
    late_after_s: int = 120


def _delivery_snapshot(c):
    routes = tuple(route_snapshot(MailRoute.from_row(dict(r))) for r in c.execute('SELECT * FROM mail_routes ORDER BY id'))
    targets = tuple(dict(r) for r in c.execute(
        'SELECT id,events_json,accounts_json FROM webhooks WHERE enabled=1 ORDER BY id'))
    templates = tuple(dict(r) for r in c.execute('SELECT * FROM mail_templates ORDER BY id'))
    return routes, targets, templates


def plan_for(store, *, late_after_s=120):
    routes, targets, templates = _delivery_snapshot(store.con)
    return DeliveryPlan(copy.deepcopy(getattr(store, 'delivery_config', None)), routes, targets, templates,
                        getattr(store, 'delivery_messages_days', 30),
                        getattr(store, 'delivery_media_days', 7), late_after_s)


def verify_plan(c, plan):
    if _delivery_snapshot(c) != (plan.routes, plan.targets, plan.templates):
        raise ValueError('delivery_configuration_changed')


def capture_enabled(store, c, account_id, session_id):
    account = c.execute('SELECT capture_text FROM accounts WHERE id=?', (account_id,)).fetchone()
    session = c.execute('SELECT capture_text FROM sessions WHERE id=?', (session_id,)).fetchone()
    for row in (session, account):
        if row is not None and row[0] is not None:
            return bool(row[0])
    return store.capture_text


def message_fact(store, c, mid, plan):
    from ..events import message_payload
    from ..models import Message, Session
    row = dict(c.execute('SELECT * FROM messages WHERE id=?', (mid,)).fetchone())
    session = dict(c.execute('SELECT * FROM sessions WHERE id=?', (row['session_id'],)).fetchone())
    account = dict(c.execute('SELECT * FROM accounts WHERE id=?', (row['account_id'],)).fetchone())
    capture = capture_enabled(store, c, row['account_id'], row['session_id'])
    reply = json.loads(row['reply_json']) if row.get('reply_json') else None
    if not capture and reply:
        reply['text'] = None
    msg = Message(account_id=row['account_id'], channel=row['channel'],
        session=Session(row['account_id'], session['native_id'], session['kind'], name=session['name']),
        dir=row['dir'], type=row['type'], text=row['text'] if capture else None, ts_ms=row['ts_ms'],
        source=row['source'], id=mid, ext_msg_id=row['ext_msg_id'], state=row['state'],
        media=json.loads(row['media_json'] or '[]'), reply=reply, sender_id=row['sender_id'],
        sender_name=row['sender_name'], self=bool(row['is_self']), revoked=bool(row['revoked']),
        received_ms=row['received_ms'], fingerprint=row['fingerprint'])
    origin = 'rpa' if row['trace_id'] else 'external'
    private_origin = None
    if row['dir'] == 'out' and row['channel'] == 'qidian' and row['ext_msg_id']:
        private_origin = store.qidian_event_origin(c, row['account_id'], row['session_id'], row['identity_epoch'],
                                                  row['ext_msg_id'])
    if private_origin:
        origin = private_origin
    elif row['dir'] == 'out' and origin == 'external' and row['channel'] in ('qidian', 'wechat'):
        from ..text import norm
        text = norm(row['text'])
        if text:
            others = c.execute("SELECT text FROM messages WHERE account_id=? AND session_id=? AND identity_epoch=? "
                               "AND dir='out' AND trace_id IS NOT NULL AND ABS(ts_ms-?)<=? "
                               "AND NOT EXISTS(SELECT 1 FROM commands WHERE commands.trace_id=messages.trace_id "
                               "AND origin_actor GLOB 'xunjia-v22-qidian-private/1/*')",
                               (row['account_id'], row['session_id'], row['identity_epoch'], row['ts_ms'], store.out_merge_window_ms))
            if any(norm(r[0]) == text for r in others):
                origin = 'rpa'
    payload = message_payload(msg, late_after_s=plan.late_after_s, origin=origin)
    if row['confirmed_by']:
        payload.update(confirmed_by=row['confirmed_by'], confirmed_ms=row['confirmed_ms'],
                       trace_id=row['trace_id'], text_len=row['text_len'])
    payload.update(native_account_uid=account['self_uid'], identity_epoch=row['identity_epoch'])
    return row, session, account, payload, capture


def media_facts(c, items):
    facts = []
    for index, item in enumerate(items):
        if item.get('state') != 'ready' or not item.get('media_id'):
            continue
        row = c.execute('SELECT * FROM media WHERE id=?', (item['media_id'],)).fetchone()
        if row is None or row['status'] != 'ready':
            continue
        origin = {}
        if row['origin_json']:
            try:
                parsed = json.loads(row['origin_json'])
                if isinstance(parsed, dict):
                    origin = parsed
            except (TypeError, ValueError):
                origin = {}
        quality = item.get('quality') or origin.get('quality')
        fact = dict(index=index, native_ref={k: item[k] for k in ('ref','file','url','wa_path') if item.get(k)},
                    sha256=row['sha256'], size=row['size'], mime=row['mime'], media_id=row['id'])
        if quality in ('original', 'hd', 'thumb'):
            fact['quality'] = quality
        facts.append(fact)
    return facts


def media_version(facts):
    return digest([{k: v for k, v in f.items() if k not in ('media_id', 'quality')} for f in facts])


def _template(c, cfg, route):
    snapshot = asdict(cfg.template_out)
    version = cfg.template_version
    if route.outbound_template_id is not None:
        row = c.execute('SELECT * FROM mail_templates WHERE id=?', (route.outbound_template_id,)).fetchone()
        if row is None:
            raise ValueError('delivery_template_missing')
        data = dict(row)
        if data['kind'] != 'outbound':
            raise ValueError('delivery_template_kind')
        for key in snapshot:
            if key in data and data[key] is not None:
                snapshot[key] = data[key]
        if data.get('body_fields_json'):
            snapshot['body_fields'] = json.loads(data['body_fields_json'])
        version = data.get('version') or version
    return snapshot, str(version)
