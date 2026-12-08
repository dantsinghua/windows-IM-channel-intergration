"""One supervised, no-send UI regression for the VM station. Exits without input by default."""
import argparse
import asyncio
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from external_slot import CONTAINER_ID, DATA, ExistingContainer, HELPER, attach_existing_slot, external_device_options, ExternalDeviceError
from qtrade_agent.main import load_config
from qtrade_agent.runtime.runtime import Runtime
from gate import DeviceGate
from qtrade_agent.adapters.qidian.ui import QidianUi
from qtrade_agent.adapters.qidian.ui_profile import Node, load_profiles

TARGET = "415011447"
PKG = "com.tencent.qidian"
PRE = PKG+":id/"
APP = ("adb","-H","127.0.0.1","-P","16000","-s","127.0.0.1:16001","shell")
MAIN = "com.tencent.mobileqq.activity.SplashActivity"
CHAT = "com.tencent.mobileqq.activity.ChatActivity"
BOOK = "com.tencent.mobileqq.activity.QQBrowserActivity"
CARD = "com.tencent.qidian.card.QdCqqStandardCardActivity"
WEBCARD = "com.tencent.mobileqq.activity.QidianCustomProfileCardActivity"
SETTINGS = "com.tencent.mobileqq.activity.ChatSettingActivity"
FOCUS = r"""dumpsys window | sed -nE 's@^[[:space:]]*mCurrentFocus=Window\{([a-fA-F0-9]+) u[0-9]+ com.tencent.qidian/([A-Za-z0-9_.$]+)\}.*@\1 \2@p' | head -1"""
# Only fixed UI roles, booleans and rectangles cross ADB. Never return any message, nickname or draft.
META = r'''function f(k,x,p){x=$0;p=index(x,k"=\"");if(!p)return "";x=substr(x,p+length(k)+2);return substr(x,1,index(x,"\"")-1)}
function emit(k){print k,b}
function in_result(b,a){gsub(/[^0-9]+/," ",b);sub(/^ +/,"",b);split(b,a," ");return a[3]>a[1] && a[4]>a[2] && a[2]>=bottom && a[4]<=1280}
function bot(b,a){gsub(/[^0-9]+/," ",b);sub(/^ +/,"",b);split(b,a," ");return a[4]+0}
function clean(s){gsub(/^[[:space:]]+|[[:space:]]+$/,"",s);return s}
/<node[ ]/{idx++;d++;par=nodes[d-1]+0;nodes[d]=idx
 c=f("class");id=f("resource-id");b=f("bounds");pkg=f("package");qualified=(pkg=="com.tencent.qidian")
 if(page=="webcard"){
  marker="-"; if(qualified && id=="com.tencent.qidian:id/browser_url" && f("text")=="网页由 www.qtrade.com.cn 提供")marker="origin";
  else if(qualified && f("text")=="企点号：415011447")marker="oknum"; else if(f("text")!="")marker="nonempty";
  # Structural verifier consumes only public Android metadata, target equality and text presence.
  if(id !~ /^com[.]tencent[.]qidian:id\/[A-Za-z0-9_]+$/)id="-";
  print "W",idx,par,qualified+0,id,c,b,f("clickable"),marker
 } else if(qualified) {
  if(id=="com.tencent.qidian:id/tab_item_title"){
   if(f("text")=="消息")emit(f("selected")=="true"?"home_on":"home")
   if(f("text")=="通讯录")emit(f("selected")=="true"?"book_on":"book")
   if(f("text")=="工作台")emit("work")
   if(f("text")=="我的")emit("mine")
  }
  if(id=="com.tencent.qidian:id/qq_desp" && f("text")=="我的好友")emit("my_friends")
  if(id=="com.tencent.qidian:id/qq_list")emit("friends_container")
  if(id=="com.tencent.qidian:id/ivTitleName" && f("text")=="好友资料")emit("card_title")
  if(page=="book" && id=="com.tencent.qidian:id/ivTitleName" && clean(f("text"))=="我的好友")emit("native_friends_title")
  if(id=="com.tencent.qidian:id/cqq_qq_num" && f("text")=="QQ 415011447")emit("target_card")
  if(page=="card" && (f("text")=="发消息"||f("text")=="发送消息") && c=="android.widget.TextView")emit("open_conversation")
  if(id=="com.tencent.qidian:id/qdui_aio_inputbar")emit("chat_bar")
  if(id=="com.tencent.qidian:id/input"||id=="com.tencent.qidian:id/qdui_aio_inputbar_edittext"){
    if(c=="android.widget.EditText" && index($0," text=\"") && f("text")=="")emit("empty_editor");else emit("unsafe_editor")
  }
  if(id=="com.tencent.qidian:id/ivTitleBtnRightImage" && f("content-desc")=="聊天设置")emit("settings")
  if(id=="com.tencent.qidian:id/ivTitleBtnLeft")emit("left_button")
  if(page=="settings" && (id=="com.tencent.qidian:id/friendInfoCard"||id=="com.tencent.qidian:id/strangerProfilemessage") && f("clickable")=="true")emit("peer_card")
  if(page=="book"){
   if(c=="android.webkit.WebView" && (clean(f("text"))=="我的QQ好友"||clean(f("content-desc"))=="我的QQ好友")){web=d;emit("scoped_book")}
   if(web && d>web){
    if(clean(f("text"))=="搜索"||clean(f("content-desc"))=="搜索")emit("search_hint")
    if(c=="android.widget.EditText"){
      if(f("text")=="415011447"){emit("search_exact");exact=1;bottom=bot(b)}
      else if(f("text")==""||clean(f("text"))=="搜索"){
        emit("empty_search_field")
        if(f("focused")=="true")emit("search_empty")
      }else emit("foreign_search_value")
    }
    if(exact && in_result(b) && c=="android.widget.Image"){images[par]++;avatar[par]=b}
    if(exact && in_result(b) && c=="android.widget.TextView" && f("text")!="")titles[par]++
    if(exact && (f("text")~/^(全网搜索|加为好友|添加好友)$/|| f("content-desc")~/^(全网搜索|加为好友|添加好友)$/))emit("outside_search")
   }
  }
 }
 if($0~/\/[[:space:]]*$/){if(web==d)web=0;delete nodes[d];d--}next}
 /<\/node/{if(web==d)web=0;delete nodes[d];d--}
END{if(page=="book" && exact)for(k in images)if(images[k]==1 && titles[k]>0)print "result_avatar",avatar[k]}'''

