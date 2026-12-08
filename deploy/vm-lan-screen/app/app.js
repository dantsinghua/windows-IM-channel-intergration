'use strict';
const canvas = document.querySelector('#screen');
const context = canvas.getContext('2d', {alpha:false});
const statusLabel = document.querySelector('#status');
const notice = document.querySelector('#notice');
const textForm = document.querySelector('#textForm');
const textInput = document.querySelector('#textInput');
const typeButton = document.querySelector('#type');
const pointers = new Map();
let socket, decoder, configKey, timer, ready = false, attempt = 0, fatal = false;

function showState(status, detail) {
  statusLabel.textContent = status;
  notice.textContent = detail || '';
  notice.hidden = !detail;
  document.querySelectorAll('[data-key],#type,#textForm button').forEach(node => {node.disabled = !ready;});
}
function send(value) {
  if (!ready || socket?.readyState !== WebSocket.OPEN) return false;
  socket.send(JSON.stringify(value));
  return true;
}
function resetVideo() {
  ready = false;
  pointers.clear();
  configKey = '';
  if (decoder && decoder.state !== 'closed') decoder.close();
  decoder = null;
  context.clearRect(0,0,canvas.width,canvas.height);
}
function stop() {
  clearTimeout(timer);
  const previous = socket;
  socket = null;
  if (previous) previous.close();
  resetVideo();
}
function decodeFailed(ws) {
  if (socket !== ws) return;
  fatal = true;
  stop();
  showState('解码不可用', '浏览器无法解码 H.264 视频，请使用新版 Edge、Chrome 或 Safari。');
}
// scrcpy concatenates Annex-B SPS and PPS with each key frame.
function splitAnnexB(data) {
  const parts = [];
  let start = -1;
  for (let i=0;i+2<data.length;i++) {
    if (data[i] || data[i+1]) continue;
    const len = data[i+2]===1 ? 3 : data[i+2]===0 && data[i+3]===1 ? 4 : 0;
    if (!len) continue;
    if (start >= 0 && start<i) parts.push(data.subarray(start,i));
    start=i+len;
    i=start-1;
  }
  if (start>=0 && start<data.length) parts.push(data.subarray(start));
  return parts;
}
function configure(ws,sps,pps) {
  const signature = Array.from(sps).join('.') + '/' + Array.from(pps).join('.');
  if (decoder?.state==='configured' && signature===configKey) return;
  if (decoder && decoder.state!=='closed') decoder.close();
  const desc = new Uint8Array(11+sps.length+pps.length), size = new DataView(desc.buffer);
  desc.set([1,sps[1],sps[2],sps[3],255,225]);
  size.setUint16(6,sps.length); desc.set(sps,8);
  desc[8+sps.length]=1; size.setUint16(9+sps.length,pps.length); desc.set(pps,11+sps.length);
  const codec='avc1.'+Array.from(sps.subarray(1,4),n=>n.toString(16).padStart(2,'0')).join('');
  decoder = new VideoDecoder({
    output(frame) {
      try {
        if (ws!==socket) return;
        if (canvas.width!==frame.displayWidth || canvas.height!==frame.displayHeight) {
          canvas.width=frame.displayWidth; canvas.height=frame.displayHeight;
        }
        context.drawImage(frame,0,0);
        if (!ready) {ready=true; attempt=0; showState('已连接');}
      } finally {frame.close();}
    },
    error() {decodeFailed(ws);}
  });
  decoder.configure({codec,description:desc,optimizeForLatency:true});
  configKey=signature;
}
function video(ws,buffer) {
  const header = new DataView(buffer);
  const key = !!header.getUint8(0);
  const nals=splitAnnexB(new Uint8Array(buffer,9));
  if (key) {
    const sps=nals.find(n=>(n[0]&31)===7), pps=nals.find(n=>(n[0]&31)===8);
    if (sps && pps) configure(ws,sps,pps);
  }
  if (decoder?.state!=='configured') return;
  if (decoder.decodeQueueSize>35) {ws.close(4000,'Decoder backpressure');return;}
  const size=nals.reduce((n,item)=>n+4+item.length,0);
  const out=new Uint8Array(size), lengths=new DataView(out.buffer);
  let offset=0;
  for (const nal of nals) {lengths.setUint32(offset,nal.length);out.set(nal,offset+4);offset+=nal.length+4;}
  decoder.decode(new EncodedVideoChunk({type:key?'key':'delta',timestamp:Number(header.getBigUint64(1)),data:out}));
}
function connect() {
  stop(); fatal=false;
  if (!window.VideoDecoder) {showState('解码不可用','请使用支持 H.264 视频的新版浏览器。');return;}
  showState('连接中','正在连接设备…');
  const url = new URL('./live',location.href); url.protocol = location.protocol==='https:'?'wss:':'ws:';
  const ws = new WebSocket(url); socket=ws; ws.binaryType='arraybuffer';
  ws.onmessage = msg => {
    if (ws!==socket) return;
    if (typeof msg.data==='string') return;
    try {video(ws,msg.data);} catch {decodeFailed(ws);}
  };
  ws.onclose = event => {
    if (ws!==socket || fatal) return;
    resetVideo();
    if (event.code===1008) {showState('输入中断','输入未通过校验，可重新连接。');return;}
    const busy=event.code===4410;
    showState(busy?'设备使用中':'等待连接',busy?'已有一个窗口正在操作设备。':'设备连接已断开，正在重连…');
    timer=setTimeout(connect,Math.min(10000,1000*2**Math.min(attempt++,4)));
  };
}
function coords(event) {
  const rect=canvas.getBoundingClientRect();
  const clamp = value => Math.min(1, Math.max(0,value));
  return {x:clamp((event.clientX-rect.left)/rect.width),y:clamp((event.clientY-rect.top)/rect.height)};
}
canvas.addEventListener('pointerdown',event=>{
  if (!ready || event.button!==0 || pointers.has(event.pointerId)) return;
  const used=new Set([...pointers.values()].map(p=>p.id));
  let id=0;while (used.has(id)) id++;
  if (id>=10) return;
  event.preventDefault();canvas.focus();canvas.setPointerCapture(event.pointerId);
  const pos=coords(event);pointers.set(event.pointerId,{id,pos});
  send({type:'touch',action:'down',pointer:id,...pos});
});
canvas.addEventListener('pointermove',event=>{
  const p=pointers.get(event.pointerId);if (!p) return;
  p.pos=coords(event);send({type:'touch',action:'move',pointer:p.id,...p.pos});
});
function up(event) {
  const p=pointers.get(event.pointerId);if (!p) return;
  pointers.delete(event.pointerId);
  send({type:'touch',action:'up',pointer:p.id,...(event.type==='pointerup'?coords(event):p.pos)});
}
for (const name of ['pointerup','pointercancel','lostpointercapture']) canvas.addEventListener(name,up);
canvas.addEventListener('contextmenu',event=>event.preventDefault());
canvas.addEventListener('wheel',event=>{
  event.preventDefault();
  const scale=event.deltaMode===1?.5:event.deltaMode===2?6:.01;
  const cap=n=>Math.max(-16,Math.min(16,n*scale));
  send({type:'scroll',...coords(event),dx:cap(event.deltaX),dy:cap(event.deltaY)});
},{passive:false});
const navKeys=new Set(['Backspace','Delete','Enter','Tab','ArrowLeft','ArrowUp','ArrowRight','ArrowDown']);
canvas.addEventListener('keydown',event=>{
  if (!ready || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
  const key=event.key==='Escape'?'Back':event.key;
  if (navKeys.has(key) || key==='Back') {event.preventDefault();send({type:'key',key});}
  else if ([...key].length===1) {event.preventDefault();send({type:'text',text:key});}
});
canvas.addEventListener('paste',event=>{
  event.preventDefault();
  const text=event.clipboardData?.getData('text/plain');
  if (text && !/[\u0000-\u001f\u007f]/.test(text) && new TextEncoder().encode(text).length<=2048) send({type:'text',text});
});
for (const button of document.querySelectorAll('[data-key]')) button.onclick=()=>{send({type:'key',key:button.dataset.key});canvas.focus();};
typeButton.onclick=()=>{
  textForm.hidden=!textForm.hidden;typeButton.setAttribute('aria-expanded',String(!textForm.hidden));
  if (!textForm.hidden) textInput.focus();else canvas.focus();
};
textForm.onsubmit=event=>{
  event.preventDefault();
  if (textInput.value && send({type:'text',text:textInput.value})) {textInput.value='';canvas.focus();}
};
document.querySelector('#reconnect').onclick=connect;
window.addEventListener('pagehide',stop);
window.addEventListener('pageshow',event=>{if (event.persisted) connect();});
connect();
