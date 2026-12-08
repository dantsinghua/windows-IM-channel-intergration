"""同库消息投递义务；事务内仅 SQL 与纯数据转换，附件读取在事务外。"""

import hashlib
import json
import os

from ..retention import effective_message_days
from ..store.rows import insert_record
from .config import OutboundTemplateConfig
from .delivery_plan import (
    encoded, digest, route_snapshot, DeliveryPlan, _delivery_snapshot, plan_for, verify_plan,
    message_fact, media_facts, media_version, _template, capture_enabled,
)
from .headers import join_addrs, recipients_of
from .routes import MailRoute, RouteTable
from .templates import render_message_mail, validate_template

DAY = 86400_000
IDENTITY = ('account_id', 'native_uid', 'identity_epoch', 'channel', 'native_session_id', 'native_key')


def obligation_in_tx(store, c, mid, plan, now, *, original=False, fact=None):
    if plan.cfg is None:
        return
    if fact is None:
        fact = message_fact(store, c, mid, plan)
    row, session, account, payload, capture = fact
    if row['identity_epoch'] != store._identity_epoch(row['account_id']):
        return
    if row['dir'] == 'out' and row['state'] != 'DELIVERED':
        return
    uid = account['self_uid']
    if not uid or not row['ext_msg_id']:
        raise ValueError('delivery_native_identity_required')
    identity = [row['account_id'], uid, row['identity_epoch'], row['channel'], session['native_id'], row['ext_msg_id']]
    notice = digest(identity)
    existing = c.execute('SELECT * FROM mail_delivery_obligation WHERE notice_key=? ORDER BY id', (notice,)).fetchall()
    for previous in existing:
        if [previous[k] for k in IDENTITY] != identity:
            raise ValueError('delivery_notice_identity_conflict')
    if original and not any(p['version_kind'] == 'initial' for p in existing):
        return  # Media readiness is not authority to replay pre-migration history.
    if original and (row['revoked'] or any(p['version_kind'] == 'revoke' for p in existing)
                     or any(p['version_kind'] == 'initial' and p['state'] in ('SUPPRESSED','EXPIRED') for p in existing)):
        return
    media = media_facts(c, payload['media']) if not row['revoked'] else []
    kind = 'original' if original else ('revoke' if row['revoked'] else 'initial')
    if original:
        if not media:
            return
        if any(media_version(json.loads(p['media_json'])) == media_version(media)
               for p in existing if p['version_kind'] in ('initial', 'original') and p['media_json'] != '[]'):
            return
    version = 'original:' + media_version(media) if original else kind + ':1'
    if any(p['version_key'] == version for p in existing):
        return
    days = effective_message_days(plan.messages_days, account.get('retention_days'),
                                  session.get('retention_days'), store.retention_critical_cap)
    expires = row['ts_ms'] + days * DAY
    if existing:
        expires = min(expires, *(p['expires_ms'] for p in existing))
    if original:
        for fact in media:
            m = c.execute('SELECT ready_ms FROM media WHERE id=?', (fact['media_id'],)).fetchone()
            expires = min(expires, m[0] + plan.media_days * DAY)
    cfg = plan.cfg
    routes = RouteTable.from_rows([dict(r) for r in c.execute('SELECT * FROM mail_routes ORDER BY id')])
    route = routes.lookup(row['channel'], row['account_id'])
    reason = None
    if not cfg.enabled or not cfg.outbound.enabled:
        reason = 'mail_disabled'
    elif row['channel'] not in cfg.outbound.enabled_channels:
        reason = 'disabled_channel'
    elif cfg.outbound.only_groups and session['kind'] != 'group':
        reason = 'only_groups'
    elif not cfg.outbound.include_self and row['is_self']:
        reason = 'include_self'
    elif route is None or not route.outbound.enabled:
        reason = 'no_route'
    snap = tpl = None
    template_version = None
    if route is not None:
        to, cc = recipients_of(route, session_id=row['session_id'])
        if not to:
            reason = 'no_route'
        snap = route_snapshot(route)
        snap.update(to=to, cc=cc)
        try:
            tpl, template_version = _template(c, cfg, route)
        except ValueError:
            reason = 'template_invalid'
    state = 'SUPPRESSED' if reason else 'PENDING'
    if reason == 'template_invalid':
        state = 'BLOCKED'
    if now >= expires:
        state, reason = 'EXPIRED', 'source_expired'
    # Only the sanitized, flat presentation facts are retained; no raw native payload.
    day_start = ((now + 8 * 3600_000) // DAY) * DAY - 8 * 3600_000
    day_seq = 1 + c.execute("SELECT COUNT(*) FROM mail_delivery_obligation WHERE account_id=? AND native_session_id=? "
                            "AND first_seen_ms>=? AND first_seen_ms<? AND state NOT IN ('SUPPRESSED','EXPIRED')",
                            (row['account_id'], session['native_id'], day_start, day_start+DAY)).fetchone()[0]
    image_kind = ''
    if row['type'] == 'image' and not row['revoked']:
        if media:
            qualities = [f.get('quality') for f in media if f.get('quality')]
            if 'thumb' in qualities:
                image_kind = '缩略图'
            elif qualities and all(q == 'hd' for q in qualities):
                image_kind = '高清图'
            else:
                image_kind = '原图'
        elif not (payload.get('text') or '').strip():
            image_kind = '缩略图'
    ctx = dict(account_id=row['account_id'], account_name=account.get('self_nick') or row['account_id'],
        channel=row['channel'], session_id=row['session_id'], session_name=session['name'], sender_kind=session['kind'],
        sender_id=row['sender_id'], sender_name=row['sender_name'], ts=payload['ts'], ts_cn=payload['ts'],
        msg_type='image' if row['type']=='image' else 'text', msg_type_cn=row['type'], text=payload['text'], summary=(payload['text'] or '')[:80],
        message_id=mid, ext_msg_id=row['ext_msg_id'], fingerprint=row['fingerprint'],
        media_count=len(payload['media']), attachments='、'.join('attachment-'+str(f['index']+1) for f in media),
        image_kind=image_kind,
        seq=1, seq_total=1, day_seq=day_seq, dir=row['dir'], revoked='是' if row['revoked'] else '否',
        capture_text='开' if capture else '关', template_version=template_version)
    values = dict(zip(IDENTITY, identity))
    values.update(notice_key=notice, version_kind=kind, version_key=version, local_message_id=mid,
        ext_msg_id=row['ext_msg_id'], facts_json=encoded(ctx) if state != 'EXPIRED' else '{}',
        media_json=encoded(media) if state != 'EXPIRED' else '[]', route_id=route.id if route else None,
        route_revision=digest(snap) if snap else None, route_snapshot_json=encoded(snap) if snap else None,
        template_id=route.outbound_template_id if route else None, template_version=template_version,
        template_snapshot_json=encoded(tpl) if tpl else None, source_ts_ms=row['ts_ms'], first_seen_ms=now,
        expires_ms=expires, evidence_expires_ms=row['ts_ms'] + 30 * DAY, state=state, reason=reason, updated_ms=now)
    insert_record(c, "mail_delivery_obligation", values)
    if reason == 'no_route':
        store._insert_audit(c, kind='system', transport='system', actor='system:mail', action='mail.delivery.suppressed',
                           account_id=row['account_id'], trace_id=None, result_code='MAIL_ROUTE_UNRESOLVED',
                           detail={'notice_key':notice, 'reason':reason}, now=now)
    if kind == 'revoke':
        c.execute("UPDATE mail_delivery_obligation SET state='SUPPRESSED',reason='revoked',row_revision=row_revision+1,updated_ms=? "
                  "WHERE notice_key=? AND version_kind<>'revoke' AND state IN ('PENDING','WAIT_MEDIA','BLOCKED')", (now, notice))
        c.execute("UPDATE mail_outbox SET status='DISCARDED',last_error='revoked' WHERE status IN ('QUEUED','RETRY') "
                  "AND id IN (SELECT outbox_id FROM mail_delivery_obligation WHERE notice_key=? AND version_kind<>'revoke')", (notice,))


def effective_expiry(store, c, ob):
    account = c.execute('SELECT retention_days FROM accounts WHERE id=?', (ob['account_id'],)).fetchone()
    session = c.execute('SELECT retention_days FROM sessions WHERE account_id=? AND native_id=? AND identity_epoch=?',
                        (ob['account_id'], ob['native_session_id'], ob['identity_epoch'])).fetchone()
    days = effective_message_days(getattr(store, 'delivery_messages_days', 30),
                                  account[0] if account else None, session[0] if session else None,
                                  store.retention_critical_cap)
    return min(ob['expires_ms'], ob['source_ts_ms'] + days * DAY)


def current_obligation(c, snapshot, states=None):
    row = c.execute("SELECT * FROM mail_delivery_obligation WHERE id=?", (snapshot["id"],)).fetchone()
    if row is None or row["row_revision"] != snapshot["row_revision"]:
        return None
    if states is not None and row["state"] not in states:
        return None
    return dict(row)


def shorten_expiry_in_tx(store, c, ob, now):
    expires = effective_expiry(store, c, ob)
    if expires < ob['expires_ms']:
        c.execute('UPDATE mail_delivery_obligation SET expires_ms=?,row_revision=row_revision+1,updated_ms=? WHERE id=?',
                  (expires, now, ob['id']))
        ob.update(expires_ms=expires, row_revision=ob['row_revision'] + 1, updated_ms=now)


def validate_obligation(store, c, ob, cfg, now):
    if now >= effective_expiry(store, c, ob):
        return 'EXPIRED', 'source_expired'
    account = c.execute('SELECT self_uid FROM accounts WHERE id=?', (ob['account_id'],)).fetchone()
    if account is None or account[0] != ob['native_uid']:
        return 'BLOCKED', 'native_identity_changed'
    identity = c.execute("SELECT value_json FROM settings WHERE key=?", ('relay.identity.' + ob['account_id'],)).fetchone()
    if (json.loads(identity[0]).get('epoch', 0) if identity else 0) != ob['identity_epoch']:
        return 'BLOCKED', 'native_identity_changed'
    if not cfg.enabled or not cfg.outbound.enabled or ob['channel'] not in cfg.outbound.enabled_channels:
        return 'BLOCKED', 'mail_policy_changed'
    row = c.execute('SELECT revoked,identity_epoch FROM messages WHERE id=?', (ob['local_message_id'],)).fetchone()
    if row and row['identity_epoch'] != ob['identity_epoch']:
        return 'BLOCKED', 'native_identity_changed'
    revoked = c.execute("SELECT 1 FROM mail_delivery_obligation WHERE notice_key=? AND version_kind='revoke'", (ob['notice_key'],)).fetchone()
    if ob['version_kind'] != 'revoke' and ((row and row['revoked']) or revoked):
        return 'SUPPRESSED', 'revoked'
    for fact in json.loads(ob['media_json']):
        media = c.execute('SELECT status,sha256,size,mime FROM media WHERE id=?', (fact['media_id'],)).fetchone()
        if media is None or media['status'] != 'ready':
            return ('EXPIRED', 'media_expired') if media and media['status'] == 'expired' else ('WAIT_MEDIA', 'media_unavailable')
        if any(media[k] != fact[k] for k in ('sha256', 'size', 'mime')):
            return 'BLOCKED', 'media_fingerprint_conflict'
    r = c.execute('SELECT * FROM mail_routes WHERE id=?', (ob['route_id'],)).fetchone()
    if r is None:
        return 'BLOCKED', 'route_missing'
    route = MailRoute.from_row(dict(r))
    snap = route_snapshot(route)
    frozen = json.loads(ob['route_snapshot_json'])
    to, cc = recipients_of(route, session_id=json.loads(ob['facts_json']).get('session_id'))
    snap.update(to=to, cc=cc)
    if not route.enabled or not route.outbound.enabled or snap != frozen:
        return 'BLOCKED', 'route_changed'
    try:
        tpl, version = _template(c, cfg, route)
    except ValueError:
        return 'BLOCKED', 'template_missing'
    if encoded(tpl) != ob['template_snapshot_json'] or version != ob['template_version']:
        return 'BLOCKED', 'template_changed'
    return None


def transition(c, ob, state, reason, now, cfg):
    attempts = ob['attempts'] + (state == 'WAIT_MEDIA')
    if state == 'WAIT_MEDIA' and attempts >= cfg.outbound.max_attempts:
        state, reason = 'FAILED', 'media_attempts_exhausted'
    delay = cfg.outbound.backoff_s[min(max(attempts-1, 0), len(cfg.outbound.backoff_s)-1)] * 1000
    if state == 'WAIT_MEDIA' and ob['outbox_id'] is not None:
        # Already materialized: retry the same frozen outbox row, never enqueue it again.
        c.execute("UPDATE mail_delivery_obligation SET reason=?,attempts=?,updated_ms=?,row_revision=row_revision+1 WHERE id=?",
                  (reason, attempts, now, ob['id']))
        c.execute("UPDATE mail_outbox SET status='RETRY',last_error=?,next_attempt_ms=? WHERE id=? AND status IN ('QUEUED','RETRY')",
                  (reason, now + delay, ob['outbox_id']))
        return
    c.execute('UPDATE mail_delivery_obligation SET state=?,reason=?,attempts=?,next_attempt_ms=?,updated_ms=?,row_revision=row_revision+1 '
              'WHERE id=?', (state, reason, attempts, now + delay if state == 'WAIT_MEDIA' else 0, now, ob['id']))
    if state == 'EXPIRED':
        c.execute("UPDATE mail_delivery_obligation SET facts_json='{}',media_json='[]',route_snapshot_json=NULL,template_snapshot_json=NULL WHERE id=?", (ob['id'],))
    if ob['outbox_id']:
        c.execute("UPDATE mail_outbox SET status='DISCARDED',last_error=? WHERE id=? AND status IN ('QUEUED','RETRY')", (reason, ob['outbox_id']))
        if state == 'EXPIRED':
            c.execute("UPDATE mail_outbox SET subject='',body_text='',body_html=NULL,attachments_json='[]',render_notes=NULL WHERE id=? AND status<>'SENDING'", (ob['outbox_id'],))


def expire_once(store, cfg, now, limit):
    with store._tx() as c:
        rows = c.execute("SELECT * FROM mail_delivery_obligation WHERE expires_ms<=? AND state<>'EXPIRED' ORDER BY expires_ms,id LIMIT ?", (now, limit)).fetchall()
        for row in rows:
            if row['outbox_id'] and c.execute("SELECT 1 FROM mail_outbox WHERE id=? AND status='SENDING'", (row['outbox_id'],)).fetchone():
                continue
            transition(c, dict(row), 'EXPIRED', 'source_expired', now, cfg)
        c.execute("DELETE FROM mail_delivery_obligation WHERE id IN (SELECT d.id FROM mail_delivery_obligation d "
                  "WHERE evidence_expires_ms<=? AND NOT EXISTS (SELECT 1 FROM mail_outbox o WHERE o.id=d.outbox_id AND o.status='SENDING') "
                  "ORDER BY evidence_expires_ms,id LIMIT ?)", (now, limit))


class AttachmentError(Exception):
    def __init__(self, state, reason):
        self.state, self.reason = state, reason
        super().__init__(reason)


def prepare_attachments(store, facts, cfg):
    from ..media import sniff_mime
    result = []
    if not facts:
        return result
    if not getattr(store, 'delivery_media_dir', None):
        raise AttachmentError('BLOCKED', 'media_root_unconfigured')
    root = os.path.realpath(store.delivery_media_dir)
    total = 0
    for fact in facts:
        r = store.con.execute('SELECT * FROM media WHERE id=?', (fact['media_id'],)).fetchone()
        if r is None or r['status'] != 'ready' or not r['rel_path']:
            raise AttachmentError('WAIT_MEDIA', 'media_unavailable')
        rel = r['rel_path']
        rel = rel[6:] if rel.startswith('media/') else rel
        path = os.path.realpath(os.path.join(root, rel))
        if os.path.isabs(rel) or os.path.commonpath((root, path)) != root:
            raise AttachmentError('BLOCKED', 'media_path_escape')
        try:
            with open(path, 'rb') as f:
                data = f.read(cfg.outbound.max_attachment_mb * 1024 * 1024 + 1)
        except OSError:
            raise AttachmentError('WAIT_MEDIA', 'media_unreadable') from None
        total += len(data)
        if len(data) > cfg.outbound.max_attachment_mb * 1024 * 1024 or total > cfg.outbound.max_mail_mb * 1024 * 1024:
            raise AttachmentError('FAILED', 'media_oversize')
        if (len(data) != fact['size'] or hashlib.sha256(data).hexdigest() != fact['sha256']
                or sniff_mime(data[:16]) != fact['mime']):
            raise AttachmentError('BLOCKED', 'media_fingerprint_conflict')
        result.append(dict(fact, path=path, name='attachment-' + str(fact['index'] + 1), data=data))
    return result


def materialize_once(service, *, now_ms, limit=50):
    store, cfg = service.store, service.cfg
    limit = min(max(limit, 0), 50)
    expire_once(store, cfg, now_ms, limit)
    rows = store.con.execute("SELECT * FROM mail_delivery_obligation WHERE state IN ('PENDING','WAIT_MEDIA') AND next_attempt_ms<=? ORDER BY next_attempt_ms,id LIMIT ?", (now_ms, limit)).fetchall()
    count = 0
    for r in rows:
        ob = dict(r)
        failure = validate_obligation(store, store.con, ob, cfg, now_ms)
        prepared = None
        if failure is None:
            try:
                attachments = prepare_attachments(store, json.loads(ob['media_json']), cfg)
                tpl = OutboundTemplateConfig(**json.loads(ob['template_snapshot_json']))
                validate_template(tpl)
                rendered = render_message_mail(tpl, json.loads(ob['facts_json']))
                route = json.loads(ob['route_snapshot_json'])
                parent = store.con.execute("SELECT o.rfc_message_id FROM mail_delivery_obligation d JOIN mail_outbox o ON o.id=d.outbox_id WHERE d.notice_key=? AND d.version_kind='initial'", (ob['notice_key'],)).fetchone()
                parent_id = parent[0] if parent and ob['version_kind'] != 'initial' else None
                prepared = dict(kind='message', route_id=ob['route_id'], to_addrs=join_addrs(route['to']), cc_addrs=join_addrs(route['cc']),
                    subject=rendered.subject, body_text=rendered.body_text, body_html=rendered.body_html,
                    attachments_json=encoded([{k:v for k,v in a.items() if k != 'data'} for a in attachments]),
                    rfc_message_id='<'+digest([ob['notice_key'], ob['version_key']])+'@qtrade.local>',
                    dedup_key='delivery:'+ob['notice_key']+':'+ob['version_key'], in_reply_to=parent_id, references_hdr=parent_id,
                    template_id=ob['template_id'], template_version=ob['template_version'], template_profile=tpl.compat_profile,
                    ref_message_id=ob['local_message_id'], render_notes=rendered.render_notes)
            except AttachmentError as e:
                failure = e.state, e.reason
            except ValueError:
                failure = 'BLOCKED', 'template_invalid'
        with store._tx() as c:
            ob = current_obligation(c, ob, ('PENDING', 'WAIT_MEDIA'))
            if ob is None:
                continue
            shorten_expiry_in_tx(store, c, ob, service.clock())
            failure = validate_obligation(store, c, ob, cfg, service.clock()) or failure
            if failure:
                transition(c, ob, *failure, now_ms, cfg)
                continue
            oid = service.ms.outbox_enqueue_in_tx(c, prepared_mail=prepared, now_ms=now_ms)
            c.execute("UPDATE mail_delivery_obligation SET state='MATERIALIZED',outbox_id=?,reason=NULL,row_revision=row_revision+1,updated_ms=? WHERE id=?", (oid, now_ms, ob['id']))
            count += 1
    return count