def shell(program):
    return subprocess.check_output([*APP,program],stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL,text=True,timeout=9).strip()


def window():
    raw=shell(FOCUS).split()
    if len(raw)!=2 or not re.fullmatch(r"[a-fA-F0-9]+",raw[0]):raise ValueError("unknown_window")
    name=PKG+raw[1] if raw[1].startswith(".") else raw[1]
    if name not in (MAIN,CHAT,BOOK,CARD,WEBCARD,SETTINGS):raise ValueError("unowned_window")
    return raw[0],name


def rect(raw):
    if not re.fullmatch(r"\[-?\d+,-?\d+\]\[-?\d+,-?\d+\]",raw):raise ValueError("invalid_bounds")
    return tuple(map(int,re.findall(r"-?\d+",raw)))


def one(rows,k):
    v=rows.get(k,[])
    if len(v)!=1:raise ValueError("missing_or_ambiguous_"+k)
    x,y,r,b=v[0]
    if not 0<=x<r<=720 or not 0<=y<b<=1280:raise ValueError("invisible_"+k)
    return v[0]


def snap():
    w=window()
    page={WEBCARD:"webcard",CARD:"card",BOOK:"book",SETTINGS:"settings"}.get(w[1],"main")
    program="uiautomator dump /proc/self/fd/1 2>/dev/null | tr '>' '\\n' | awk -v page="+page+" "+shlex.quote(META)
    data=shell(program); rows={}; nodes=[]
    for line in data.splitlines():
        f=line.split()
        if len(f)==2:rows.setdefault(f[0],[]).append(rect(f[1]))
        elif len(f)==9 and f[0]=="W":
            text={"origin":"网页由 www.qtrade.com.cn 提供","oknum":"企点号："+TARGET,"nonempty":"present","-":""}[f[8]]
            nodes.append(Node("" if f[4]=="-" else f[4],text,"",f[5],rect(f[6]),f[7]=="true",
                              int(f[1]),int(f[2]) or None,PKG if f[3]=="1" else ""))
        else:raise ValueError("unexpected_projection")
    if w!=window():raise ValueError("transition")
    if nodes and QidianUi.__new__(QidianUi)._private_web_card_matches(nodes,load_profiles()["default"],TARGET):
        rows["verified_web_number"]=[(0,0,1,1)]
    return w,rows


