"""Current institutional collector for guarded Qidian and WeChat native channels."""
from __future__ import annotations
import uuid
import asyncio
from contextlib import contextmanager
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import threading
import time
from .xunjia_v22 import XunjiaV22Host
from ..wechat_uplink import WechatUplinkPaused, wechat_uplink

def publication_error(exc):
    """Expose fixed error codes/status, never upstream bodies or credentials."""
    code=getattr(exc,"code",None)
    if not isinstance(code,str) or re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}",code) is None:
        code=type(exc).__name__
    status=getattr(exc,"status",None)
    return code+(f" (HTTP {status})" if type(status) is int and 100<=status<=599 else "")


class OrganizationPublicationError(ValueError):
    def __init__(self, code=None, *, state="error"):
        self.code=(code if isinstance(code,str) and re.fullmatch(r"ORG_[A-Z0-9_]{1,75}",code)
                   else "ORGANIZATION_REFRESH_FAILED")
        self.state="unreported" if state=="unreported" else "error"
        super().__init__(self.code)


class SnapshotPublisher:
    def __init__(self, root, keys, workbench, name, client, *, clock=time.time):
        from relay.protocol import token
        token(workbench)
        self.root=Path(root); self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.path=self.root/"snapshots.sqlite3"; self.keys=keys; self.workbench=workbench
        self.name=name; self.client=client; self.clock=clock; self.lock=threading.RLock()
        with self.db() as db:
            db.executescript("CREATE TABLE IF NOT EXISTS revision(k TEXT PRIMARY KEY,n INTEGER); CREATE TABLE IF NOT EXISTS publication(k TEXT PRIMARY KEY,stamp REAL,fingerprint TEXT); CREATE TABLE IF NOT EXISTS sync_request(uid TEXT PRIMARY KEY,organization INTEGER,requested REAL,generation INTEGER NOT NULL DEFAULT 0);")
            columns={r[1] for r in db.execute("PRAGMA table_info(sync_request)")}
            if "generation" not in columns:
                db.execute("ALTER TABLE sync_request ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
        self.path.chmod(0o600)
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10); db.row_factory=sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db: yield db
        finally: db.close()
    def publish(self, kind, uid, operation, path, payload, *, channel="qidian", stamp_key=None):
        from relay.gateway_paths import CONTRACT,HISTORY_SECONDS
        from relay.protocol import Codec,envelope,canonical,digest
        key=operation+":"+self.account_key(uid,channel)
        with self.lock:
            with self.db() as db:
                db.execute("INSERT INTO revision VALUES(?,1) ON CONFLICT(k) DO UPDATE SET n=n+1",(key,))
                revision=db.execute("SELECT n FROM revision WHERE k=?",(key,)).fetchone()[0]
        now=self.clock(); body={**payload,"contract":CONTRACT,"op":operation,"revision":revision,"updated_at":now}
        binding=self.keys.binding(self.workbench,uid,channel=channel)
        env=envelope(binding,kind,body,message_id="snapshot-"+digest([self.workbench,key,revision]),created_at=now,expires_at=now+HISTORY_SECONDS)
        blob=Codec(binding,clock=self.clock).pack(env)
        self.client(path).upload("xj-"+digest([self.workbench,key,revision])+".bin",blob)
        with self.db() as db:
            db.execute("INSERT INTO publication VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET stamp=excluded.stamp,fingerprint=excluded.fingerprint",(stamp_key or key,now,digest(payload)))
        return env
    def directory(self, accounts):
        from relay.gateway_paths import DIRECTORY_PATH
        return self.publish("manifest","directory","directory",DIRECTORY_PATH,{"workbench_name":self.name,"accounts":accounts})
    @staticmethod
    def account_key(uid, channel="qidian"):
        return uid if channel == "qidian" else channel + ":" + uid
    def friends(self, uid, contacts, *, channel="qidian"):

        from relay.gateway_paths import account_paths
        if not isinstance(contacts,list): raise ValueError("FRIENDS_PROVIDER_INVALID")
        groups = [item for item in contacts if item.get("kind") == "group"]
        private = [item for item in contacts if item.get("kind") != "group"]
        payload = {"contacts": private, "groups": groups, "sessions": contacts} if channel == "wechat" else {"contacts": contacts}
        return self.publish("contacts",uid,"friends",account_paths(self.workbench,uid,channel=channel)["friends_path"],payload,channel=channel)
    def organization(self, book):
        from relay.gateway_paths import ORGANIZATION_PATH
        from relay.protocol import digest
        book=book if isinstance(book,dict) else {}
        org=book.get("org")
        error_key="organization-error:organization"
        with self.lock:
            if (book.get("org_state") not in ("ready","empty") or not isinstance(org,dict)
                    or not isinstance(org.get("departments"),list) or not isinstance(org.get("members"),list)):
                failure=OrganizationPublicationError(book.get("org_error"),state=book.get("org_state"))
                payload={"state":failure.state,"error_code":failure.code}
                with self.db() as db:
                    previous=db.execute("SELECT stamp,fingerprint FROM publication WHERE k=?",(error_key,)).fetchone()
                if not (previous and previous["fingerprint"]==digest(payload) and 0<=self.clock()-previous["stamp"]<60):
                    try:
                        self.publish("manifest","organization","organization",ORGANIZATION_PATH,payload,stamp_key=error_key)
                    except Exception:
                        # A failed upload is not a published error; preserve the source code.
                        raise failure from None
                # Metadata must retain the pending sync even after reporting the failure.
                raise failure
            result=self.publish("manifest","organization","organization",ORGANIZATION_PATH,{"state":book["org_state"],"org":org})
            with self.db() as db:db.execute("DELETE FROM publication WHERE k=?",(error_key,))
            return result
    def request_sync(self, uid, organization=False):
        with self.db() as db:
            db.execute("INSERT INTO sync_request(uid,organization,requested,generation) VALUES(?,?,?,1) ON CONFLICT(uid) DO UPDATE SET organization=MAX(organization,excluded.organization),requested=excluded.requested,generation=sync_request.generation+1",(uid,int(organization),self.clock()))
    def pending_sync(self):
        with self.db() as db:return [dict(r) for r in db.execute("SELECT * FROM sync_request ORDER BY requested")]
    def complete_sync(self, uid, requested, generation=None):
        # A timestamp alone cannot acknowledge an overlapping refresh.
        if generation is None:return
        with self.db() as db:db.execute("DELETE FROM sync_request WHERE uid=? AND requested=? AND generation=?",(uid,requested,generation))
    def last(self, key):
        with self.db() as db:
            row=db.execute("SELECT stamp FROM publication WHERE k=?",(key,)).fetchone()
        return row[0] if row else 0

