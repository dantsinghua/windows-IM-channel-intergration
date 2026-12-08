from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
import threading
import time
from .account_claims import AccountClaims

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
        self.claims=AccountClaims(self)
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=10); db.row_factory=sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db: yield db
        finally: db.close()
    def publish(self, kind, uid, operation, path, payload, *, channel="qidian", stamp_key=None):
        from relay.gateway_paths import CONTRACT,HISTORY_SECONDS
        from relay.protocol import Codec,envelope,digest
        key=operation+":"+self.account_key(uid,channel)
        with self.lock, self.db() as db:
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