def wait(activities,keys=(),origin=None,timeout=13):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        try:
            w,r=snap()
            if w[1] in activities and (origin is None or w==origin) and all(one(r,k) for k in keys):return w,r
        except ValueError:pass
        time.sleep(.15)
    raise ValueError("unverified_view_"+",".join(keys))


RX=Path("/var/lib/qtrade/institution-path-v1/9f698db2bf1e46ee7eeb79edfd34ae1f/e59c16c052ac45ad98442e3215354393/accounts/d7825a0bf0f5b1b891f35582782655a36d40820db5e40ff6ce00dfb27229a2a9/receiver.sqlite3")
def metrics():
    result={}
    for key,p,q in (("rx",RX,"SELECT status,count(*) FROM rx_command GROUP BY status"),
                    ("bus",Path("/var/lib/qtrade/agent.db"),"SELECT status,count(*) FROM commands WHERE account_id='qd01' GROUP BY status")):
        with sqlite3.connect(p.as_uri()+"?mode=ro",uri=True,timeout=1) as db:result[key]=dict(db.execute(q))
    sockets=subprocess.check_output(["ss","-Hnt","state","established","( sport = :18088 )"],text=True,timeout=3)
    if sockets.strip() or any(k.lower() not in {"sent","succeeded","success","done","failed","cancelled","expired"} for d in result.values() for k in d):
        raise ValueError("actual_work_or_human_present")
    return result


def live_evidence():
    """Same frozen account verifier and physical device, with state writes isolated from the collector."""
    checked=time.time()
    orig=Path("/var/lib/qtrade/external-device-session.json")
    with tempfile.TemporaryDirectory(prefix="qd-ui-proof-") as d:
        stage=Path(d);accounts=stage/"accounts"
        alias=accounts/"qd01"/"data";alias.parent.mkdir(parents=True);alias.symlink_to(DATA)
        blob=orig.read_bytes();state=stage/orig.name;state.write_bytes(blob);state.chmod(0o600)
        cfg,opt=external_device_options(load_config("/etc/qtrade/agent.toml"),accounts_dir=accounts)
        rt=Runtime(cfg=cfg,**opt,store=None,health=None,alerts=None)
        try:
            proof=asyncio.run(attach_existing_slot(SimpleNamespace(runtime=rt),expected_uid="3007378246"))
        except (ExternalDeviceError,OSError,ValueError,TimeoutError):
            proof=None
        status={"sampled_at":checked,"verified":False,"remaining_s":0}
        if proof is not None and proof["uid"]=="3007378246" and proof["expires_at"]>time.time():
            status.update(verified=True,sequence=proof["sequence"],observed_at=proof["observed_at"],
                          expires_at=proof["expires_at"],remaining_s=round(proof["expires_at"]-time.time(),3))
        status["station_marker_changed_during_check"]=orig.read_bytes()!=blob
        return status


def trusted_book(w,rows):
    return w[1]==BOOK and any(len(rows.get(key,[]))==1 for key in ("native_friends_title","scoped_book"))


def is_chat(win,rows):
    return win[1] in (MAIN,CHAT) and len(rows.get("empty_editor",[]))==1 and "settings" in rows and "unsafe_editor" not in rows
def card_verified(win,rows):
    return (win[1]==CARD and len(rows.get("card_title",[]))==len(rows.get("target_card",[]))==1
            or win[1]==WEBCARD and "verified_web_number" in rows)