class _ActiveNativeAccounts:
    """Give the native port the same live source set as host reconciliation.

    Resolve on every read so stopped historical slots cannot shadow their
    replacement. Keep duplicate active identities for the port to reject,
    and delegate persistence and epoch checks to the original Store.
    """
    def __init__(self, store, expected_slot=None):
        self._store = store
        self._expected_slot = expected_slot

    def list_accounts(self, **kwargs):
        rows = [row for row in self._store.list_accounts(**kwargs)
                if row.get("enabled", True) and not row.get("deleted_ms")
                and row.get("state") in ("running", "degraded")]
        if self._expected_slot is not None and not any(
                (row["id"], str(row.get("self_uid") or "")) == self._expected_slot for row in rows):
            return []
        return rows

    def __getattr__(self, name):
        return getattr(self._store, name)


class InstitutionAccountHost(XunjiaV22Host):
    uplink_gate = None

    def _canonical_out(self, data):
        project = getattr(self.ledger, "outbound_fact", None)
        return super()._canonical_out(project(data) if callable(project) else data)

    def _reconcile(self, command):
        if self.port.channel == "qidian" and self.port._private(command):
            # A query is local and cannot touch the device or transfer a
            # receipt. The enclosing original ledger has already checked the
            # command fingerprint. A later account generation may be online.
            return self.port.native_reconcile(command)
        return super()._reconcile(command)

    def _downlink_once(self):
        recovery_error = None
        if self.port.channel == "qidian" and self._publication_ready() and hasattr(self.bridge, "recover_originals"):
            try:
                self.bridge.recover_originals(self)
            except (ValueError, KeyError, OSError, sqlite3.Error):
                recovery_error = "ORIGINAL_RECEIPT_RECOVERY_PENDING"
        result = super()._downlink_once()
        if recovery_error:
            result["errors"].append(recovery_error)
        return result

    def _network_publication(self, operation, *args):
        # Media outboxes retain the original chunks/fingerprint until sent.
        if self.uplink_gate is not None and not self.uplink_gate.enabled():
            return
        try:
            return super()._network_publication(operation, *args)
        except WechatUplinkPaused:
            return

    def permission(self, command):
        return self.online_guard() and super().permission(command)
    def _send(self, command):
        if not self.online_guard():return {"status":"failed","evidence":"collector-account-offline"}
        return super()._send(command)


