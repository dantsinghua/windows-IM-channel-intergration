"""Publish a complete operator-verified export through the normal institutional publisher."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from qtrade_agent.ossbox.institution_snapshots import SnapshotPublisher
from relay.file_gateway import GatewayAuth
from relay.file_gateway_connection import connection_client
from relay.gateway_paths import HISTORY_SECONDS, InstitutionKeys, account_paths

def verified(path, digest):
    if path.is_symlink() or path.stat().st_uid != 0 or stat.S_IMODE(path.stat().st_mode) & 0o022:
        raise ValueError('roster observation ownership')
    b=path.read_bytes()
    if hashlib.sha256(b).hexdigest()!=digest:
        raise ValueError('roster observation checksum')
    return json.loads(b)

def roster(source, proof):
    members=source['members']
    if (source['evidence_type']!='complete_observed_qidian_private_roster' or
        source['logical_slot']!='qd01' or not source['restored_source_page'] or
        not proof['complete_for_current_official_UI'] or not proof['query_was_empty'] or
        not proof['unchanged_after_outer_and_inner_scroll'] or not proof['friend_profile_title_verified'] or
        not proof['expected_peer_number_exact'] or source['members']!=proof['members'] or
        not (len(members)==source['member_count']==source['sum_all_displayed_group_counts']==proof['group_count_sum']) or
        len({i['uin'] for i in members})!=len(members)):
        raise ValueError('unverified complete roster')
    if any(i.get('kind')!='private' or not re.fullmatch('[0-9]{5,20}',i.get('uin','')) for i in members):
        raise ValueError('invalid private contact')
    return [{'uin':i['uin'],'kind':'private','name':i.get('name',''),'remark':i.get('remark','')} for i in members]

def read_db(p):
    db=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True,timeout=5)
    db.execute('PRAGMA query_only=1')
    return db

def main():
    parser=argparse.ArgumentParser();parser.add_argument('source',type=Path);parser.add_argument('digest');args=parser.parse_args()
    data=Path('/var/lib/qtrade')
    src=verified(args.source/'handoff.json',args.digest)
    obs=verified(args.source/'roster.json',src['roster_evidence_sha256'])
    contacts=roster(src,obs)
    when=datetime.fromisoformat(src['source_attested_at']).timestamp()
    if not 0<=time.time()-when<HISTORY_SECONDS or abs(obs['member_checked_at']-when)>1:
        raise ValueError('observation out of date')
    wb='e59c16c052ac45ad98442e3215354393'; uid=src['expected_holder_account_uid']
    with closing(read_db(data/'agent.db')) as db:
        identity=json.loads(db.execute("SELECT value_json FROM settings WHERE key='collector.identity'").fetchone()[0])
        current=db.execute("SELECT self_uid,state FROM accounts WHERE id='qd01' AND channel='qidian' AND deleted_ms IS NULL").fetchone()
        if identity.get('workbench_id')!=wb or current!=(uid,'running'):raise ValueError('station binding differs')
    creds=Path(os.environ['CREDENTIALS_DIRECTORY'])
    auth=GatewayAuth.from_file(creds/'institution-auth.yaml')
    keys=InstitutionKeys.from_auth(auth)
    if keys.institution_id!='9f698db2bf1e46ee7eeb79edfd34ae1f':raise ValueError('institution differs')
    root=data/'institution-path-v1'/keys.institution_id/wb
    with closing(read_db(root/'snapshots.sqlite3')) as db:
        claim=db.execute("SELECT holder_id,generation FROM account_claim WHERE channel='qidian' AND uid=? AND consumer_id IS NOT NULL",(uid,)).fetchone()
        if not claim or claim[0]!='vm-lan-e2e':raise ValueError('current site has no matching holder')
    expected=account_paths(wb,uid,'qidian')['friends_path']
    config={'base_url':'https://its-relay.yingmi.cn','client_cert_file':str(creds/'client.crt'),'client_key_file':str(creds/'client.key')}
    def client(path):
        if path!=expected:raise ValueError('unexpected publication path')
        return connection_client(config,auth,path=path)
    journal=data/'official-friend-observations';journal.mkdir(mode=0o700,exist_ok=True)
    marker=journal/(args.digest+'.json')
    with (journal/'publication.lock').open('a+b') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if marker.exists():raise ValueError('prior attempt requires reconciliation')
        publisher=SnapshotPublisher(root,keys,wb,'VM-LAN企点采集站',client,clock=lambda:when)
        if publisher.last('friends:'+uid)>=when:raise ValueError('current snapshot already as new')
        # Keep unknown uploads for reconciliation. One observation is uploaded at most once.
        evidence={'state':'attempted','scope':expected,'observed_at':when,'count':len(contacts)}
        with marker.open('x') as o:json.dump(evidence,o);o.flush();os.fsync(o.fileno())
        publisher.friends(uid,contacts,channel='qidian')
        if publisher.last('friends:'+uid)!=when:raise RuntimeError('publication not recorded')
        evidence.update(state='uploaded',uploaded_at=time.time())
        tmp=marker.with_suffix('.tmp');tmp.write_text(json.dumps(evidence));tmp.replace(marker)
        print(json.dumps(evidence),flush=True)

if __name__=='__main__':main()