def restore_route(known,safe_chat,evidence,guard,touch,back):
    used=set();book_action=None;empty_frames=0
    deadline=time.monotonic()+45
    def note(value):
        log=evidence.setdefault("restore_stages",[])
        if not log or log[-1]!=value:log.append(value)
    while time.monotonic()<deadline:
        guard()
        try:w,r=snap()
        except ValueError as exc:
            if str(exc)=="unowned_window":note("unowned_window");return False
            note("waiting_for_window");time.sleep(.2);continue
        if "unsafe_editor" in r or "foreign_search_value" in r:
            note("unowned_editor");return False
        if w[1]==MAIN and {"home_on","book","work","mine"}.issubset(r) and "empty_editor" not in r:
            note("home_confirmed");return True
        if w[1]==MAIN and {"book_on","home","my_friends"}.issubset(r):
            key=(w,"to_home")
            if key not in used:touch(w,one(r,"home"));used.add(key);note("contacts_to_home")
        elif w[1]==BOOK and known.get("entered_book") is True:
            if known.get("book") not in (None,w):
                note("different_book_window");return False
            if not trusted_book(w,r) or len(r.get("left_button",[]))!=1:
                note("waiting_for_official_book_toolbar");empty_frames=0
            else:
                known["book"]=w
                filtered="scoped_book" in r and len(r.get("search_exact",[]))==1
                empty=("scoped_book" in r and len(r.get("empty_search_field",[]))==1 and not filtered)
                empty_frames=empty_frames+1 if empty else 0
                # A disappearing H5 subtree does not mean the toolbar tap changed view.
                # A second tap is meaningful only if an exact query actually became empty.
                if book_action is None or (book_action=="filtered" and empty_frames>=2):
                    touch(w,one(r,"left_button"))
                    book_action="filtered" if filtered else "returned"
                    note("book_toolbar_filtered" if filtered else "book_toolbar_return")
                else:note("waiting_for_contacts")
        elif w[1] in (CARD,WEBCARD) and card_verified(w,r) and w in (known.get("card"),known.get("proof_card")):
            if w not in used:back(w);used.add(w);note("leave_verified_card")
        elif w[1]==SETTINGS and w==known.get("settings") and "peer_card" in r:
            if w not in used:back(w);used.add(w);note("leave_owned_settings")
        elif safe_chat and w==known.get("chat") and is_chat(w,r):
            key=(w,"chat_back")
            if key not in used:
                evidence["same_owned_chat_empty_after_card"]=True
                evidence["proof_at_verified_return_chat"]=live_evidence()
                touch(w,one(r,"left_button"));used.add(key);note("leave_verified_empty_chat")
        else:
            note("waiting_for_owned_page")
        time.sleep(.25)
    note("restore_deadline")
    return False