class InstitutionCollectorHost:
    def __init__(self, *, store,bus,loop,keys,config,settings,data_dir,legacy_inbox_disabled,
                 friends_provider,organization_provider,clock=time.time,client_factory=None,host_factory=None,history_provider=None,presence_provider=None,media_provider=None,capture_refresher=None):
        from relay.file_gateway_connection import connection_client
        from relay.file_gateway import GatewayAuth
        self.store,self.bus,self.loop=store,bus,loop; self.keys=keys; self.config=config
        self.settings=settings; self.workbench=settings.workbench_id; self.clock=clock
        self.data_dir=Path(data_dir)
        self.legacy_inbox_disabled=legacy_inbox_disabled
        self.friends_provider=friends_provider; self.organization_provider=organization_provider
        self.client=client_factory or (lambda path:connection_client(config,config["auth"],path=path))
        self.root=Path(data_dir)/"institution-path-v1"/keys.institution_id/self.workbench
        self.publisher=SnapshotPublisher(self.root,keys,self.workbench,config["workbench_name"],self.client,clock=clock)
        self._factory=host_factory; self.hosts={}; self.active=False; self._tasks=[]; self._lease=None
        self._stop_task=None
        self._wake=asyncio.Event(); self._contacts_wake=asyncio.Event(); self.errors={}
        self.retention_errors={}
        self.last_directory_at=0; self.applied_revision=None
        self.media_provider=media_provider
        self.history_provider=history_provider; self.histories={}; self._history_wake=asyncio.Event(); self._history_next=0
        self.presence_provider=presence_provider;self.presence={};self._presence_wake=asyncio.Event();self._identity_candidates={}
        self.capture_refresher=capture_refresher;self.capture=None
    @classmethod
    async def from_settings(cls,settings,**kwargs):
        from relay.file_gateway import GatewayAuth
        from relay.gateway_paths import InstitutionKeys,CONTRACT
        public,secrets=await settings._prepare({})
        auth=GatewayAuth(secrets["key"],secrets["sm4_key"].encode("utf8"))
        config={**public,"auth":auth,"contract":CONTRACT}
        return cls(settings=settings,keys=InstitutionKeys.from_auth(auth),config=config,**kwargs)
    def rows(self):
        from relay.protocol import token,ProtocolError
        result=[]
        rows = [row for channel in ("qidian", "wechat") for row in self.store.list_accounts(channel=channel)
                if row.get("channel") == channel]
        for row in rows:
            if row.get("deleted_ms") or not row.get("enabled",True) or not row.get("self_uid"):continue
            try:token(str(row["self_uid"]));token(row["id"])
            except ProtocolError:continue
            result.append(row)
        return result
    def online(self, aid, uid):
        candidates=[r for r in self.rows() if r["state"] in ("running","degraded")]
        rows=[r for r in candidates if r["id"]==aid and str(r["self_uid"])==uid]
        if rows:rows=[r for r in candidates if r["channel"]==rows[0]["channel"] and str(r["self_uid"])==uid]
        native=self.presence.get((aid,uid),{})
        confirmed=(self.presence_provider is None or (native.get("state")=="online" and 0<=self.clock()-native.get("confirmed_at",0)<60))
        return bool(confirmed and self.active and len(rows)==1 and rows[0]["id"]==aid and rows[0]["state"] in ("running","degraded"))
    def _make_host(self,row):
        if self._factory:return self._factory(row)
        from relay.gateway_paths import account_paths
        from relay.collector_bridge import CollectorBridge
        from .institution_native_port import InstitutionNativePort
        from server.receiver_ledger import ReceiverLedger
        from server.institution_transport import InstitutionTransport
        from relay.protocol import ProtocolError
        from .retention import HOST_FILES, load_host_owner, register_host_owner, probe_host_root
        from .capture import _capture_path_identity
        uid=str(row["self_uid"]);channel=row["channel"];binding=self.keys.binding(self.workbench,uid,channel=channel)
        identity=getattr(self.store,"native_identity",lambda _:{})(row["id"])
        scope = uid if channel == "qidian" else channel + ":" + uid
        root=self.root/"accounts"/hashlib.sha256(scope.encode()).hexdigest()
        if identity.get("epoch",0):root=root/"epochs"/str(identity["epoch"])
        retained=load_host_owner(self.store,self.data_dir,root)
        legacy_proof=None; legacy_error=None
        if retained is None and root.exists():
            try:legacy_proof=probe_host_root(root,binding)
            except (OSError,ValueError,sqlite3.Error) as exc:
                legacy_error=str(exc) if isinstance(exc,ProtocolError) else type(exc).__name__
        if not root.exists():
            # Initialize only this new account root privately. Existing roots
            # are never chmod'ed to manufacture retention ownership.
            root.mkdir(parents=True,mode=0o700)
            _capture_path_identity(root,directory=True,persistent=False)
            for name in HOST_FILES:
                (root/name).touch(mode=0o600,exist_ok=False)
        paths=account_paths(self.workbench,uid,channel=channel)
        ledger_type, bridge_type, transport_type = ReceiverLedger, CollectorBridge, InstitutionTransport
        if channel == "qidian":
            from .institution_receiver import QidianCollectorBridge, QidianReceiverLedger, QidianTransport
            ledger_type, bridge_type, transport_type = QidianReceiverLedger, QidianCollectorBridge, QidianTransport
        ledger=ledger_type(root/"receiver.sqlite3",binding,clock=self.clock)
        args = (binding, self.client(paths["downlink_path"]), self.client(paths["uplink_path"]), root/"publication.sqlite3")
        options = dict(role="collector", institution_owner=self.keys.owner_id, clock=self.clock)
        gate = None
        if channel == "wechat":
            from .wechat_transport import WechatAccountTransport
            gate = wechat_uplink(self.store, row["id"], uid)
            adapter = WechatAccountTransport(*args, gate=gate, **options)
        else:
            adapter = transport_type(*args, **options)
        adapter.manifest_handler=lambda data:self._sync_request(uid,data,channel=channel)
        accounts = _ActiveNativeAccounts(self.store, (row["id"], uid) if channel == "wechat" else None)
        port=InstitutionNativePort(binding=binding,store=accounts,bus=self.bus,loop=self.loop,clock=self.clock,account_id=row["id"],
                                   legacy_inbox_disabled=self.legacy_inbox_disabled,execution_permission=ledger.permission,
                                   identity_epoch=identity.get("epoch",0))
        bridge=bridge_type(ledger=ledger,adapters={"oss":adapter},native_send=port.native_send,native_reconcile=port.native_reconcile)
        host=InstitutionAccountHost(store=self.store,bus=self.bus,loop=self.loop,binding=binding,bridge=bridge,port=port,state_path=root/"host.sqlite3",legacy_inbox_disabled=self.legacy_inbox_disabled,media_provider=self.media_provider)
        if channel == "qidian":
            native_adapter = getattr(self.bus, "adapters", {}).get(channel)
            host.progress["private_atomic_commit"] = ("available" if getattr(native_adapter, "atomic_private_available", False)
                                                       else "unavailable")
        host.online_guard=lambda:self.online(row["id"],uid)
        host.uplink_gate = gate
        host.retention_owner=None
        try:
            if legacy_error:
                raise ProtocolError(legacy_error)
            if legacy_proof is not None and probe_host_root(root,binding)!=legacy_proof:
                raise ProtocolError("HOST_RETENTION_FILE_CHANGED")
            owner=retained or register_host_owner(self.store,self.data_dir,root,account=row,
                institution_id=self.keys.institution_id,owner_user_id=binding.owner_user_id,
                workbench_id=self.workbench,epoch=identity.get("epoch",0),
                publication_scope=adapter.store.scope,receiver_scope=ledger.scope,now=self.clock())
            owner.validate()
            adapter.store.scrub_replica_bodies(owner_scope=owner.owner_scope("publication.sqlite3"),
                source_deadlines={},now=self.clock(),limit=1)
            ledger.scrub_replica_bodies(owner_scope=owner.owner_scope("receiver.sqlite3"),
                source_deadlines={},now=self.clock(),limit=1)
            owner.prepare()
            host.retention_owner=owner
            self.retention_errors.pop(row["id"],None)
        except (OSError,ValueError,sqlite3.Error) as exc:
            if retained is not None:
                raise
            self.retention_errors[row["id"]]=str(exc) if isinstance(exc,ProtocolError) else type(exc).__name__
        if self.history_provider is not None and channel == "qidian":
            from .history_publish import NativeHistoryPublisher
            self.histories[(row["id"],uid)]=NativeHistoryPublisher(root/"native-history",self.history_provider(row),adapter,clock=self.clock)
        return host
    def _sync_request(self,uid,data,*,channel="qidian"):
        from relay.gateway_paths import CONTRACT
        from relay.protocol import ProtocolError
        p=data["payload"]
        if p.get("contract")==CONTRACT and p.get("op")=="activate_context":
            host=next((h for pair,h in self.hosts.items() if pair[1]==uid and h.ledger.binding.channel==channel),None)
            if host is None:raise ProtocolError("CONTEXT_ACCOUNT_NOT_READY")
            adapter=host.bridge.adapters["oss"]
            state=host.ledger.activate_context(p.get("context_id"),p.get("context_version"),
                published_source_highwater=adapter.store.source_highwater)
            adapter.publish_manifest({"contract":CONTRACT,"op":"context_ready",**state})
            self.publisher.request_sync(SnapshotPublisher.account_key(uid,channel),False)
            self.loop.call_soon_threadsafe(self._contacts_wake.set)
            return
        if p.get("contract")!=CONTRACT or p.get("op")!="sync_contacts" or type(p.get("organization",False)) is not bool:
            raise ProtocolError("COLLECTOR_SYNC_REQUEST_UNSUPPORTED")
        self.publisher.request_sync(SnapshotPublisher.account_key(uid,channel),p.get("organization",False))
        self.loop.call_soon_threadsafe(self._contacts_wake.set)
    async def reconcile_accounts(self):
        rows=self.rows(); groups={}
        for row in rows:
            if row["state"] in ("running","degraded"):
                groups.setdefault((row["channel"],str(row["self_uid"])),[]).append(row)
        wanted={(group[0]["id"],str(group[0]["self_uid"])):group[0] for group in groups.values() if len(group)==1}
        blocked=set()
        for pair in list(self.hosts):
            if pair not in wanted:
                host=self.hosts[pair]
                channel=getattr(getattr(getattr(host,"ledger",None),"binding",None),"channel",None)
                if channel is None:
                    channel=next((r["channel"] for r in rows if (r["id"],str(r["self_uid"]))==pair),None)
                try:await host.stop()
                except Exception as exc:
                    self.errors[pair[0]]=type(exc).__name__;blocked.add((channel,pair[1]))
                    continue
                if self.hosts.get(pair) is host:
                    self.hosts.pop(pair);self.histories.pop(pair,None);self.errors.pop(pair[0],None)
                else:blocked.add((channel,pair[1]))
        for pair,row in wanted.items():
            if (pair in self.hosts or (row["channel"],pair[1]) in blocked
                    or (None,pair[1]) in blocked or not self.online(*pair)):continue
            try:
                host=self._make_host(row); await host.start(); self.hosts[pair]=host
                self.publisher.request_sync(SnapshotPublisher.account_key(pair[1],row["channel"]),False); self.errors.pop(pair[0],None)
            except Exception as exc:self.errors[pair[0]]=type(exc).__name__
    def directory_rows(self):
        from relay.gateway_paths import account_paths
        groups={}
        for row in self.rows():groups.setdefault((row["channel"],str(row["self_uid"])),[]).append(row)
        result=[]
        for (channel,uid),rows in sorted(groups.items()):
            active=[r for r in rows if r["state"] in ("running","degraded")]
            row=sorted(active or rows,key=lambda r:r["id"])[0];host=self.hosts.get((row["id"],uid))
            online=bool(len(active)==1 and self.online(row["id"],uid) and host and host._active and host._intake_ok)
            result.append({"account_id":row["id"],"account_uid":uid,"channel":channel,
                "account_nick":row.get("self_nick") or row.get("label") or uid,"online":online,
                "capabilities":["negotiation-v22-watermark","negotiation-v22-session-reset","negotiation-v22-fresh-context"] if online else [],
                "paths":account_paths(self.workbench,uid,channel=channel)})
        return result
    def observe(self, **event):
        if event.get("channel") in ("qidian","wechat") and event.get("event")=="message":
            for pair,host in list(self.hosts.items()):
                if pair[0]==event.get("account_id"):host.observe(**event)
        if event.get("event") in ("account_state","account_created","account_deleted","account_updated"):
            self.loop.call_soon_threadsafe(self._wake.set)
            self.loop.call_soon_threadsafe(self._contacts_wake.set)
    def get_session_reset_status(self,account_id):
        from relay.gateway_paths import OFFLINE_SECONDS
        for pair,host in list(self.hosts.items()):
            if pair[0]!=account_id:continue
            data=host.get_session_reset_status(account_id)
            if data is None:return None
            now=self.clock();native=self.presence.get(pair,{})
            state=native.get("state","unknown")
            if state not in ("online","offline") or not 0<=now-native.get("checked_at",0)<OFFLINE_SECONDS:
                state="unknown"
            if state=="online" and not 0<=now-native.get("confirmed_at",0)<OFFLINE_SECONDS:
                state="unknown"
            relevant={"directory","directory_shutdown","contacts:"+pair[1],"history:"+pair[1],"presence:"+pair[1]}
            channel={"native_state":state,"native_checked_at":native.get("checked_at"),
                "heartbeat_published_at":self.last_directory_at or None,
                "heartbeat_fresh":bool(self.last_directory_at and 0<=now-self.last_directory_at<OFFLINE_SECONDS),
                "intake_ready":bool(host._active and host._intake_ok),
                "errors":{k:v for k,v in self.errors.items() if k in relevant}}
            return {**data,"channel_status":channel}
        return None
    async def _presence_loop(self):
        from relay.gateway_paths import HEARTBEAT_SECONDS
        while self.active:
            changed=self._wake.is_set();self._wake.clear()
            try:
                await self.reconcile_accounts()
                if changed or self.clock()-self.last_directory_at>=HEARTBEAT_SECONDS:
                    self.publisher.name=self.settings.view()["workbench_name"]
                    await asyncio.to_thread(self.publisher.directory,self.directory_rows())
                    self.last_directory_at=self.clock();self.errors.pop("directory",None)
            except Exception as exc:self.errors["directory"]=publication_error(exc)
            try:await asyncio.wait_for(self._wake.wait(),timeout=1)
            except asyncio.TimeoutError:pass
    def metadata_once(self):
        pending={r["uid"]:r for r in self.publisher.pending_sync()}
        rows=[r for r in self.rows() if self.online(r["id"],str(r["self_uid"]))]
        org_due=self.clock()-self.publisher.last("organization:organization")>=86400
        for row in rows:
            uid=str(row["self_uid"]);channel=row["channel"];key=SnapshotPublisher.account_key(uid,channel);request=pending.get(key);need_org=bool(request and request["organization"])
            try:
                if request or self.clock()-self.publisher.last("friends:"+key)>=10:
                    self.publisher.friends(uid,self.friends_provider(row),channel=channel)
                if channel=="qidian" and (org_due or need_org):
                    try:book=self.organization_provider(row)
                    except Exception as exc:book={"org_state":getattr(exc,"state","error"),"org_error":getattr(exc,"code",None)}
                    self.publisher.organization(book);org_due=False
                if request:self.publisher.complete_sync(key,request["requested"],request["generation"])
                self.errors.pop("contacts:"+uid,None)
            except Exception as exc:self.errors["contacts:"+uid]=publication_error(exc)
    async def probe_presence_once(self):
        if self.presence_provider is None:return
        semaphore=asyncio.Semaphore(3)
        async def probe(row):
            pair=(row["id"],str(row["self_uid"]))
            if row["state"] not in ("running","degraded"):
                self.presence[pair]={"state":"offline","code":"COLLECTOR_ACCOUNT_OFFLINE","checked_at":self.clock()};return
            async with semaphore:
                try:report=await asyncio.wait_for(self.presence_provider(row),18)
                except Exception:report={"state":"unknown","code":"NATIVE_PRESENCE_UNAVAILABLE"}
            old=self.presence.get(pair,{})
            if not isinstance(report,dict):report={"state":"unknown","code":"NATIVE_PRESENCE_INVALID"}
            state=report.get("state")
            observed=report.get("self_uid")
            if report.get("code")=="NATIVE_ACCOUNT_CHANGED":
                # Invalidate the old lease immediately, including before the second
                # observation. No queued command may execute using the new login.
                self.presence[pair]={"state":"offline","code":"NATIVE_ACCOUNT_CHANGED","checked_at":self.clock()}
                self.errors["presence:"+pair[1]]="NATIVE_ACCOUNT_CHANGED"
                candidate=(observed,self.clock())
                previous=self._identity_candidates.get(pair)
                self._identity_candidates[pair]=candidate
                if (row["channel"]=="qidian" and isinstance(observed,str) and observed.isascii() and observed.isdigit()
                        and 5<=len(observed)<=20 and observed!=pair[1]
                        and previous and previous[0]==observed and 0<self.clock()-previous[1]<=30):
                    old_host=self.hosts.get(pair)
                    if old_host is not None:
                        await old_host.stop()
                        port=getattr(old_host,"port",None)
                        if port is not None and not port.quiescent():
                            self.errors["presence:"+pair[1]]="NATIVE_OLD_TASK_FINISHING"
                            return
                        if self.bus is not None and not self.bus.account_quiescent(pair[0]):
                            self.errors["presence:"+pair[1]]="NATIVE_OLD_TASK_FINISHING"
                            return
                        ledger=getattr(old_host,"ledger",None)
                        if ledger is not None:
                            ledger.activate_context(uuid.uuid4().hex,int(self.clock()*1000000))
                        self.hosts.pop(pair,None)
                    self.histories.pop(pair,None)
                    updated=self.store.observe_qidian_identity(pair[0],pair[1],observed)
                    if updated:
                        self._identity_candidates.pop(pair,None)
                        self.errors.pop("presence:"+pair[1],None)
                        new_pair=(pair[0],observed)
                        self.presence[new_pair]={"state":"online","code":"NATIVE_ACCOUNT_CHANGED","confirmed_at":self.clock(),"checked_at":self.clock()}
                        self.publisher.request_sync(observed,False)
                        if self.bus is not None:
                            self.bus.events.emit("account_updated",payload={"id":pair[0],"self_uid":observed,"reason":"native_account_changed"},account_id=pair[0],channel="qidian")
                        self._contacts_wake.set();self._history_wake.set()
                self._wake.set()
                return
            self._identity_candidates.pop(pair,None)
            if state=="online" and report.get("self_uid")!=pair[1]:state="unknown"
            if state=="online":self.presence[pair]={"state":"online","code":report.get("code"),"confirmed_at":self.clock(),"checked_at":self.clock()}
            elif state=="offline":self.presence[pair]={"state":"offline","code":report.get("code"),"checked_at":self.clock()}
            else:self.presence[pair]={**old,"code":report.get("code","NATIVE_PRESENCE_UNVERIFIED"),"checked_at":self.clock()}
            if self.online(*pair):self.errors.pop("presence:"+pair[1],None)
            else:self.errors["presence:"+pair[1]]=self.presence[pair].get("code","NATIVE_PRESENCE_UNVERIFIED")
        await asyncio.gather(*(probe(row) for row in self.rows()))
        self._wake.set()

    async def _native_presence_loop(self):
        while self.active:
            try:await self.probe_presence_once()
            except Exception as exc:self.errors["presence"]=type(exc).__name__
            try:await asyncio.wait_for(self._presence_wake.wait(),timeout=10)
            except asyncio.TimeoutError:pass
            self._presence_wake.clear()

    async def _history_loop(self):
        while self.active:
            pairs=[p for p in self.histories if self.online(*p)]
            if pairs:
                pair=pairs[self._history_next % len(pairs)];self._history_next+=1
                try:
                    await asyncio.to_thread(self.histories[pair].tick)
                    self.errors.pop("history:"+pair[1],None)
                except Exception as exc:self.errors["history:"+pair[1]]=type(exc).__name__
            try:await asyncio.wait_for(self._history_wake.wait(),timeout=2)
            except asyncio.TimeoutError:pass
            self._history_wake.clear()

    async def _contacts_loop(self):
        while self.active:
            self._contacts_wake.clear()
            try:await asyncio.to_thread(self.metadata_once)
            except Exception as exc:self.errors["metadata"]=type(exc).__name__
            try:await asyncio.wait_for(self._contacts_wake.wait(),timeout=10)
            except asyncio.TimeoutError:pass
    async def _capture_loop(self):
        while self.active:
            try:
                await asyncio.to_thread(self.capture.tick)
                if self.capture.error:self.errors["capture"]=self.capture.error
                else:self.errors.pop("capture",None)
            except Exception as exc:self.errors["capture"]=type(exc).__name__
            # Capture has its own durable outbox; no receiver/control wakeups.
            if self.active:await asyncio.sleep(2)
    async def start(self):
        if self.active:return
        if not self.legacy_inbox_disabled():raise RuntimeError("legacy_xunjia_inbox_must_be_disabled")
        from server.receiver_ledger import account_lock
        lease=account_lock(self.root/"collector-worker",self.keys.binding(self.workbench,"directory"),blocking=False)
        lease.__enter__();self._lease=lease;self.active=True
        self._stop_task=None
        try:
            await self.reconcile_accounts()
            self._wake.set();self._contacts_wake.set()
            self._tasks=[asyncio.create_task(self._presence_loop(),name="institution-presence"),asyncio.create_task(self._contacts_loop(),name="institution-contacts")]
            if self.history_provider is not None:self._tasks.append(asyncio.create_task(self._history_loop(),name="institution-native-history"))
            if self.presence_provider is not None:self._tasks.append(asyncio.create_task(self._native_presence_loop(),name="institution-native-presence"))
            import os
            if os.environ.get("QTRADE_WECHAT_CAPTURE_GRANTS"):
                from .capture import WechatCaptureCoordinator
                self.capture=WechatCaptureCoordinator(self,refresher=self.capture_refresher)
                self._tasks.append(asyncio.create_task(self._capture_loop(),name="institution-wechat-capture"))
            saved=self.settings.saved();self.applied_revision=saved["revision"] if saved else None
            self.settings.state="running";self.settings.applied_revision=self.applied_revision
        except BaseException:
            await self.stop();raise
    async def stop(self):
        task=self._stop_task
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task=self._stop_task=asyncio.create_task(self._stop(),name="institution-stop")
        await asyncio.shield(task)

    async def _stop(self):
        self.active=False;self._wake.set();self._contacts_wake.set();self._history_wake.set();self._presence_wake.set()
        if self._tasks:
            await asyncio.wait_for(asyncio.shield(asyncio.gather(*self._tasks)),timeout=125)
            self._tasks=[]
        results=await asyncio.gather(*(host.stop() for host in list(self.hosts.values())),return_exceptions=True)
        if any(isinstance(result,BaseException) for result in results):
            self.errors["shutdown"]="COLLECTOR_WORKER_STOP_FAILED"
            raise RuntimeError("COLLECTOR_WORKER_STOP_FAILED")
        self.errors.pop("shutdown",None)
        account_quiescent=getattr(self.bus,"account_quiescent",None)
        if callable(account_quiescent):
            while any(not account_quiescent(aid) for aid,_ in self.hosts):
                await asyncio.sleep(.05)
        # A failed attempt that never acquired execution ownership has no
        # offline publication obligation on its (possibly obsolete) gateway.
        if self._lease is not None:
            try:await asyncio.to_thread(self.publisher.directory,self.directory_rows())
            except Exception:
                self.errors["directory_shutdown"]="OFFLINE_SNAPSHOT_NOT_UPLOADED"
                raise RuntimeError("OFFLINE_SNAPSHOT_NOT_UPLOADED") from None
        self.errors.pop("directory_shutdown",None)
        self.hosts.clear()
        if self._lease:self._lease.__exit__(None,None,None);self._lease=None
        self.settings.state="stopped"
    def status(self):
        current = {row["id"]: row for row in self.rows()}
        channels = {aid: row["channel"] for aid, row in current.items()}
        return {"contract":self.config["contract"],"active":self.active,"workbench_id":self.workbench,
                "applied_revision":self.applied_revision,"last_directory_at":self.last_directory_at,
                "account_workers":len(self.hosts),"errors":dict(self.errors),
                "collector_progress":{aid:dict(getattr(host,"progress",{})) for (aid,_),host in self.hosts.items()},
                "retention_errors":dict(self.retention_errors),
                "history":{uid:h.status() for (_,uid),h in self.histories.items()},
                **({"capture":self.capture.status()} if getattr(self,"capture",None) is not None else {}),
                "native_presence":{SnapshotPublisher.account_key(uid,channels[aid]):
                    {**value,"channel":channels[aid],"account_uid":uid}
                    for (aid,uid),value in self.presence.items()
                    if aid in current and str(current[aid].get("self_uid") or "") == uid}}