def run(args):
    base=Path("/var/lib/qtrade");gate=DeviceGate("/run/qtrade-vmlan-ui")
    container=ExistingContainer(base/"accounts",HELPER)
    journal=base/"external-device-session.json"
    take_anchor=lambda:json.loads(journal.read_bytes())
    evidence={"business_sends":0,"chat_input_calls":0,"identity_queries":0,"stages":[]}
    original=container.snapshot()
    if original["id"]!=CONTAINER_ID:raise ValueError("different_device")
    with gate.idle() as lease:
        if not lease.acquired:raise ValueError("no_exclusive_ui_lease")
        initial=metrics(); start=time.time();anchor=take_anchor()
        if not (anchor.get("sequence")==args.sequence and 0<=start-anchor.get("enrolled_at",0)<60):
            raise ValueError("fresh_confirmed_account_query_required")
        def guard():
            if gate.waiting() or metrics()!=initial or container.snapshot()!=original:
                raise ValueError("ownership_changed")
        def touch(win,b):
            x,y,r,h=b;guard()
            if window()!=win:raise ValueError("focus_changed")
            shell(f"input tap {(x+r)//2} {(y+h)//2}")
        def back(win):
            guard()
            if window()!=win:raise ValueError("focus_changed")
            shell("input keyevent KEYCODE_BACK")
        def mark(event):
            evidence["stages"].append([event,time.time()])
        known={}; moved=False; safe_chat=False
        try:
            if args.resume_book:
                w,r=snap()
                if not trusted_book(w,r):raise ValueError("resume_not_in_official_friends_book")
                known["entered_book"]=True;known["book"]=w;moved=True
                mark("resumed_official_friends_book")
            else:
                w,r=wait((MAIN,),("home_on","book","work","mine"));known["home"]=w
                if "unsafe_editor" in r or "empty_editor" in r:raise ValueError("not_clean_home")
                guard();moved=True;touch(w,one(r,"book"));mark("opened_contacts")
                w,r=wait((MAIN,),("book_on","my_friends","friends_container"))
                # Register the navigation intent before the side effect, not after H5 readiness.
                known["entered_book"]=True;touch(w,one(r,"my_friends"));mark("opened_official_friends_book")
            existing=known.get("book")
            w,r=wait((BOOK,),("scoped_book",),existing,timeout=30);known["book"]=w
            if "foreign_search_value" in r:raise ValueError("existing_unowned_search")
            if "search_exact" not in r and "search_empty" not in r:
                anchor="empty_search_field" if len(r.get("empty_search_field",[]))==1 else "search_hint"
                w,r=wait((BOOK,),("scoped_book",anchor),w,timeout=20)
                if "foreign_search_value" in r:raise ValueError("existing_unowned_search")
                touch(w,one(r,anchor))
            if "search_exact" not in r:
                w,r=wait((BOOK,),("scoped_book","search_empty"),w);guard();assert window()==w
                shell("input text 415011447")
            w,r=wait((BOOK,),("scoped_book","search_exact","result_avatar"),w)
            if "outside_search" in r:raise ValueError("nonprivate_search_suggestion")
            touch(w,one(r,"result_avatar")); w,r=wait((CARD,),("card_title","target_card","open_conversation"));known["card"]=w
            mark("target_friend_card_verified");touch(w,one(r,"open_conversation"))
            w,r=wait((MAIN,CHAT),("empty_editor","settings"))
            if not is_chat(w,r):raise ValueError("draft_or_unknown_chat")
            known["chat"]=w; safe_chat=True;mark("target_chat_empty")
            evidence["proof_at_first_empty_chat"]=live_evidence()
            touch(w,one(r,"settings"));w,r=wait((SETTINGS,),("peer_card",));known["settings"]=w;mark("chat_settings")
            touch(w,one(r,"peer_card"))
            until=time.monotonic()+16
            while time.monotonic()<until:
                try:
                    w,r=snap()
                    if w[1] in (CARD,WEBCARD) and card_verified(w,r):break
                except ValueError:pass
                time.sleep(.2)
            else:raise ValueError("peer_card_identity_unverified")
            known["proof_card"]=w;mark("settings_card_target_verified")
            evidence["proof_at_settings_card"]=live_evidence()
            evidence.update(target_verified=True,settings_card_kind="native" if w[1]==CARD else "enterprise_web")
        finally:
            restored=not moved
            if moved:
                try:restored=restore_route(known,safe_chat,evidence,guard,touch,back)
                except (ValueError,OSError,subprocess.SubprocessError):restored=False
            if not restored:lease.suspend()
            end=take_anchor()
            evidence["target_and_draft_checks_complete"]=bool(evidence.get("target_verified") and evidence.get("same_owned_chat_empty_after_card"))
            evidence["proof_current_at_all_three_checks"]=all(
                evidence.get(key,{}).get("verified") is True and evidence[key]["remaining_s"]>0
                for key in ("proof_at_first_empty_chat","proof_at_settings_card","proof_at_verified_return_chat"))
            evidence.update(restored=restored,observed_from=start,observed_until=time.time(),
                previous_sequence=args.sequence,revoked_during_route=end.get("revoked_after",0)>=start,
                final_enrollment_present=bool(end.get("enrolled_at")),same_device=container.snapshot()==original)
            print(json.dumps(evidence,ensure_ascii=False),flush=True)
            if not restored:raise RuntimeError("manual_handoff_required")


if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--execute-once",action="store_true");p.add_argument("--sequence",default="");p.add_argument("--resume-book",action="store_true")
    args=p.parse_args()
    if not args.execute_once or not re.fullmatch(r"[1-9][0-9]{0,9}",args.sequence):p.error("explicit one-use authorization and fresh sequence required")
    run(args)
